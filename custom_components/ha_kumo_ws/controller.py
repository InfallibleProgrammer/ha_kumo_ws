"""Base for the background controllers that run next to one unit's coordinator."""

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, ClassVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from .const import DOMAIN
from .coordinator import KumoDeviceCoordinator
from .pykumo2.util.redact import short_serial


class UnitController:
    """Owns one unit's listeners, timers and tasks, and ends them all on stop."""

    _task_label: ClassVar[str]

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, coordinator: KumoDeviceCoordinator
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._serial = coordinator.serial
        self._clock = coordinator.hub.clock
        self._stopping = False
        self._busy = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._unsubs: list[Callable[[], None]] = []

    @callback
    def async_start(self) -> None:
        """Subscribe and start working."""
        raise NotImplementedError

    async def async_stop(self) -> None:
        """Unsubscribe, then cancel pending work and wait for it."""
        self._stopping = True
        while self._unsubs:
            self._unsubs.pop()()
        self._cancel_timers()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @callback
    def _cancel_timers(self) -> None:
        """Cancel one-shot timers, which are not in _unsubs."""

    @callback
    def _on_coordinator(self, action: Callable[[], None]) -> None:
        self._unsubs.append(self._coordinator.async_add_listener(action))

    @callback
    def _on_interval(self, seconds: float, action: Callable[[datetime], None]) -> None:
        self._unsubs.append(
            async_track_time_interval(
                self._hass, action, timedelta(seconds=seconds), cancel_on_shutdown=True
            )
        )

    @callback
    def _on_entity(
        self, entity_id: str, action: Callable[[Event[EventStateChangedData]], None]
    ) -> None:
        self._unsubs.append(async_track_state_change_event(self._hass, [entity_id], action))

    def _spawn(self, coro: Coroutine[Any, Any, None], what: str) -> None:
        """Run coro until it is done or the controller stops."""
        task = self._entry.async_create_background_task(
            self._hass, coro, f"{DOMAIN} {short_serial(self._serial)} {self._task_label} {what}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @contextmanager
    def _hold(self) -> Iterator[None]:
        """Mark the controller busy, so it doesn't start other work meanwhile."""
        self._busy += 1
        try:
            yield
        finally:
            self._busy -= 1
