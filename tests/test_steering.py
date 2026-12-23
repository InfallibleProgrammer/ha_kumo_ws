"""Setpoint steering: what it learns, what it sends, and when it leaves the unit alone."""

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws import remote_steer
from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    SetPower,
    SetSetpoints,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode
from custom_components.ha_kumo_ws.remote_steer import SetpointSteerer, async_restore_targets
from custom_components.ha_kumo_ws.steer_model import SteerOptions
from custom_components.ha_kumo_ws.steer_records import SteerRecords

from .unit import SENSOR, SERIAL, FakeUnit, live, report, settle, wait

ISSUE = f"remote_temp_source_lost_{SERIAL}"
MINUTE = 60
HOUR = 60 * MINUTE

type Start = Callable[..., Awaitable[SetpointSteerer]]


@pytest.fixture
def unit() -> FakeUnit:
    """Heating to 21; its own sensor reads 2 degrees more than the room."""
    return FakeUnit(room_temp=22.0)


@pytest.fixture
def records(hass: HomeAssistant, entry: MockConfigEntry) -> SteerRecords:
    return SteerRecords(hass, entry.entry_id)


@pytest.fixture
def start(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    unit: FakeUnit,
    records: SteerRecords,
    monkeypatch: pytest.MonkeyPatch,
) -> Start:
    """Start steering with the room at 20, optionally with an offset it already learned."""
    monkeypatch.setattr(remote_steer, "SEED_DELAY_S", 0)  # has its own tests below

    async def _start(
        bias: float | None = None, stale_after: float | None = 600, **options: Any
    ) -> SetpointSteerer:
        records.record(SERIAL).bias.update(heat=bias, cool=bias)
        report(hass, 20)
        unit.update()
        steerer = SetpointSteerer(
            hass,
            entry,
            unit,  # type: ignore[arg-type]
            records,
            entity_id=SENSOR,
            options=SteerOptions(**{"trim": False, "warmup": 0, **options}),
            stale_after=stale_after,
            lost_after=1800,
        )
        steerer.async_start()
        await settle(hass)
        return steerer

    return _start


# --- the first target ---------------------------------------------------------------------


async def test_first_target_is_not_taken_from_an_old_answer(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(remote_steer, "SEED_DELAY_S", 30)
    steerer = await start(bias=2.0)  # the cloud still answers 21
    unit.update(sp_heat=23.0)  # and now the current value
    await wait(hass, freezer, 20)
    assert unit.sent == []
    assert steerer.targets[0] is None
    await wait(hass, freezer, 11)
    assert steerer.targets[0] == 23
    assert unit.sent == [SetSetpoints(heat=25.0)]


async def test_target_set_right_after_starting_is_used_at_once(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(remote_steer, "SEED_DELAY_S", 30)
    steerer = await start(bias=2.0)
    await steerer.async_set_targets(heat=19.0)
    assert unit.sent == [SetSetpoints(heat=21.0)]
    await wait(hass, freezer, 31)
    assert steerer.targets[0] == 19


# --- learning -----------------------------------------------------------------------------


async def test_learns_the_offset_and_steers_in_small_steps(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    steerer = await start()
    assert steerer.shift == 0
    await live(hass, freezer, unit, 2 * MINUTE, room=20)
    assert unit.sent == [SetSetpoints(heat=22.0)]  # one degree at a time
    await live(hass, freezer, unit, 4 * MINUTE, room=20)
    assert unit.sent[1:] == [SetSetpoints(heat=23.0)]
    await live(hass, freezer, unit, HOUR, room=20)
    assert len(unit.sent) == 2
    assert steerer.shift == 2
    assert steerer.targets == (21.0, 25.0)


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ({"power": False}, "off"),
        ({"mode": HvacMode.DRY}, "mode"),
        ({"hot_adjust": True}, "unit_managed"),
        ({"defrost": True}, "unit_managed"),
        ({"standby": True}, "standby"),
        ({"room_temp": 29.0}, "delta"),
        ({"room_temp": None}, "delta"),
        ({"mode": HvacMode.AUTO}, "auto_side"),
    ],
)
async def test_learns_nothing_from_an_unusable_state(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    start: Start,
    state: dict[str, Any],
    reason: str,
) -> None:
    unit.data = dataclasses.replace(unit.data, **state)
    steerer = await start()
    await live(hass, freezer, unit, 10 * MINUTE, room=20)
    diagnostics = steerer.diagnostics()
    assert diagnostics["freeze_reason"] == reason
    assert diagnostics["bias"] == {"heat": None, "cool": None}
    assert unit.sent == []


async def test_waits_for_the_warmup_after_every_power_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    steerer = await start(warmup=600)
    await live(hass, freezer, unit, 9 * MINUTE, room=20)
    assert steerer.diagnostics()["freeze_reason"] == "warmup"
    unit.update(power=False)
    unit.update(power=True)
    await live(hass, freezer, unit, 9 * MINUTE, room=20)
    assert steerer.diagnostics()["freeze_reason"] == "warmup"
    assert unit.sent == []
    await live(hass, freezer, unit, 3 * MINUTE, room=20)
    assert unit.sent == [SetSetpoints(heat=22.0)]


async def test_learns_nothing_when_the_unit_stops_reporting(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    unit.data = dataclasses.replace(unit.data, room_temp=20.0)
    steerer = await start()
    for _ in range(32):
        report(hass, 20)
        await wait(hass, freezer, 30)
    assert steerer.diagnostics()["freeze_reason"] == "stale_unit"


async def test_trim_closes_the_rest_of_the_gap_within_its_limit(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    unit.data = dataclasses.replace(unit.data, room_temp=20.0)  # both sensors agree
    steerer = await start(trim=True, trim_time=1800, max_trim=0.5)
    await live(hass, freezer, unit, 2 * HOUR, room=20)
    assert steerer.diagnostics()["trim"]["heat"] == 0.5
    assert unit.sent == [SetSetpoints(heat=21.5)]

    unit.sent.clear()
    unit.update(room_temp=22.0)
    await live(hass, freezer, unit, 3 * HOUR, room=22)
    assert steerer.diagnostics()["trim"]["heat"] == -0.5
    assert unit.data.sp_heat == 20.5


async def test_trim_stops_growing_at_the_units_highest_setpoint(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    unit.data = dataclasses.replace(unit.data, sp_heat=31.0, room_temp=30.0)
    steerer = await start(trim=True, trim_time=1800)
    await live(hass, freezer, unit, HOUR, room=30)
    assert steerer.diagnostics()["trim"]["heat"] == 0
    assert unit.sent == []


# --- what it sends ------------------------------------------------------------------------


async def test_shift_stays_within_the_units_range(unit: FakeUnit, start: Start) -> None:
    unit.data = dataclasses.replace(unit.data, sp_heat=30.0)
    steerer = await start(bias=4.0)
    assert unit.sent == [SetSetpoints(heat=31.0)]
    assert steerer.saturated


@pytest.mark.parametrize(
    ("active", "heat", "cool"), [(HvacMode.HEAT, 23.0, 27.0), (HvacMode.COOL, 20.0, 24.0)]
)
async def test_auto_mode_shifts_both_setpoints_by_the_active_side(
    unit: FakeUnit,
    records: SteerRecords,
    start: Start,
    active: HvacMode,
    heat: float,
    cool: float,
) -> None:
    unit.data = dataclasses.replace(unit.data, mode=HvacMode.AUTO, auto_active=active)
    records.record(SERIAL).trim.update(heat=0.0, cool=-3.0)
    steerer = await start(bias=2.0, trim=True)
    assert unit.sent == [SetSetpoints(heat=heat, cool=cool)]
    assert steerer.diagnostics()["side"] == active.value


async def test_cooling_shifts_only_the_cooling_setpoint(unit: FakeUnit, start: Start) -> None:
    unit.data = dataclasses.replace(unit.data, mode=HvacMode.COOL)
    await start(bias=2.0)
    assert unit.sent == [SetSetpoints(cool=27.0)]


async def test_a_mode_it_does_not_steer_gets_the_target_back(
    hass: HomeAssistant, unit: FakeUnit, start: Start
) -> None:
    steerer = await start(bias=2.0)
    unit.sent.clear()
    unit.update(mode=HvacMode.DRY)
    await settle(hass)
    assert unit.sent == [SetSetpoints(heat=21.0)]
    assert steerer.shift is None


async def test_failed_write_is_retried_after_a_minute(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    unit.error = HomeAssistantError("no")
    steerer = await start(bias=2.0)
    assert unit.sent == [SetSetpoints(heat=23.0)]
    assert steerer.shift == 0
    unit.error = None
    await live(hass, freezer, unit, 30, room=20)
    assert len(unit.sent) == 1
    await live(hass, freezer, unit, MINUTE, room=20)
    assert unit.sent[1:] == [SetSetpoints(heat=23.0)]


@pytest.mark.parametrize("problem", ["last_update_success", "device_available"])
async def test_sends_nothing_while_the_unit_is_unreachable(
    hass: HomeAssistant, unit: FakeUnit, start: Start, problem: str
) -> None:
    setattr(unit, problem, False)
    await start(bias=2.0)
    assert unit.sent == []
    setattr(unit, problem, True)
    unit.update()
    await settle(hass)
    assert unit.sent == [SetSetpoints(heat=23.0)]


# --- targets set in Home Assistant --------------------------------------------------------


async def test_new_target_is_sent_shifted(unit: FakeUnit, start: Start) -> None:
    steerer = await start(bias=2.0)
    unit.sent.clear()
    await steerer.async_set_targets(heat=22.2)
    assert unit.sent == [SetSetpoints(heat=24.0)]
    assert steerer.targets == (22.0, 25.0)


async def test_new_target_goes_out_together_with_its_command(unit: FakeUnit, start: Start) -> None:
    steerer = await start(bias=2.0)
    unit.sent.clear()
    on = SetPower(True)
    await steerer.async_set_targets(cool=24, command=on, mode=HvacMode.COOL)
    assert unit.sent == [Batch((on, SetSetpoints(cool=26.0)))]


async def test_failed_target_is_reported_and_sent_again(
    hass: HomeAssistant, unit: FakeUnit, start: Start
) -> None:
    steerer = await start(bias=2.0)
    unit.sent.clear()
    unit.error = HomeAssistantError("no")
    with pytest.raises(HomeAssistantError, match="no"):
        await steerer.async_set_targets(heat=24)
    unit.error = None
    unit.update()
    await settle(hass)
    assert unit.sent == [SetSetpoints(heat=26.0)] * 2


# --- changes made outside Home Assistant --------------------------------------------------


async def test_outside_change_becomes_the_target_once_it_lasts(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    steerer = await start(bias=2.0)
    await live(hass, freezer, unit, 2 * MINUTE, room=20)
    unit.sent.clear()
    unit.update(sp_heat=18.0)
    await live(hass, freezer, unit, 30, room=20)
    assert steerer.targets == (21.0, 25.0)
    unit.update(sp_heat=23.0)  # it was a glitch
    await live(hass, freezer, unit, 2 * MINUTE, room=20)
    assert steerer.targets == (21.0, 25.0)
    assert unit.sent == []

    unit.update(sp_heat=18.0)
    await live(hass, freezer, unit, 90, room=20)
    assert steerer.targets == (18.0, 25.0)
    assert unit.sent == [SetSetpoints(heat=20.0)]


async def test_pauses_when_something_else_keeps_changing_the_setpoint(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    steerer = await start(warmup=600)  # nothing learned yet, so it only watches
    for setpoint in (18.0, 19.0, 20.0, 18.0):
        assert steerer.diagnostics()["paused_until"] is None
        unit.update(sp_heat=setpoint)
        await live(hass, freezer, unit, 90, room=20)
    assert steerer.diagnostics()["external_changes"] == 4
    assert "steering paused for 30 min" in caplog.text
    await live(hass, freezer, unit, 28 * MINUTE, room=20)
    assert steerer.diagnostics()["bias"]["heat"] == 2
    assert unit.sent == []
    await live(hass, freezer, unit, 3 * MINUTE, room=20)
    assert unit.sent == [SetSetpoints(heat=20.0)]


async def test_an_unsteered_side_follows_the_unit(unit: FakeUnit, start: Start) -> None:
    steerer = await start()
    unit.update(sp_cool=27.0)
    assert steerer.targets == (21.0, 27.0)


# --- losing the sensor --------------------------------------------------------------------


async def test_lost_sensor_restores_the_target_until_it_returns(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unit: FakeUnit, start: Start
) -> None:
    issues = ir.async_get(hass)
    await start(bias=2.0)
    unit.sent.clear()
    await live(hass, freezer, unit, 29 * MINUTE, room="unavailable")
    assert unit.sent == []
    assert not issues.async_get_issue(DOMAIN, ISSUE)
    await live(hass, freezer, unit, 2 * MINUTE, room="unavailable")
    assert unit.sent == [SetSetpoints(heat=21.0)]
    assert issues.async_get_issue(DOMAIN, ISSUE)

    await live(hass, freezer, unit, 30, room=20)
    assert unit.sent[1:] == [SetSetpoints(heat=23.0)]
    assert not issues.async_get_issue(DOMAIN, ISSUE)


@pytest.mark.parametrize(
    ("error", "attempts"), [(HomeAssistantError("no"), 3), (ServiceValidationError("no"), 1)]
)
async def test_failed_restore_is_retried_unless_the_unit_refuses_it(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    start: Start,
    error: HomeAssistantError,
    attempts: int,
) -> None:
    await start(bias=2.0)
    unit.sent.clear()
    unit.error = error
    unit.update(mode=HvacMode.DRY)
    await settle(hass)
    await live(hass, freezer, unit, 150, room=20)
    assert unit.sent == [SetSetpoints(heat=21.0)] * attempts


async def test_sensor_timeout_defaults_to_the_longest_without_history(start: Start) -> None:
    steerer = await start(stale_after=None)
    assert steerer.stale_after == 1800
    assert steerer.remote_temp == 20


# --- after a restart ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reported", "target"),
    [(23.0, 21.0), (18.0, 18.0)],
    ids=["still ours", "changed while Home Assistant was off"],
)
async def test_restart_keeps_the_target_unless_the_unit_was_changed(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    unit: FakeUnit,
    records: SteerRecords,
    start: Start,
    reported: float,
    target: float,
) -> None:
    saved = SteerRecords(hass, entry.entry_id)
    record = saved.record(SERIAL)
    record.targets["heat"], record.written["heat"] = 21.0, 23.0
    await saved.async_save()

    await records.async_load()
    assert records.pending(SERIAL)
    unit.data = dataclasses.replace(unit.data, sp_heat=reported)
    steerer = await start(bias=2.0)
    assert steerer.targets == (target, 25.0)
    assert unit.data.sp_heat == target + 2


async def test_damaged_records_load_as_empty(
    hass_storage: dict[str, Any], entry: MockConfigEntry, records: SteerRecords
) -> None:
    hass_storage[f"{DOMAIN}.{entry.entry_id}.steer"] = {
        "version": 1,
        "data": {
            "bad": 5,
            SERIAL: {
                "targets": {"heat": 20, "cool": "warm"},
                "written": 3,
                "trim": {"heat": True},
                "auto_side": "up",
            },
        },
    }
    await records.async_load()
    assert records.serials() == {SERIAL}
    record = records.record(SERIAL)
    assert record.targets == {"heat": 20.0, "cool": None}
    assert record.trim == {"heat": 0.0, "cool": 0.0}
    assert record.auto_side is None
    assert not records.pending(SERIAL)


# --- steering turned off while the unit is still shifted ----------------------------------


@pytest.fixture
def shifted(unit: FakeUnit, records: SteerRecords, monkeypatch: pytest.MonkeyPatch) -> SteerRecords:
    """The unit still holds 23 for a target of 21, and retries don't wait."""
    monkeypatch.setattr(remote_steer, "RESTORE_RETRY_S", 0)
    unit.data = dataclasses.replace(unit.data, sp_heat=23.0)
    record = records.record(SERIAL)
    record.targets["heat"], record.written["heat"] = 21.0, 23.0
    return records


async def test_leftover_shift_is_restored_once_the_unit_answers(
    hass: HomeAssistant,
    unit: FakeUnit,
    shifted: SteerRecords,
    caplog: pytest.LogCaptureFixture,
) -> None:
    known = unit.data
    unit.data = dataclasses.replace(known, sp_heat=None, sp_cool=None)
    unit.error = HomeAssistantError("offline")
    task = hass.async_create_task(async_restore_targets(unit, shifted))  # type: ignore[arg-type]
    for _ in range(3):
        await asyncio.sleep(0)
    assert unit.sent == []
    unit.data = known
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(unit.sent) > 1
    unit.error = None
    await task
    assert unit.data.sp_heat == 21.0
    assert not shifted.pending(SERIAL)
    assert caplog.text.count("Could not restore the setpoint") == 1


async def test_leftover_shift_is_dropped_when_the_unit_refuses(
    unit: FakeUnit, shifted: SteerRecords
) -> None:
    unit.error = ServiceValidationError("no")
    await async_restore_targets(unit, shifted)  # type: ignore[arg-type]
    assert unit.sent == [SetSetpoints(heat=21.0)]
    assert not shifted.pending(SERIAL)


async def test_leftover_shift_is_left_alone_after_an_outside_change(
    unit: FakeUnit, shifted: SteerRecords
) -> None:
    unit.data = dataclasses.replace(unit.data, sp_heat=19.0)
    await async_restore_targets(unit, shifted)  # type: ignore[arg-type]
    assert unit.sent == []
    assert not shifted.pending(SERIAL)
