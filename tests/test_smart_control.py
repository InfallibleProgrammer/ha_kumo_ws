"""Smart control: the fan follows demand, and the unit turns off past the target and back on."""

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.kumo_comfort import smart_control
from custom_components.kumo_comfort.const import DOMAIN
from custom_components.kumo_comfort.pykumo2.domain.commands import SetFanSpeed, SetMode, SetPower
from custom_components.kumo_comfort.pykumo2.domain.enums import FanSpeed, HvacMode
from custom_components.kumo_comfort.smart_control import (
    ControlOptions,
    ParkRecords,
    SmartController,
    async_release,
)

from .unit import SENSOR, SERIAL, FakeUnit, live, report, settle, wait

MINUTE = 60
OFF = SetPower(False)
RESUME = SetMode(HvacMode.HEAT)

type Start = Callable[..., Awaitable[SmartController]]


@pytest.fixture
def unit() -> FakeUnit:
    """Heating to 21, fan at its lowest."""
    unit = FakeUnit(room_temp=21.0, fan_speed=FanSpeed.SUPER_QUIET)
    unit.capabilities = dataclasses.replace(
        unit.capabilities, hvac_modes=unit.capabilities.hvac_modes | {HvacMode.AUTO}
    )
    return unit


@pytest.fixture
def records(hass: HomeAssistant, entry: MockConfigEntry) -> ParkRecords:
    return ParkRecords(hass, entry.entry_id)


@pytest.fixture
def start(
    hass: HomeAssistant, entry: MockConfigEntry, unit: FakeUnit, records: ParkRecords
) -> Start:
    """Start a controller with the room at the target."""

    async def _start(entity_id: str | None = SENSOR, **options: Any) -> SmartController:
        report(hass, 21)
        unit.update()
        controller = SmartController(
            hass,
            entry,
            unit,  # type: ignore[arg-type]
            records,
            options=ControlOptions(**{"min_on": 0, "dwell": 60, **options}),
            entity_id=entity_id,
        )
        controller.async_start()
        await settle(hass)
        return controller

    return _start


# --- fan ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "room", "speed"),
    [
        (HvacMode.HEAT, 20.5, FanSpeed.QUIET),
        (HvacMode.HEAT, 20.0, FanSpeed.LOW),
        (HvacMode.HEAT, 19.5, FanSpeed.POWERFUL),
        (HvacMode.HEAT, 15.0, FanSpeed.SUPER_POWERFUL),
        (HvacMode.COOL, 26.0, FanSpeed.LOW),
        (HvacMode.AUTO, 20.0, FanSpeed.LOW),
        (HvacMode.AUTO, 27.0, FanSpeed.SUPER_POWERFUL),
    ],
)
async def test_fan_speeds_up_with_the_distance_to_the_target(
    hass: HomeAssistant,
    unit: FakeUnit,
    start: Start,
    mode: HvacMode,
    room: float,
    speed: FanSpeed,
) -> None:
    unit.data = dataclasses.replace(unit.data, mode=mode)
    controller = await start(smart_fan=True)
    report(hass, 21 if mode is HvacMode.HEAT else 25)
    await controller.async_set_smart_fan(True)
    unit.sent.clear()
    unit.data = dataclasses.replace(unit.data, fan_speed=FanSpeed.SUPER_QUIET)
    report(hass, room)
    await settle(hass)
    assert unit.sent == [SetFanSpeed(speed)]


async def test_fan_slows_down_late_and_holds_each_speed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    controller = await start(smart_fan=True)
    await controller.async_set_smart_fan(True)
    report(hass, 20)
    await settle(hass)
    assert unit.sent == [SetFanSpeed(FanSpeed.LOW)]
    await live(hass, freezer, unit, 90, room=19)
    assert len(unit.sent) == 1  # held for two minutes
    await live(hass, freezer, unit, 5 * MINUTE, room=20.3)
    assert len(unit.sent) == 1  # slightly less demand is not enough to slow down
    await live(hass, freezer, unit, MINUTE, room=20.6)
    assert unit.sent[1:] == [SetFanSpeed(FanSpeed.QUIET)]


async def test_fan_is_the_users_again_after_deselecting_it(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    controller = await start(smart_fan=True)
    await controller.async_set_smart_fan(True)
    assert controller.smart_fan_active
    await controller.async_set_smart_fan(False)
    await live(hass, freezer, unit, 5 * MINUTE, room=15)
    assert unit.sent == []


# --- automatic off ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "room", "parks"),
    [
        (HvacMode.HEAT, 21.5, True),
        (HvacMode.HEAT, 21.4, False),
        (HvacMode.COOL, 24.5, True),
        (HvacMode.COOL, 24.6, False),
        (HvacMode.AUTO, 23.0, True),
        (HvacMode.AUTO, 24.8, False),
        (HvacMode.DRY, 23.0, False),
    ],
)
async def test_turns_off_only_past_the_target(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    start: Start,
    mode: HvacMode,
    room: float,
    parks: bool,
) -> None:
    unit.data = dataclasses.replace(unit.data, mode=mode)
    controller = await start(auto_off=True, dwell=600)
    await live(hass, freezer, unit, 12 * MINUTE, room=room)
    assert unit.sent == ([OFF] if parks else [])
    assert controller.parked_mode is (mode if parks else None)


async def test_turns_off_sooner_when_the_unit_is_already_idle(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    await start(auto_off=True, dwell=600, idle_dwell=60)
    await live(hass, freezer, unit, 2 * MINUTE, room=23)
    assert unit.sent == []
    unit.update(standby=True)
    await settle(hass)
    assert unit.sent == [OFF]


async def test_stays_on_while_defrosting(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    unit.data = dataclasses.replace(unit.data, defrost=True)
    await start(auto_off=True)
    await live(hass, freezer, unit, 10 * MINUTE, room=23)
    assert unit.sent == []


@pytest.mark.parametrize(
    ("error", "parked"),
    [(HomeAssistantError("no"), HvacMode.HEAT), (ServiceValidationError("no"), None)],
)
async def test_failed_off_waits_before_trying_again(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    start: Start,
    error: HomeAssistantError,
    parked: HvacMode | None,
) -> None:
    controller = await start(auto_off=True)
    unit.error = error
    await live(hass, freezer, unit, MINUTE, room=23)
    assert unit.sent == [OFF]
    assert controller.parked_mode is parked  # it may have turned off, unless it refused
    await live(hass, freezer, unit, MINUTE, room=23)
    assert controller.parked_mode is None  # a poll says it is still on
    unit.error = None
    await live(hass, freezer, unit, 3 * MINUTE, room=23)
    assert unit.sent == [OFF]
    await live(hass, freezer, unit, 4 * MINUTE, room=23)
    assert unit.sent == [OFF, OFF]


# --- turning back on ----------------------------------------------------------------------


@pytest.fixture
async def parked(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> SmartController:
    """Turned off by the controller a moment ago."""
    controller = await start(auto_off=True)
    await live(hass, freezer, unit, 2 * MINUTE, room=23)
    assert unit.sent == [OFF]
    assert controller.parked_mode is HvacMode.HEAT
    unit.sent.clear()
    return controller


async def test_turned_on_elsewhere_stays_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, parked: SmartController
) -> None:
    await live(hass, freezer, unit, MINUTE, room=21)
    unit.update(power=True)
    assert parked.parked_mode is None
    await live(hass, freezer, unit, 10 * MINUTE, room=21)
    assert unit.sent == []


@pytest.mark.parametrize("repeated_after", [None, 5])
async def test_wrong_on_report_from_the_cloud_keeps_the_unit_managed(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    parked: SmartController,
    repeated_after: int | None,
) -> None:
    """The report was seen on real units: on once, and off again two to three minutes later."""
    unit.link_is_local = False
    await live(hass, freezer, unit, 6 * MINUTE, room=21)
    unit.update(power=True)
    if repeated_after is not None:
        await wait(hass, freezer, repeated_after)
        unit.update(power=True)
        await wait(hass, freezer, 5)
        unit.update(power=False)  # the unit's answer
    else:
        await live(hass, freezer, unit, 2 * MINUTE, room=21)  # updates that say nothing about power
        assert parked.parked_mode is HvacMode.HEAT
        unit.update(power=False)
    assert parked.parked_mode is HvacMode.HEAT
    assert unit.status_requests == 1
    assert unit.sent == []

    await live(hass, freezer, unit, MINUTE, room=19)
    assert unit.sent == [RESUME]


async def test_turned_on_elsewhere_is_confirmed_by_the_unit(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, parked: SmartController
) -> None:
    unit.link_is_local = False
    await live(hass, freezer, unit, MINUTE, room=21)
    unit.update(power=True)
    await wait(hass, freezer, 5)
    unit.update(power=True)  # the unit's answer
    await live(hass, freezer, unit, MINUTE, room=21)
    assert parked.parked_mode is None

    unit.update(power=False)  # and off again with the remote: it stays off
    await live(hass, freezer, unit, 10 * MINUTE, room=15)
    assert unit.sent == []


async def test_turned_on_elsewhere_is_confirmed_by_the_next_report_without_an_answer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, parked: SmartController
) -> None:
    unit.link_is_local = False
    await live(hass, freezer, unit, MINUTE, room=21)
    unit.update(power=True)
    await live(hass, freezer, unit, 3 * MINUTE, room=21)
    assert parked.parked_mode is HvacMode.HEAT
    unit.update(power=True)
    assert parked.parked_mode is None
    assert unit.status_requests == 1


async def test_a_fetched_status_does_not_confirm_a_power_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, parked: SmartController
) -> None:
    unit.link_is_local = False
    await live(hass, freezer, unit, MINUTE, room=21)
    for _ in range(3):
        unit.update(pushed=False, power=True)
        await live(hass, freezer, unit, MINUTE, room=21)
    assert parked.parked_mode is HvacMode.HEAT
    unit.update(power=True)  # live updates are back
    assert parked.parked_mode is None


async def test_turn_on_in_home_assistant_resumes_at_once(
    unit: FakeUnit, parked: SmartController
) -> None:
    await parked.async_resume()
    assert unit.sent == [RESUME]
    assert parked.parked_mode is None
    await parked.async_resume()  # nothing left to resume
    assert unit.sent == [RESUME]


@pytest.mark.parametrize(
    ("error", "still_parked"),
    [(HomeAssistantError("no"), HvacMode.HEAT), (ServiceValidationError("no"), None)],
)
async def test_failed_turn_on_is_reported(
    unit: FakeUnit,
    parked: SmartController,
    error: HomeAssistantError,
    still_parked: HvacMode | None,
) -> None:
    unit.error = error
    with pytest.raises(HomeAssistantError, match="no"):
        await parked.async_resume()
    assert parked.parked_mode is still_parked


async def test_failed_resume_is_retried_after_a_minute(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    parked: SmartController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    unit.error = HomeAssistantError("offline")
    await live(hass, freezer, unit, 6 * MINUTE, room=19)
    assert unit.sent[0] == RESUME
    assert "Could not resume …S1: offline" in caplog.text
    unit.error = None
    await live(hass, freezer, unit, 90, room=19)
    assert unit.data.power
    assert parked.parked_mode is None


async def test_resumes_without_a_room_sensor_after_fifteen_minutes(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, parked: SmartController
) -> None:
    await live(hass, freezer, unit, 6 * MINUTE, room="unavailable")
    await live(hass, freezer, unit, 10 * MINUTE, room=21)  # back, and still warm enough
    await live(hass, freezer, unit, 14 * MINUTE, room="unavailable")
    assert unit.sent == []
    await live(hass, freezer, unit, 2 * MINUTE, room="unavailable")
    assert unit.sent == [RESUME]
    assert parked.parked_mode is None


async def test_uses_the_units_own_sensor_when_none_is_mapped(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    controller = await start(entity_id=None, auto_off=True)
    unit.update(room_temp=22.0)
    await live(hass, freezer, unit, 2 * MINUTE, room=15)
    assert unit.sent == [OFF]
    for _ in range(3):  # the unit stops reporting, so nothing says it is still warm
        await wait(hass, freezer, 6 * MINUTE)
    assert unit.sent == [OFF, RESUME]
    assert controller.parked_mode is None


async def test_waits_when_the_units_own_reading_is_empty(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    await start(entity_id=None, auto_off=True)
    unit.update(room_temp=22.0)
    await live(hass, freezer, unit, 2 * MINUTE, room=15)
    unit.update(room_temp=None)
    await live(hass, freezer, unit, 10 * MINUTE, room=15)
    unit.update(room_temp=22.0)  # back, and still warm enough
    await live(hass, freezer, unit, MINUTE, room=15)
    unit.update(room_temp=None)
    await live(hass, freezer, unit, 14 * MINUTE, room=15)
    assert unit.sent == [OFF]
    await live(hass, freezer, unit, 2 * MINUTE, room=15)
    assert unit.sent == [OFF, RESUME]


# --- stored state -------------------------------------------------------------------------


async def test_parked_unit_and_fan_choice_survive_a_restart(
    hass: HomeAssistant, entry: MockConfigEntry, records: ParkRecords
) -> None:
    await records.async_set(SERIAL, HvacMode.COOL, 100.0)
    await records.async_set_smart_fan("S2", True)
    loaded = ParkRecords(hass, entry.entry_id)
    await loaded.async_load()
    park = loaded.get(SERIAL)
    assert park is not None
    assert (park.mode, park.at) == (HvacMode.COOL, 100.0)
    assert loaded.serials() == {SERIAL}
    assert loaded.smart_fan("S2")
    assert not loaded.smart_fan(SERIAL)


@pytest.mark.parametrize(
    "stored",
    [
        {"version": 1, "data": {SERIAL: {"mode": "heat", "at": 5}, "S2": {"mode": "dry", "at": 5}}},
        {
            "version": 2,
            "data": {
                SERIAL: {"park": {"mode": "heat", "at": 5}, "smart_fan": "yes"},
                "S2": {"park": {"mode": "heat", "at": True}},
                "S3": {"park": 1},
                "S4": 1,
            },
        },
    ],
    ids=["first version", "damaged"],
)
async def test_loads_only_usable_records(
    hass_storage: dict[str, Any],
    entry: MockConfigEntry,
    records: ParkRecords,
    stored: dict[str, Any],
) -> None:
    hass_storage[f"{DOMAIN}.{entry.entry_id}.fan_park"] = stored
    await records.async_load()
    assert records.serials() == {SERIAL}
    assert not records.smart_fan(SERIAL)


# --- automatic off disabled while the unit is parked --------------------------------------


async def test_release_turns_the_unit_on_once_it_answers(
    hass: HomeAssistant,
    unit: FakeUnit,
    records: ParkRecords,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(smart_control, "RESUME_RETRY_S", 0)
    await records.async_set(SERIAL, HvacMode.HEAT, 0)
    unit.data = dataclasses.replace(unit.data, power=False)
    unit.error = HomeAssistantError("offline")
    release = async_release(unit, records, HvacMode.HEAT)  # type: ignore[arg-type]
    task = hass.async_create_task(release)
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(unit.sent) > 1
    unit.error = None
    await task
    assert unit.data.power
    assert records.get(SERIAL) is None
    assert caplog.text.count("Could not resume parked unit") == 1


async def test_release_gives_up_when_the_unit_refuses(unit: FakeUnit, records: ParkRecords) -> None:
    await records.async_set(SERIAL, HvacMode.HEAT, 0)
    unit.data = dataclasses.replace(unit.data, power=False)
    unit.error = ServiceValidationError("no")
    await async_release(unit, records, HvacMode.HEAT)  # type: ignore[arg-type]
    assert unit.sent == [RESUME]
    assert records.get(SERIAL) is None
