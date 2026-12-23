"""The commands of one unit: sent one at a time, in the order they were called."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import DOMAIN
from .pykumo2.domain.commands import Command, SetSetpoints
from .pykumo2.domain.state import DeviceState
from .pykumo2.errors import AuthenticationError, KumoError, RateLimitedError
from .pykumo2.routing.policy import NoRouteError
from .pykumo2.util.redact import short_serial

_LOGGER = logging.getLogger(__name__)

type CommandBuilder = Callable[[DeviceState], Command]


@dataclass(slots=True, eq=False)
class _Delivery:
    """One turn at the unit: a command, or the setpoint changes that are sent together."""

    key: str | None
    # What each caller asked for. A caller that is cancelled is taken out.
    calls: dict[object, Command | CommandBuilder] = field(default_factory=dict)
    started: bool = False
    task: asyncio.Task[HomeAssistantError | None] | None = None

    def accepts(self, key: str | None) -> bool:
        """A setpoint change can join until sending starts, unless every caller has left."""
        return key is not None and key == self.key and not self.started and bool(self.calls)


class CommandQueue:
    """Each delivery is a task that waits for the lock, which is handed out in call order."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        serial: str,
        send: Callable[[Command | CommandBuilder], Awaitable[None]],
    ) -> None:
        self.lock = asyncio.Lock()
        self._hass = hass
        self._entry = entry
        self._serial = serial
        self._send = send
        self._last = _Delivery(None)
        self._tasks: set[asyncio.Task[HomeAssistantError | None]] = set()
        self._closing = False

    async def async_execute(
        self, command: Command | CommandBuilder, coalesce: str | None = None
    ) -> None:
        """Send a command and wait for the result; setpoints with the same key are merged.

        Only the newest delivery can be joined, so nothing is moved past another command. A
        command that is already being sent is finished, even if its caller is cancelled.
        """
        if self._closing:
            raise command_error(KumoError())
        if not callable(command) and not isinstance(command, SetSetpoints):
            coalesce = None
        caller = object()
        delivery = self._last
        if delivery.accepts(coalesce):
            delivery.calls[caller] = command
        else:
            delivery = self._last = _Delivery(coalesce, {caller: command})
            delivery.task = self._entry.async_create_background_task(
                self._hass,
                self._async_deliver(delivery),
                f"{DOMAIN} {short_serial(self._serial)} command",
            )
            self._tasks.add(delivery.task)
            delivery.task.add_done_callback(partial(self._delivered, delivery))
        assert delivery.task is not None
        try:
            error = await asyncio.shield(delivery.task)
        except asyncio.CancelledError:
            del delivery.calls[caller]
            if not delivery.started and not delivery.calls:
                delivery.task.cancel()
            raise
        if error is not None:
            raise error

    async def _async_deliver(self, delivery: _Delivery) -> HomeAssistantError | None:
        """Send when it's this delivery's turn. Returns the error, for every caller to raise."""
        async with self.lock:
            delivery.started = True
            if self._closing:
                return command_error(KumoError())
            try:
                await self._send(_merged(list(delivery.calls.values())))
            except HomeAssistantError as err:
                return err
            except (KumoError, ValueError) as err:
                return command_error(err)
            except Exception as err:
                _LOGGER.exception(
                    "Unexpected error in a command for %s", short_serial(self._serial)
                )
                return command_error(err)
            return None

    @callback
    def _delivered(
        self, delivery: _Delivery, task: asyncio.Task[HomeAssistantError | None]
    ) -> None:
        self._tasks.discard(task)
        if task.cancelled() or delivery.calls or (error := task.result()) is None:
            return
        _LOGGER.warning(
            "Command delivery failed without a waiting caller (%s)", type(error).__name__
        )

    async def async_close(self) -> None:
        """Finish the command being sent and refuse the rest."""
        self._closing = True
        await asyncio.gather(*self._tasks, return_exceptions=True)


def _merged(commands: Sequence[Command | CommandBuilder]) -> Command | CommandBuilder:
    """One setpoint command with the newest value of each side."""
    if len(commands) == 1:
        return commands[0]

    def build(state: DeviceState) -> Command:
        heat = cool = None
        for command in commands:
            setpoints = command(state) if callable(command) else command
            if not isinstance(setpoints, SetSetpoints):
                raise TypeError("only setpoints can be merged")
            heat = heat if setpoints.heat is None else setpoints.heat
            cool = cool if setpoints.cool is None else setpoints.cool
        return SetSetpoints(heat=heat, cool=cool)

    return build


def command_error(err: Exception) -> HomeAssistantError:
    """What Home Assistant shows when a command fails."""
    if isinstance(err, NoRouteError):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key=err.reason)
    if isinstance(err, ValueError):
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_command",
            translation_placeholders={"error": str(err)},
        )
    if isinstance(err, RateLimitedError):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key="cloud_rate_limited")
    if isinstance(err, AuthenticationError):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key="cloud_auth_failed")
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="command_failed",
        translation_placeholders={"error": type(err).__name__},
    )
