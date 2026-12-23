"""Commands to one unit: order, merging, failures, cancelled callers and unloading."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import pytest
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.components.climate import HVACMode
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Command,
    SetFanSpeed,
    SetSetpoints,
    SetVane,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, VaneDirection
from custom_components.ha_kumo_ws.pykumo2.errors import (
    AuthenticationError,
    KumoError,
    RateLimitedError,
)
from custom_components.ha_kumo_ws.pykumo2.routing.policy import NoRouteError
from custom_components.ha_kumo_ws.storage import async_save_units

from .kumo import OFFICE, FakeAdapter, credentials


class Unit:
    """A local unit in heat mode that takes one message each time `finish` is called."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry, adapter: FakeAdapter) -> None:
        self._hass = hass
        self.entry = entry
        self.sent = adapter.sent
        self.sending = 0
        self._turns: asyncio.Queue[Exception | None] = asyncio.Queue()
        self._send = adapter.send
        adapter.send = self._gated  # type: ignore[method-assign]
        (self.entity_id,) = hass.states.async_entity_ids(CLIMATE_DOMAIN)

    async def _gated(self, body: bytes) -> dict[str, Any]:
        self.sending += 1
        assert self.sending == 1, "two commands at once"
        try:
            if (error := await self._turns.get()) is not None:
                raise error
            return await self._send(body)
        finally:
            self.sending -= 1

    def start(self, call: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        return self._hass.async_create_task(call)

    def _call(self, service: str, **data: Any) -> asyncio.Task[Any]:
        data[ATTR_ENTITY_ID] = self.entity_id
        return self.start(
            self._hass.services.async_call(CLIMATE_DOMAIN, service, data, blocking=True)
        )

    def fan(self, speed: str) -> asyncio.Task[Any]:
        return self._call("set_fan_mode", fan_mode=speed)

    def mode(self, mode: HVACMode) -> asyncio.Task[Any]:
        return self._call("set_hvac_mode", hvac_mode=mode)

    def temperature(self, celsius: float) -> asyncio.Task[Any]:
        return self._call("set_temperature", temperature=celsius)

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
    calls = [unit.fan("low"), unit.mode(HVACMode.COOL), unit.fan("quiet"), unit.temperature(24)]
    await unit.settle()
    assert unit.sent == []
    assert unit.sending == 1
    await unit.finish(2)
    assert [call.done() for call in calls] == [True, True, False, False]
    await unit.finish(2)
    # The temperature is for the mode that was set before it.
    assert unit.sent == [
        {"fanSpeed": "low"},
        {"mode": "cool"},
        {"fanSpeed": "quiet"},
        {"spCool": 24.0},
    ]


async def test_state_changes_before_the_unit_answers(hass: HomeAssistant, unit: Unit) -> None:
    unit.fan("quiet")
    state = hass.states.get(unit.entity_id)
    assert state is not None
    assert state.attributes["fan_mode"] == "quiet"
    assert unit.sent == []


async def test_waiting_temperatures_are_sent_once(unit: Unit) -> None:
    unit.fan("low")
    calls = [unit.temperature(celsius) for celsius in (20, 21, 22)]
    await unit.finish(2)
    assert unit.sent[1:] == [{"spHeat": 22.0}]
    assert all(call.done() and call.exception() is None for call in calls)


async def test_temperatures_are_not_moved_past_another_command(unit: Unit) -> None:
    for call in (lambda: unit.fan("low"), lambda: unit.temperature(20)) * 2:
        call()
    await unit.finish(4)
    assert unit.sent == [{"fanSpeed": "low"}, {"spHeat": 20.0}] * 2


async def test_temperature_does_not_join_one_that_is_being_sent(unit: Unit) -> None:
    for celsius in (20, 21, 22):
        unit.temperature(celsius)
    await unit.finish(3)
    assert unit.sent == [{"spHeat": 20.0}, {"spHeat": 22.0}]


async def test_failure_reaches_every_merged_caller_and_only_them(unit: Unit) -> None:
    unit.fan("low")
    merged = [unit.temperature(20), unit.temperature(22)]
    after = unit.fan("quiet")
    await unit.finish()
    await unit.finish(error=KumoError("no"))
    await unit.finish()
    assert [type(call.exception()) for call in merged] == [HomeAssistantError] * 2
    assert after.done()
    assert after.exception() is None
    assert unit.sent == [{"fanSpeed": "low"}, {"fanSpeed": "quiet"}]


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (KumoError("no"), "command_failed"),
        (RateLimitedError("no"), "cloud_rate_limited"),
        (AuthenticationError("no"), "cloud_auth_failed"),
        (ValueError("no"), "invalid_command"),
        (NoRouteError("no_credentials"), "no_credentials"),
    ],
)
async def test_failure_says_what_went_wrong(
    unit: Unit, caplog: pytest.LogCaptureFixture, error: Exception, key: str
) -> None:
    call = unit.fan("low")
    await unit.finish(error=error)
    raised = call.exception()
    assert isinstance(raised, HomeAssistantError)
    assert raised.translation_key == key
    assert "without a waiting caller" not in caplog.text
    assert "Traceback" not in caplog.text


# --- cancelled callers, such as a script that is stopped or restarted ------------------------


async def test_cancelled_call_that_still_waits_is_not_sent(
    unit: Unit, caplog: pytest.LogCaptureFixture
) -> None:
    unit.fan("low")
    waiting = unit.mode(HVACMode.COOL)
    unit.fan("quiet")
    waiting.cancel()
    await unit.finish(3)
    assert unit.sent == [{"fanSpeed": "low"}, {"fanSpeed": "quiet"}]
    assert "without a waiting caller" not in caplog.text


@pytest.mark.parametrize(("cancelled", "heat"), [(0, 22.0), (1, 20.0)], ids=["first", "last"])
async def test_cancelled_temperature_leaves_the_others_it_was_merged_with(
    unit: Unit, cancelled: int, heat: float
) -> None:
    unit.fan("low")
    calls = [unit.temperature(20), unit.temperature(22)]
    calls[cancelled].cancel()
    await unit.finish(2)
    assert unit.sent[1:] == [{"spHeat": heat}]
    assert calls[1 - cancelled].exception() is None


async def test_temperature_after_a_cancelled_one_is_sent(unit: Unit) -> None:
    unit.fan("low")
    unit.temperature(20).cancel()
    await unit.settle()
    unit.temperature(22)
    await unit.finish(3)
    assert unit.sent[1:] == [{"spHeat": 22.0}]


async def test_command_is_finished_when_its_caller_is_cancelled(
    unit: Unit, caplog: pytest.LogCaptureFixture
) -> None:
    unit.fan("low").cancel()
    await unit.finish()
    assert unit.sent == [{"fanSpeed": "low"}]
    assert "without a waiting caller" not in caplog.text

    unit.fan("quiet").cancel()
    await unit.finish(error=KumoError("no"))
    assert "Command delivery failed without a waiting caller" in caplog.text


async def test_failure_is_logged_if_the_caller_is_cancelled_at_that_moment(
    unit: Unit, caplog: pytest.LogCaptureFixture
) -> None:
    call = unit.fan("low")
    await unit.settle()
    finish = unit.finish(error=KumoError("no"))
    finish.send(None)  # the unit answers now, before anyone has heard about it
    call.cancel()
    await unit.settle()
    finish.close()
    assert "Command delivery failed without a waiting caller" in caplog.text


# --- unloading ----------------------------------------------------------------------------


async def test_unload_finishes_the_current_command_and_refuses_the_rest(
    hass: HomeAssistant, unit: Unit
) -> None:
    current, waiting = unit.fan("low"), unit.fan("quiet")
    unload = unit.start(hass.config_entries.async_unload(unit.entry.entry_id))
    await unit.settle()
    await unit.finish(3)
    assert await unload
    assert current.exception() is None
    assert isinstance(waiting.exception(), HomeAssistantError)
    assert unit.sent == [{"fanSpeed": "low"}]


# --- what no service can show ---------------------------------------------------------------


@pytest.fixture
def coordinator(unit: Unit) -> KumoDeviceCoordinator:
    found: KumoDeviceCoordinator = unit.entry.runtime_data.coordinators[OFFICE]
    return found


async def test_merged_setpoints_keep_both_sides(
    unit: Unit, coordinator: KumoDeviceCoordinator
) -> None:
    unit.fan("low")
    for setpoints in (SetSetpoints(heat=20), SetSetpoints(heat=22), SetSetpoints(cool=26)):
        unit.start(coordinator.async_execute(setpoints, coalesce="set_temperature"))
    await unit.finish(4)
    assert unit.sent[1:] == [{"spHeat": 22.0}, {"spCool": 26.0}]


async def test_only_setpoints_can_be_merged(unit: Unit, coordinator: KumoDeviceCoordinator) -> None:
    """Merging keeps one command, so anything else in it would be lost without a word."""
    unit.fan("low")
    calls = [
        unit.start(coordinator.async_execute(command, coalesce="set_temperature"))
        for command in (lambda _state: SetFanSpeed(FanSpeed.QUIET), SetSetpoints(heat=22))
    ]
    await unit.finish()
    assert all(isinstance(call.exception(), HomeAssistantError) for call in calls)


def _broken(_state: Any) -> Command:
    raise RuntimeError


def _rejected(_state: Any) -> Command:
    raise ValueError


@pytest.mark.parametrize(
    ("bad", "error"),
    [
        (SetVane(VaneDirection.VERTICAL), ServiceValidationError),
        (_rejected, ServiceValidationError),
        (_broken, HomeAssistantError),
    ],
    ids=["refused", "rejected", "crashed"],
)
async def test_command_that_cannot_be_sent_does_not_block_the_next(
    unit: Unit,
    coordinator: KumoDeviceCoordinator,
    caplog: pytest.LogCaptureFixture,
    bad: Command | Callable[[Any], Command],
    error: type[Exception],
) -> None:
    """A crash in our own code is logged with its traceback; a refused command is not."""
    first, second = unit.start(coordinator.async_execute(bad)), unit.fan("low")
    await unit.finish()
    assert type(first.exception()) is error
    assert second.done()
    assert unit.sent == [{"fanSpeed": "low"}]
    assert ("Traceback" in caplog.text) is (bad is _broken)


async def test_nothing_is_sent_during_an_exclusive_job(
    unit: Unit, coordinator: KumoDeviceCoordinator
) -> None:
    done = asyncio.Event()
    seen: list[int] = []

    async def job() -> None:
        seen.append(len(unit.sent))
        await done.wait()

    unit.fan("low")
    unit.start(coordinator.async_run_exclusive(job))
    unit.fan("quiet")
    await unit.finish(2)
    assert seen == [1]
    assert len(unit.sent) == 1
    done.set()
    await unit.settle()
    assert len(unit.sent) == 2


async def test_command_after_unloading_is_refused(
    hass: HomeAssistant, unit: Unit, coordinator: KumoDeviceCoordinator
) -> None:
    assert await hass.config_entries.async_unload(unit.entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_execute(SetFanSpeed(FanSpeed.LOW))
    assert unit.sent == []
