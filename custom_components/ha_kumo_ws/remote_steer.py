"""SetpointSteerer: steer a unit's setpoint so a Home Assistant sensor settles at the target."""

import asyncio
import logging
from collections import deque
from collections.abc import Coroutine, Mapping
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .action import unit_action
from .cn105_task import fresh_telemetry
from .controller import UnitController
from .coordinator import KumoDeviceCoordinator
from .pykumo2.domain.commands import Batch, Command, SetSetpoints, round_half
from .pykumo2.domain.enums import HvacMode
from .pykumo2.domain.state import DeviceState
from .pykumo2.util.redact import short_serial
from .remote_temp import (
    async_longest_report_gap,
    auto_stale_after,
    default_stale_after,
    fresh_celsius,
)
from .repairs import ISSUE_REMOTE_TEMP_LOST, async_clear_unit_issue, async_raise_unit_issue
from .steer_model import (
    COOL,
    ECHO_DEPTH,
    ECHO_S,
    HEAT,
    MATCH_C,
    SIDES,
    STEER_MODES,
    SteerOptions,
    clamp,
    ema,
    freeze_reason,
    is_ours,
    quantize,
    shift_bounds,
    side_value,
    steered_sides,
)
from .steer_records import SteerRecord, SteerRecords

_LOGGER = logging.getLogger(__name__)

EVAL_S = 30
# The cloud can answer with a setpoint from about 20 s ago; don't take that as the target.
SEED_DELAY_S = 30.0
DERIVE_INTERVAL_S = 21600
BIAS_LIMIT_C = 6.0
SLOW_FACTOR = 4.0
MAX_DT_S = 120.0
TRIM_DEADBAND_C = 0.2
MAX_STEP_C = 1.0
RETRY_S = 60.0
CONFIRM_S = 60.0
EXTERNAL_WINDOW_S = 600.0
EXTERNAL_LIMIT = 3
PAUSE_S = 1800.0
RESTORE_RETRY_S = 60.0


def _restore_values(
    record: SteerRecord,
    state: DeviceState,
    history: Mapping[str, list[tuple[float, float]]],
    now: float,
) -> dict[str, float]:
    """Targets for sides that still hold our written value."""
    values: dict[str, float] = {}
    for side in SIDES:
        written, target = record.written[side], record.targets[side]
        reported = side_value(state, side)
        if written is None or target is None or reported is None:
            continue
        ours = is_ours(reported, written, history.get(side, []), now)
        if ours and abs(reported - target) >= MATCH_C:
            values[side] = target
    return values


async def async_restore_targets(coordinator: KumoDeviceCoordinator, records: SteerRecords) -> None:
    """The unit is left shifted without a steerer: write the targets back, retrying until done."""
    serial = coordinator.serial
    warned = False
    while (record := records.get(serial)) is not None and record.pending:
        state = coordinator.data
        if state.sp_heat is None and state.sp_cool is None:
            await asyncio.sleep(RESTORE_RETRY_S)
            continue
        values = _restore_values(record, state, {}, coordinator.hub.clock.now())
        if not values:
            break
        try:
            await coordinator.async_execute(
                SetSetpoints(heat=values.get(HEAT), cool=values.get(COOL)),
                coalesce="set_temperature",
            )
        except ServiceValidationError as err:
            _LOGGER.warning("Could not restore the setpoint of %s: %s", short_serial(serial), err)
            break
        except HomeAssistantError as err:
            if not warned:
                warned = True
                _LOGGER.warning(
                    "Could not restore the setpoint of %s: %s", short_serial(serial), err
                )
        else:
            break
        await asyncio.sleep(RESTORE_RETRY_S)
    await records.async_clear_written(serial)
    await records.async_forget_targets(serial)


class SetpointSteerer(UnitController):
    """Writes target + bias + trim to one cloud unit so the mapped sensor reaches the target."""

    _task_label = "steer"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: KumoDeviceCoordinator,
        records: SteerRecords,
        *,
        entity_id: str,
        options: SteerOptions,
        stale_after: float | None,
        lost_after: float,
    ) -> None:
        super().__init__(hass, entry, coordinator)
        self._records = records
        self.entity_id = entity_id
        self.options = options
        self._auto_stale = stale_after is None
        self._stale_after = default_stale_after(stale_after)
        self._lost_after = float(lost_after)
        self._record = records.record(self._serial)
        self._epoch = 0
        now = self._clock.now()
        state = coordinator.data
        self._power = state.power
        self._mode = state.mode
        self._started_at = now
        self._active_since = now
        self._unchecked = {side for side in SIDES if self._record.written[side] is not None}
        self._history: dict[str, deque[tuple[float, float]]] = {
            side: deque(maxlen=ECHO_DEPTH) for side in SIDES
        }
        self._candidates: dict[str, tuple[float, float]] = {}
        self._external: deque[float] = deque()
        self._paused_until = 0.0
        self._retry_at = 0.0
        self._written_at: float | None = None
        self._sample_at: float | None = None
        self._missing_since: float | None = None
        self._lost = False
        self._force = True
        self._saturated = False
        self._freeze: str | None = None

    @property
    def targets(self) -> tuple[float | None, float | None]:
        """Virtual heat and cool targets."""
        return self._record.targets[HEAT], self._record.targets[COOL]

    @property
    def remote_temp(self) -> float | None:
        """Fresh mapped sensor value in C, else None."""
        return fresh_celsius(self._hass.states.get(self.entity_id), self._stale_after)

    @property
    def stale_after(self) -> float:
        """Seconds without a report before the sensor counts as stale."""
        return self._stale_after

    @property
    def saturated(self) -> bool:
        """The last shift was clipped by the unit's setpoint range."""
        return self._saturated

    @property
    def shift(self) -> float | None:
        """Applied setpoint shift in C on the steered side, 0 when unshifted."""
        side = self._side(self._coordinator.data)
        if side is None:
            return None
        written, target = self._record.written[side], self._record.targets[side]
        return 0.0 if written is None or target is None else written - target

    @callback
    def async_start(self) -> None:
        self._on_coordinator(self._evaluate)
        self._on_interval(EVAL_S, self._on_tick)
        self._on_entity(self.entity_id, self._on_sensor)
        if self._auto_stale:
            self._on_interval(DERIVE_INTERVAL_S, self._on_derive)
            self._spawn(self._async_derive_stale_after(), "derive")
        self._evaluate()

    async def async_stop(self) -> None:
        """Cancel timers and pending work, then write the targets back."""
        if self._stopping:
            return
        self._epoch += 1
        await super().async_stop()
        await self._async_restore()
        await self._records.async_save()
        async_clear_unit_issue(self._hass, ISSUE_REMOTE_TEMP_LOST, self._serial)

    async def async_set_targets(
        self,
        heat: float | None = None,
        cool: float | None = None,
        *,
        command: Command | None = None,
        mode: HvacMode | None = None,
    ) -> None:
        """New virtual targets for mode (default the unit's); command goes first in one batch."""
        caps = self._coordinator.capabilities
        record = self._record
        if heat is not None:
            record.targets[HEAT] = caps.heat_range().clamp(round_half(heat))
        if cool is not None:
            record.targets[COOL] = caps.cool_range().clamp(round_half(cool))
        await self._records.async_save()
        self._epoch += 1
        self._force = False
        sent: dict[str, float | None] = {}

        previous = dict(self._record.written)

        def build(current: DeviceState) -> Command:
            setpoints = self._setpoints(current, mode or current.mode, False, sent)
            self._mark_written(sent)
            return setpoints if command is None else Batch((command, setpoints))

        with self._hold():
            try:
                await self._coordinator.async_execute(
                    build, coalesce="set_temperature" if command is None else None
                )
            except HomeAssistantError:
                self._record.written.update(previous)
                self._force = True
                raise
        await self._async_wrote(sent)
        self._coordinator.async_update_listeners()

    def diagnostics(self) -> dict[str, Any]:
        """Steering state for diagnostics."""
        now = self._clock.now()
        record = self._record
        return {
            "side": self._side(self._coordinator.data),
            "targets": dict(record.targets),
            "written": dict(record.written),
            "bias": dict(record.bias),
            "trim": dict(record.trim),
            "n": dict(record.n),
            "saturated": self._saturated,
            "freeze_reason": self._freeze,
            "lost": self._lost,
            "last_write_age": None if self._written_at is None else now - self._written_at,
            "external_changes": len(self._external),
            "paused_until": self._paused_until if self._paused_until > now else None,
        }

    def _spawn(self, coro: Coroutine[Any, Any, None], what: str) -> None:
        """Every task holds off new work until it is done."""

        async def held() -> None:
            with self._hold():
                await coro

        super()._spawn(held(), what)

    @callback
    def _on_tick(self, _now: datetime) -> None:
        self._evaluate()

    @callback
    def _on_sensor(self, _event: Event[EventStateChangedData]) -> None:
        self._evaluate()

    @callback
    def _on_derive(self, _now: datetime) -> None:
        self._spawn(self._async_derive_stale_after(), "derive")

    async def _async_derive_stale_after(self) -> None:
        gap = await async_longest_report_gap(self._hass, self.entity_id)
        self._stale_after = auto_stale_after(gap)

    def _side(self, state: DeviceState) -> str | None:
        return self._side_for(state.mode)

    def _side_for(self, mode: HvacMode | None) -> str | None:
        if mode is HvacMode.HEAT:
            return HEAT
        if mode is HvacMode.COOL:
            return COOL
        if mode is HvacMode.AUTO:
            return self._record.auto_side
        return None

    def _raw_shift(self, side: str | None) -> float:
        if side is None:
            return 0.0
        trim = self._record.trim[side] if self.options.trim else 0.0
        return (self._record.bias[side] or 0.0) + trim

    def _shift(self, mode: HvacMode | None) -> tuple[float, float, float]:
        """Clamped shift, its range and the unclamped shift for mode."""
        raw = self._raw_shift(self._side_for(mode))
        heat, cool = self.targets
        low, high = shift_bounds(mode, heat, cool, self._coordinator.capabilities)
        return clamp(raw, low, high), low, high

    def _setpoints(
        self,
        state: DeviceState,
        mode: HvacMode | None,
        limited: bool,
        sent: dict[str, float | None],
    ) -> SetSetpoints:
        """Shifted setpoints for mode, or the targets when mode is not steered."""
        caps = self._coordinator.capabilities
        values: dict[str, float] = {}
        sides = steered_sides(mode)
        if sides and not self._lost:
            shift, _low, _high = self._shift(mode)
            for side in sides:
                target = self._record.targets[side]
                if target is None:
                    continue
                rng = caps.heat_range(mode) if side == HEAT else caps.cool_range(mode)
                value = rng.clamp(round_half(target + shift))
                current = side_value(state, side)
                if limited and current is not None:
                    value = current + clamp(value - current, -MAX_STEP_C, MAX_STEP_C)
                values[side] = value
                sent[side] = value
        if not values:
            targets = {s: t for s in SIDES if (t := self._record.targets[s]) is not None}
            changed = {
                side: target
                for side, target in targets.items()
                if self._record.written[side] is not None
                or (reported := side_value(state, side)) is None
                or abs(reported - target) >= MATCH_C
            }
            values = changed or targets
            sent.update(dict.fromkeys(values))
        return SetSetpoints(heat=values.get(HEAT), cool=values.get(COOL))

    def _mark_written(self, sent: dict[str, float | None]) -> None:
        """Record values as ours before delivery; a shielded send outlives a cancelled caller."""
        now = self._clock.now()
        for side, value in sent.items():
            self._record.written[side] = value
            self._candidates.pop(side, None)
            if value is None:
                self._history[side].clear()
            elif not self._history[side] or self._history[side][-1][0] != value:
                self._history[side].append((value, now))
        self._written_at = now
        self._sample_at = None

    async def _async_wrote(self, sent: dict[str, float | None]) -> None:
        self._mark_written(sent)
        await self._records.async_save()

    @callback
    def _evaluate(self) -> None:
        if self._stopping:
            return
        coordinator = self._coordinator
        state = coordinator.data
        now = self._clock.now()
        self._track(state, now)
        if (
            self._busy
            or not coordinator.last_update_success
            or not coordinator.device_available
            or (state.sp_heat is None and state.sp_cool is None)
        ):
            return
        self._resolve(state, now)
        if self._waiting_for_target(state, now):
            self._freeze = "starting"
            return
        remote = self.remote_temp
        if self._check_lost(remote, now):
            if self._record.pending and now >= self._retry_at:
                self._spawn(self._async_restore(), "restore")
            return
        self._check_external(state, now)
        mode = state.mode
        if not state.power or mode is None:
            self._freeze = "off"
            return
        if mode not in STEER_MODES:
            self._freeze = "mode"
            if self._record.pending and now >= self._retry_at:
                self._spawn(self._async_restore(), "restore")
            return
        if remote is None:
            return
        self._learn(state, remote, now)
        self._decide(state, now)

    def _track(self, state: DeviceState, now: float) -> None:
        if state.power is not None:
            if state.power and not self._power:
                self._restart(now)
            self._power = state.power
        if state.mode is not None:
            if state.mode is not self._mode and self._mode is not None:
                self._restart(now)
            self._mode = state.mode
        if state.mode is HvacMode.AUTO and state.auto_active in (HvacMode.HEAT, HvacMode.COOL):
            side = HEAT if state.auto_active is HvacMode.HEAT else COOL
            if self._record.auto_side != side:
                self._record.auto_side = side
                self._records.delay_save()
                self._restart(now)
        for side in SIDES:
            if self._lost or not state.power or side not in steered_sides(state.mode):
                self._follow(state, side)

    def _restart(self, now: float) -> None:
        """Power-on or mode change: re-shift with the stored bias and restart warm-up."""
        self._active_since = now
        self._sample_at = None
        self._force = True

    def _follow(self, state: DeviceState, side: str) -> None:
        """An unshifted side that is not steered tracks the unit's value."""
        if self._busy or self._record.written[side] is not None:
            return
        if (reported := side_value(state, side)) is not None:
            self._record.targets[side] = reported

    def _resolve(self, state: DeviceState, now: float) -> None:
        """Seed missing targets; a stored write the unit no longer holds is adopted as target."""
        record = self._record
        changed = False
        for side in SIDES:
            reported = side_value(state, side)
            if reported is None:
                continue
            if side in self._unchecked:
                self._unchecked.discard(side)
                written = record.written[side]
                if written is not None and abs(reported - written) >= MATCH_C:
                    record.targets[side] = reported
                    record.written[side] = None
                    changed = True
            if record.targets[side] is None and now - self._started_at >= SEED_DELAY_S:
                record.targets[side] = reported
                changed = True
        if changed:
            self._records.delay_save()

    def _waiting_for_target(self, state: DeviceState, now: float) -> bool:
        """Just started without a stored target, and the unit's setpoint may be out of date."""
        return (
            bool(state.power)
            and now - self._started_at < SEED_DELAY_S
            and any(self._record.targets[side] is None for side in steered_sides(state.mode))
        )

    def _check_lost(self, remote: float | None, now: float) -> bool:
        if remote is not None:
            self._missing_since = None
            if self._lost:
                self._lost = False
                self._force = True
                async_clear_unit_issue(self._hass, ISSUE_REMOTE_TEMP_LOST, self._serial)
            return False
        if self._missing_since is None:
            self._missing_since = now
        self._freeze = "stale_sensor"
        if not self._lost and now - self._missing_since >= self._lost_after:
            self._lost = True
            self._freeze = "lost"
            _LOGGER.warning(
                "Remote temperature sensor for %s unavailable for %d s",
                short_serial(self._serial),
                self._lost_after,
            )
            async_raise_unit_issue(self._hass, ISSUE_REMOTE_TEMP_LOST, self._coordinator)
        return self._lost

    def _check_external(self, state: DeviceState, now: float) -> None:
        record = self._record
        steered = steered_sides(state.mode) if state.power else ()
        for side in SIDES:
            written = record.written[side]
            expected = (
                written if written is not None or side not in steered else record.targets[side]
            )
            reported = side_value(state, side)
            if expected is None or reported is None:
                continue
            if is_ours(reported, expected, list(self._history[side]), now):
                self._candidates.pop(side, None)
                continue
            candidate = self._candidates.get(side)
            if candidate is None or abs(candidate[0] - reported) >= MATCH_C:
                self._candidates[side] = (reported, now)
                continue
            if now - candidate[1] < CONFIRM_S or (
                self._written_at is not None and now - self._written_at < ECHO_S
            ):
                continue
            del self._candidates[side]
            record.targets[side] = reported
            record.written[side] = None if written is None else reported
            self._history[side].clear()
            self._force = True
            self._note_external(now)
            self._records.delay_save()
            _LOGGER.debug(
                "External %s setpoint %s on %s", side, reported, short_serial(self._serial)
            )

    def _note_external(self, now: float) -> None:
        self._external.append(now)
        while self._external and now - self._external[0] > EXTERNAL_WINDOW_S:
            self._external.popleft()
        if len(self._external) > EXTERNAL_LIMIT and now >= self._paused_until:
            self._paused_until = now + PAUSE_S
            _LOGGER.warning(
                "Setpoint of %s changed outside Home Assistant %d times in %d min; "
                "steering paused for %d min",
                short_serial(self._serial),
                len(self._external),
                EXTERNAL_WINDOW_S // 60,
                PAUSE_S // 60,
            )

    def _learn(self, state: DeviceState, remote: float | None, now: float) -> None:
        action = unit_action(state, fresh_telemetry(self._coordinator))
        reason = freeze_reason(
            state,
            action,
            remote,
            now,
            active_since=self._active_since,
            written_at=self._written_at,
            warmup=self.options.warmup,
        )
        side = self._side(state)
        if reason is None and side is None:
            reason = "auto_side"
        self._freeze = reason
        if reason is not None:
            self._sample_at = None
            return
        assert remote is not None
        assert state.room_temp is not None
        assert side is not None
        if self._sample_at is None:
            self._sample_at = now
            return
        dt = min(now - self._sample_at, MAX_DT_S)
        self._sample_at = now
        target = self._record.targets[side]
        if dt <= 0 or target is None:
            return
        record, options = self._record, self.options
        error = target - remote
        weight = dt if abs(error) <= options.steady_band else dt / SLOW_FACTOR
        sample = clamp(state.room_temp - remote, -BIAS_LIMIT_C, BIAS_LIMIT_C)
        bias, record.n[side] = ema(
            record.bias[side], record.n[side], sample, weight, options.bias_tau
        )
        record.bias[side] = clamp(bias, -BIAS_LIMIT_C, BIAS_LIMIT_C)
        if options.trim and abs(error) > TRIM_DEADBAND_C:
            raw = self._raw_shift(side)
            _shift, low, high = self._shift(state.mode)
            if not (error > 0 and raw >= high) and not (error < 0 and raw <= low):
                record.trim[side] = clamp(
                    record.trim[side] + error * dt / options.trim_time,
                    -options.max_trim,
                    options.max_trim,
                )
        self._records.delay_save()

    def _decide(self, state: DeviceState, now: float) -> None:
        mode = state.mode
        shift, low, high = self._shift(mode)
        raw = self._raw_shift(self._side(state))
        self._saturated = not low <= raw <= high
        if now < self._paused_until or now < self._retry_at or self._candidates:
            return
        forced = self._force
        if not forced and (
            self._written_at is not None and now - self._written_at < self.options.min_write
        ):
            return
        needed = any(
            quantize(target + shift, side_value(state, side)) is not None
            for side in steered_sides(mode)
            if (target := self._record.targets[side]) is not None
        )
        self._force = False
        if needed:
            self._spawn(self._async_write(not forced), "write")

    async def _async_write(self, limited: bool) -> None:
        epoch = self._epoch
        sent: dict[str, float | None] = {}
        previous = dict(self._record.written)

        def build(state: DeviceState) -> Command:
            setpoints = self._setpoints(state, state.mode, limited, sent)
            self._mark_written(sent)
            return setpoints

        try:
            await self._coordinator.async_execute(build, coalesce="set_temperature")
        except HomeAssistantError as err:
            self._record.written.update(previous)
            if epoch == self._epoch:
                self._retry_at = self._clock.now() + RETRY_S
                self._force = self._force or not limited
            _LOGGER.debug("Setpoint of %s not steered: %s", short_serial(self._serial), err)
            return
        await self._async_wrote(sent)

    async def _async_restore(self) -> None:
        """Write the targets back to every side that holds our shifted value."""
        history = {side: list(self._history[side]) for side in SIDES}
        values = _restore_values(self._record, self._coordinator.data, history, self._clock.now())
        if values:
            try:
                await self._coordinator.async_execute(
                    SetSetpoints(heat=values.get(HEAT), cool=values.get(COOL)),
                    coalesce="set_temperature",
                )
            except ServiceValidationError as err:
                _LOGGER.warning(
                    "Could not restore the setpoint of %s: %s", short_serial(self._serial), err
                )
            except HomeAssistantError as err:
                _LOGGER.warning(
                    "Could not restore the setpoint of %s: %s", short_serial(self._serial), err
                )
                self._retry_at = self._clock.now() + RESTORE_RETRY_S
                return
        await self._async_wrote(dict.fromkeys(SIDES))
