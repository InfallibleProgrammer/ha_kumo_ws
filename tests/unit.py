"""A stand-in for one unit's coordinator, and helpers to drive the background controllers."""

import asyncio
import dataclasses
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.kumo_comfort.pykumo2.clock import SystemClock
from custom_components.kumo_comfort.pykumo2.domain.capabilities import Capabilities
from custom_components.kumo_comfort.pykumo2.domain.commands import (
    Batch,
    SetFanSpeed,
    SetMode,
    SetPower,
    SetSetpoints,
    SetTempSource,
)
from custom_components.kumo_comfort.pykumo2.domain.enums import HvacMode
from custom_components.kumo_comfort.pykumo2.domain.state import DeviceState

SENSOR = "sensor.room"
SERIAL = "S1"


class FakeUnit:
    """A coordinator that applies commands to its own state."""

    def __init__(self, **state: Any) -> None:
        self.serial = SERIAL
        self.device = SimpleNamespace(name="Office")
        self.data = dataclasses.replace(
            DeviceState(SERIAL),
            **{"power": True, "mode": HvacMode.HEAT, "sp_heat": 21.0, "sp_cool": 25.0, **state},
        )
        self.capabilities = Capabilities.default()
        self.link_is_local = self.device_available = self.last_update_success = True
        self.hub = SimpleNamespace(
            clock=SystemClock(),
            cn105_interval=90,
            services=SimpleNamespace(
                targets=lambda _serial, state: (state.sp_heat, state.sp_cool),
                remote_stale_after=lambda _serial: 900.0,
            ),
        )
        self.sent: list[Any] = []
        self.status_requests = 0
        self.gate: asyncio.Event | None = None  # commands wait here while set
        self.error: HomeAssistantError | None = None
        self.listeners: list[Callable[[], None]] = []

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def async_update_listeners(self) -> None:
        for listener in list(self.listeners):
            listener()

    def update(self, *, pushed: bool = True, **state: Any) -> None:
        """A live update, or a poll result."""
        now = self.hub.clock.now()
        if pushed and "power" in state:
            state["power_pushed_at"] = now
        self.data = dataclasses.replace(self.data, updated_at=now, **state)
        self.async_update_listeners()

    async def async_request_status(self) -> None:
        self.status_requests += 1

    async def async_execute(self, command: Any, *, coalesce: str | None = None) -> None:
        command = command(self.data) if callable(command) else command
        self.sent.append(command)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        match command:
            case Batch(commands=commands):
                for part in commands:
                    self._apply(part)
            case _:
                self._apply(command)

    def _apply(self, command: Any) -> None:
        match command:
            case SetTempSource(source=source):
                self.data = dataclasses.replace(self.data, temp_source=source)
            case SetPower(on=on):
                self.data = dataclasses.replace(self.data, power=on)
            case SetMode(mode=mode):
                self.data = dataclasses.replace(self.data, power=True, mode=mode)
            case SetSetpoints(heat=heat, cool=cool):
                self.data = dataclasses.replace(
                    self.data,
                    sp_heat=self.data.sp_heat if heat is None else heat,
                    sp_cool=self.data.sp_cool if cool is None else cool,
                )
            case SetFanSpeed(speed=speed):
                self.data = dataclasses.replace(self.data, fan_speed=speed)


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done()
    for _ in range(5):
        await asyncio.sleep(0)


async def wait(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await settle(hass)


def report(hass: HomeAssistant, value: float | str) -> None:
    hass.states.async_set(SENSOR, str(value), {"unit_of_measurement": "°C"}, force_update=True)


async def live(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    unit: FakeUnit,
    seconds: float,
    room: float | str,
) -> None:
    """Let time pass while the unit keeps answering and the room sensor keeps reporting."""
    for _ in range(int(seconds // 30)):
        report(hass, room)
        unit.update()
        await wait(hass, freezer, 30)
