"""Commands to one unit: order, merging, failures, cancelled callers and unloading.

They are sent through the coordinator, because a service call can't show who was cancelled when.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Command,
    SetFanSpeed,
    SetMode,
    SetSetpoints,
    SetTempSource,
    SetVane,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import (
    FanSpeed,
    HvacMode,
    TempSource,
    VaneDirection,
)
from custom_components.ha_kumo_ws.pykumo2.errors import KumoError
from custom_components.ha_kumo_ws.storage import async_save_units

from .kumo import OFFICE, FakeAdapter, credentials

FAN = SetFanSpeed(FanSpeed.LOW)
SOURCE = SetTempSource(TempSource.RETURNAIR)


class Unit:
    """A local unit that takes one command each time `finish` is called."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry, adapter: FakeAdapter) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = entry.runtime_data.coordinators[OFFICE]
        self.adapter = adapter
        self.sending = 0
        self._turns: asyncio.Queue[Exception | None] = asyncio.Queue()
        self._send = adapter.send
        adapter.send = self._gated  # type: ignore[method-assign]

    async def _gated(self, body: bytes) -> dict[str, Any]:
        self.sending += 1
        assert self.sending == 1, "two commands at once"
        try:
            if (error := await self._turns.get()) is not None:
                raise error
            return await self._send(body)
        finally:
            self.sending -= 1

    @property
    def sent(self) -> list[dict[str, Any]]:
        return self.adapter.sent

    def call(self, command: Any) -> asyncio.Task[None]:
        """Send a command as a caller of its own; setpoints may merge, as in the climate entity."""
        merge = callable(command) or isinstance(command, SetSetpoints)
        return self.hass.async_create_task(
            self.coordinator.async_execute(command, coalesce="set_temperature" if merge else None)
        )

    async def finish(self, count: int = 1, error: Exception | None = None) -> None:
        for _ in range(count):
            self._turns.put_nowait(error)
        await self.settle()

    async def settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0)


@pytest.fixture
async def unit(hass: HomeAssistant, adapters: dict[str, FakeAdapter]) -> AsyncIterator[Unit]:
    await async_save_units(hass, "local:test", [credentials(OFFICE)])
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="local:test", data={"setup_method": "local_backup"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    unit = Unit(hass, entry, adapters[OFFICE])
    yield unit
    await unit.finish(20)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_commands_are_sent_one_at_a_time_in_call_order(unit: Unit) -> None:
    calls = [
        unit.call(c) for c in (FAN, SetMode(HvacMode.COOL), SOURCE, SetFanSpeed(FanSpeed.QUIET))
    ]
    await unit.settle()
    assert unit.sent == [] and unit.sending == 1
    await unit.finish(2)
    assert [call.done() for call in calls] == [True, True, False, False]
    await unit.finish(2)
    assert [next(iter(body)) for body in unit.sent] == [
        "fanSpeed",
        "mode",
        "tempSource",
        "fanSpeed",
    ]


async def test_state_changes_as_soon_as_an_idle_unit_is_called(
    hass: HomeAssistant, unit: Unit
) -> None:
    unit.call(SetFanSpeed(FanSpeed.QUIET))
    (climate,) = hass.states.async_all("climate")
    assert climate.attributes["fan_mode"] == "quiet" and unit.sent == []


async def test_waiting_setpoints_are_sent_together(unit: Unit) -> None:
    """The newest value of each side wins, and every caller gets the result."""
    unit.call(FAN)
    calls = [
        unit.call(SetSetpoints(heat=20)),
        unit.call(SetSetpoints(cool=26)),
        unit.call(lambda _state: SetSetpoints(heat=22)),
    ]
    await unit.finish(4)
    assert unit.sent[1:] == [{"spHeat": 22.0}, {"spCool": 26.0}]
    assert all(call.done() and call.exception() is None for call in calls)


async def test_setpoints_are_not_moved_past_another_command(unit: Unit) -> None:
    unit.call(FAN)
    for command in (SetSetpoints(heat=20), SOURCE, SetSetpoints(heat=22)):
        unit.call(command)
    await unit.finish(4)
    assert [next(iter(body)) for body in unit.sent] == [
        "fanSpeed",
        "spHeat",
        "tempSource",
        "spHeat",
    ]
    assert unit.sent[3] == {"spHeat": 22.0}


async def test_setpoints_do_not_join_one_that_is_being_sent(unit: Unit) -> None:
    for heat in (20, 21, 22):
        unit.call(SetSetpoints(heat=heat))
    await unit.finish(3)
    assert unit.sent == [{"spHeat": 20.0}, {"spHeat": 22.0}]


async def test_command_is_built_from_the_state_when_it_is_sent(unit: Unit) -> None:
    def build(state: Any) -> Command:
        return SetSetpoints(cool=24) if state.mode is HvacMode.COOL else SetSetpoints(heat=24)

    for command in (FAN, SetMode(HvacMode.COOL), build):
        unit.call(command)
    await unit.finish(3)
    assert unit.sent[2] == {"spCool": 24.0}


# --- failures -----------------------------------------------------------------------------


async def test_failure_reaches_every_merged_caller_and_only_them(unit: Unit) -> None:
    unit.call(FAN)
    merged = [unit.call(SetSetpoints(heat=heat)) for heat in (20, 22)]
    after = unit.call(SOURCE)
    await unit.finish()
    await unit.finish(error=KumoError("no"))
    await unit.finish()
    assert [type(call.exception()) for call in merged] == [HomeAssistantError] * 2
    assert after.done() and after.exception() is None
    assert [next(iter(body)) for body in unit.sent] == ["fanSpeed", "tempSource"]


def _broken(_state: Any) -> Command:
    raise RuntimeError


@pytest.mark.parametrize(
    ("bad", "error"),
    [(SetVane(VaneDirection.VERTICAL), ServiceValidationError), (_broken, HomeAssistantError)],
    ids=["refused", "crashed"],
)
async def test_command_that_cannot_be_sent_does_not_block_the_next(
    unit: Unit, bad: Command | Callable[[Any], Command], error: type[Exception]
) -> None:
    first, second = unit.call(bad), unit.call(FAN)
    await unit.finish()
    assert type(first.exception()) is error
    assert second.done() and len(unit.sent) == 1


# --- cancelled callers --------------------------------------------------------------------


async def test_cancelled_call_that_still_waits_is_not_sent(unit: Unit) -> None:
    unit.call(FAN)
    waiting = unit.call(SOURCE)
    unit.call(SetFanSpeed(FanSpeed.QUIET))
    waiting.cancel()
    await unit.finish(3)
    assert [next(iter(body)) for body in unit.sent] == ["fanSpeed", "fanSpeed"]


@pytest.mark.parametrize(("cancelled", "heat"), [(0, 22.0), (1, 20.0)], ids=["first", "last"])
async def test_cancelled_setpoint_leaves_the_others_it_was_merged_with(
    unit: Unit, cancelled: int, heat: float
) -> None:
    unit.call(FAN)
    calls = [unit.call(SetSetpoints(heat=20)), unit.call(SetSetpoints(heat=22))]
    calls[cancelled].cancel()
    await unit.finish(2)
    assert unit.sent[1:] == [{"spHeat": heat}]
    assert calls[1 - cancelled].exception() is None


async def test_setpoint_after_a_cancelled_one_is_sent(unit: Unit) -> None:
    unit.call(FAN)
    unit.call(SetSetpoints(heat=20)).cancel()
    await unit.settle()
    unit.call(SetSetpoints(heat=22))
    await unit.finish(3)
    assert unit.sent[1:] == [{"spHeat": 22.0}]


async def test_command_is_finished_when_its_caller_is_cancelled(
    unit: Unit, caplog: pytest.LogCaptureFixture
) -> None:
    unit.call(FAN).cancel()
    await unit.finish()
    assert len(unit.sent) == 1 and "without a waiting caller" not in caplog.text

    unit.call(SOURCE).cancel()
    await unit.finish(error=KumoError("no"))
    assert "Command delivery failed without a waiting caller" in caplog.text


# --- sharing the unit ---------------------------------------------------------------------


async def test_exclusive_job_takes_its_turn(hass: HomeAssistant, unit: Unit) -> None:
    done = asyncio.Event()
    seen: list[int] = []

    async def job() -> None:
        seen.append(len(unit.sent))
        await done.wait()

    unit.call(FAN)
    hass.async_create_task(unit.coordinator.async_run_exclusive(job))
    unit.call(SOURCE)
    await unit.finish(2)
    assert seen == [1] and len(unit.sent) == 1
    done.set()
    await unit.settle()
    assert len(unit.sent) == 2


async def test_unload_finishes_the_current_command_and_refuses_the_rest(
    hass: HomeAssistant, unit: Unit
) -> None:
    current, waiting = unit.call(FAN), unit.call(SOURCE)
    unload = hass.async_create_task(hass.config_entries.async_unload(unit.entry.entry_id))
    await unit.settle()
    late = unit.call(FAN)
    await unit.finish(3)
    assert await unload
    assert current.exception() is None
    assert isinstance(waiting.exception(), HomeAssistantError)
    assert isinstance(late.exception(), HomeAssistantError)
    assert [next(iter(body)) for body in unit.sent] == ["fanSpeed"]
