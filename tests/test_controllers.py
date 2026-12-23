"""Start, stop and task handling of the per-unit background controllers."""

import asyncio

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    InjectRoomTemp,
    SetFanSpeed,
    SetMode,
    SetPower,
    SetSetpoints,
    SetTempSource,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode, TempSource
from custom_components.ha_kumo_ws.remote_steer import SetpointSteerer
from custom_components.ha_kumo_ws.remote_temp import RemoteTempFeeder, SourceRecords
from custom_components.ha_kumo_ws.smart_control import ControlOptions, ParkRecords, SmartController
from custom_components.ha_kumo_ws.steer_model import SteerOptions
from custom_components.ha_kumo_ws.steer_records import SteerRecords

from .unit import SENSOR, SERIAL, FakeUnit, report, settle, wait


async def _assert_silent(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit
) -> None:
    """A stopped controller reacts to nothing."""
    unit.sent.clear()
    assert unit.listeners == []
    report(hass, 15)
    await settle(hass)
    for seconds in (30, 300, 7200, 21600):
        await wait(hass, freezer, seconds)
    assert unit.sent == []


# --- room sensor feeding ------------------------------------------------------------------


@pytest.fixture
async def feeder(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[FakeUnit, RemoteTempFeeder]:
    """Not started yet."""
    unit = FakeUnit(temp_source=TempSource.RETURNAIR)
    records = SourceRecords(hass, entry.entry_id)
    report(hass, 20)
    return unit, RemoteTempFeeder(
        hass,
        entry,
        unit,  # type: ignore[arg-type]
        records,
        entity_id=SENSOR,
        interval=20,
        manage_source=True,
        stale_after=None,
        lost_after=600,
    )


async def test_feeder_runs_until_stopped(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeder: tuple[FakeUnit, RemoteTempFeeder]
) -> None:
    unit, controller = feeder
    controller.async_start()
    await settle(hass)
    assert unit.sent == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]
    report(hass, 21)
    await wait(hass, freezer, 6)
    assert unit.sent[2:] == [InjectRoomTemp(21.0)]
    await wait(hass, freezer, 20)  # heartbeat
    assert unit.sent[3:] == [InjectRoomTemp(21.0)]

    unit.sent.clear()
    report(hass, 22)  # leaves a debounce pending
    await settle(hass)
    await controller.async_stop()
    assert unit.sent == [SetTempSource(TempSource.RETURNAIR)]
    await _assert_silent(hass, freezer, unit)


async def test_feeder_stop_cancels_a_stuck_command(
    hass: HomeAssistant, feeder: tuple[FakeUnit, RemoteTempFeeder]
) -> None:
    unit, controller = feeder
    unit.gate = asyncio.Event()
    controller.async_start()
    await settle(hass)
    assert unit.sent == [SetTempSource(TempSource.API)]
    async with asyncio.timeout(1):
        await controller.async_stop()
    assert unit.data.temp_source is TempSource.RETURNAIR


async def test_feeder_reports_a_lost_sensor_until_stopped(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeder: tuple[FakeUnit, RemoteTempFeeder]
) -> None:
    unit, controller = feeder
    controller.async_start()
    await settle(hass)
    hass.states.async_set(SENSOR, "unavailable")
    await settle(hass)
    await wait(hass, freezer, 601)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"remote_temp_source_lost_{SERIAL}")
    assert unit.data.temp_source is TempSource.RETURNAIR
    await controller.async_stop()
    assert not issues.async_get_issue(DOMAIN, f"remote_temp_source_lost_{SERIAL}")


async def test_feeder_stop_cancels_the_lost_sensor_timer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeder: tuple[FakeUnit, RemoteTempFeeder]
) -> None:
    _unit, controller = feeder
    controller.async_start()
    await settle(hass)
    hass.states.async_set(SENSOR, "unavailable")
    await settle(hass)
    await controller.async_stop()
    await wait(hass, freezer, 601)
    assert not ir.async_get(hass).async_get_issue(DOMAIN, f"remote_temp_source_lost_{SERIAL}")


# --- setpoint steering --------------------------------------------------------------------


@pytest.fixture
async def steerer(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[FakeUnit, SetpointSteerer]:
    """Started, with a learned bias of 2 degrees, so it wants to write 23."""
    unit = FakeUnit(room_temp=22.0)
    unit.gate = asyncio.Event()
    records = SteerRecords(hass, entry.entry_id)
    records.record(SERIAL).bias["heat"] = 2.0
    report(hass, 20)
    controller = SetpointSteerer(
        hass,
        entry,
        unit,  # type: ignore[arg-type]
        records,
        entity_id=SENSOR,
        options=SteerOptions(),
        stale_after=600,
        lost_after=1800,
    )
    controller.async_start()
    await settle(hass)
    return unit, controller


async def test_steerer_sends_one_write_at_a_time_and_restores_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, steerer: tuple[FakeUnit, SetpointSteerer]
) -> None:
    unit, controller = steerer
    assert unit.sent == [SetSetpoints(heat=23.0)]
    unit.update()
    await wait(hass, freezer, 31)
    assert len(unit.sent) == 1  # still waiting for the first
    assert unit.gate is not None
    unit.gate.set()
    await settle(hass)
    unit.update(sp_heat=23.0)
    assert controller.targets == (21.0, 25.0)

    # The hub and a switch to local control can both stop it at the same time.
    unit.sent.clear()
    unit.gate = asyncio.Event()
    stops = asyncio.gather(controller.async_stop(), controller.async_stop())
    await settle(hass)
    assert unit.sent == [SetSetpoints(heat=21.0)]
    unit.gate.set()
    await stops
    assert len(unit.sent) == 1
    await _assert_silent(hass, freezer, unit)


async def test_steerer_stop_cancels_a_stuck_write(
    hass: HomeAssistant, steerer: tuple[FakeUnit, SetpointSteerer]
) -> None:
    unit, controller = steerer
    async with asyncio.timeout(1):
        await controller.async_stop()
    assert unit.sent == [SetSetpoints(heat=23.0)]  # the unit never took it: nothing to restore


# --- smart control ------------------------------------------------------------------------


@pytest.fixture
async def smart(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[FakeUnit, SmartController, ParkRecords]:
    """Started with auto off and dynamic fan; the room is at the target."""
    unit = FakeUnit(room_temp=21.0, fan_speed=FanSpeed.SUPER_QUIET)
    records = ParkRecords(hass, entry.entry_id)
    await records.async_set_smart_fan(SERIAL, True)
    report(hass, 21)
    controller = SmartController(
        hass,
        entry,
        unit,  # type: ignore[arg-type]
        records,
        options=ControlOptions(smart_fan=True, auto_off=True, min_on=0, dwell=60),
        entity_id=SENSOR,
    )
    controller.async_start()
    await settle(hass)
    assert unit.sent == []
    return unit, controller, records


async def test_smart_control_parks_resumes_and_stops(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    smart: tuple[FakeUnit, SmartController, ParkRecords],
) -> None:
    unit, controller, records = smart
    report(hass, 22)
    await wait(hass, freezer, 31)
    assert unit.sent == []  # past the target, but not for long enough
    unit.gate = asyncio.Event()
    await wait(hass, freezer, 61)
    assert unit.sent == [SetPower(False)]
    unit.update()
    await wait(hass, freezer, 31)
    assert unit.sent == [SetPower(False)]  # one command at a time
    unit.gate.set()
    await settle(hass)
    assert controller.parked_mode is HvacMode.HEAT

    unit.sent.clear()
    report(hass, 19)
    await wait(hass, freezer, 60)
    assert unit.sent == []  # off for the minimum time first
    await wait(hass, freezer, 301)
    assert unit.sent[0] == SetMode(HvacMode.HEAT)
    assert controller.parked_mode is None
    # The controller looks again as soon as the resume is done, without waiting for a tick.
    assert unit.sent[1:] == [SetFanSpeed(FanSpeed.SUPER_POWERFUL)]

    await records.async_set(SERIAL, HvacMode.HEAT, unit.hub.clock.now())
    unit.sent.clear()
    await controller.async_stop()
    assert unit.sent == []
    assert records.get(SERIAL) is not None  # stays parked across a restart
    await _assert_silent(hass, freezer, unit)


async def test_failed_command_frees_smart_control(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    smart: tuple[FakeUnit, SmartController, ParkRecords],
) -> None:
    unit, _controller, _records = smart
    unit.error = HomeAssistantError("no")
    report(hass, 19)
    await settle(hass)
    assert unit.sent == [SetFanSpeed(FanSpeed.SUPER_POWERFUL)]
    unit.error = None
    await wait(hass, freezer, 121)
    assert len(unit.sent) == 2


async def test_smart_control_stop_cancels_a_stuck_command(
    hass: HomeAssistant, smart: tuple[FakeUnit, SmartController, ParkRecords]
) -> None:
    unit, controller, _records = smart
    unit.gate = asyncio.Event()
    report(hass, 19)
    await settle(hass)
    assert len(unit.sent) == 1
    async with asyncio.timeout(1):
        await controller.async_stop()
