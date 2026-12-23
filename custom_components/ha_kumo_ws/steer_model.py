"""Steering decisions from a unit's state: when to learn, how far to shift, whose value it is."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Self

from homeassistant.components.climate.const import HVACAction

from .const import (
    CONF_RS_BIAS_TAU,
    CONF_RS_MAX_TRIM,
    CONF_RS_MIN_WRITE,
    CONF_RS_STEADY_BAND,
    CONF_RS_TRIM,
    CONF_RS_TRIM_TIME,
    CONF_RS_WARMUP,
    RS_LIMITS,
)
from .pykumo2.domain.capabilities import Capabilities
from .pykumo2.domain.commands import round_half
from .pykumo2.domain.enums import HvacMode
from .pykumo2.domain.state import DeviceState

HEAT = "heat"
COOL = "cool"
SIDES = (HEAT, COOL)
STEER_MODES = frozenset({HvacMode.HEAT, HvacMode.COOL, HvacMode.AUTO})
SAMPLE_AFTER_WRITE_S = 300.0
UNIT_STALE_S = 900.0
MAX_DELTA_C = 8.0
WRITE_THRESHOLD_C = 0.35
MATCH_C = 0.3
ECHO_S = 90.0
ECHO_DEPTH = 3
_UNIT_MANAGED = frozenset({HVACAction.DEFROSTING, HVACAction.PREHEATING})


def _default(key: str) -> float:
    return float(RS_LIMITS[key][0])


@dataclass(frozen=True, slots=True)
class SteerOptions:
    """Per-unit steering tunables; temperatures in C, durations in seconds."""

    trim: bool = True
    bias_tau: float = _default(CONF_RS_BIAS_TAU)
    trim_time: float = _default(CONF_RS_TRIM_TIME)
    max_trim: float = _default(CONF_RS_MAX_TRIM)
    min_write: float = _default(CONF_RS_MIN_WRITE)
    warmup: float = _default(CONF_RS_WARMUP)
    steady_band: float = _default(CONF_RS_STEADY_BAND)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> Self:
        """Stored unit options; missing keys use the defaults."""

        def value(key: str) -> float:
            return float(options.get(key, RS_LIMITS[key][0]))

        return cls(
            trim=bool(options.get(CONF_RS_TRIM, True)),
            bias_tau=value(CONF_RS_BIAS_TAU),
            trim_time=value(CONF_RS_TRIM_TIME),
            max_trim=value(CONF_RS_MAX_TRIM),
            min_write=value(CONF_RS_MIN_WRITE),
            warmup=value(CONF_RS_WARMUP),
            steady_band=value(CONF_RS_STEADY_BAND),
        )


def clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def steered_sides(mode: HvacMode | None) -> tuple[str, ...]:
    """Setpoint sides steered in mode."""
    if mode is HvacMode.HEAT:
        return (HEAT,)
    if mode is HvacMode.COOL:
        return (COOL,)
    if mode is HvacMode.AUTO:
        return SIDES
    return ()


def freeze_reason(
    state: DeviceState,
    action: HVACAction | None,
    remote: float | None,
    now: float,
    *,
    active_since: float,
    written_at: float | None,
    warmup: float,
) -> str | None:
    """None when the state may train the bias, else why it may not."""
    if not state.power:
        return "off"
    if state.mode not in STEER_MODES:
        return "mode"
    if action in _UNIT_MANAGED or state.hot_adjust:
        return "unit_managed"
    if state.standby:
        return "standby"
    if now - active_since < warmup:
        return "warmup"
    if written_at is not None and now - written_at < SAMPLE_AFTER_WRITE_S:
        return "write"
    if remote is None:
        return "stale_sensor"
    if state.updated_at is None or now - state.updated_at > UNIT_STALE_S:
        return "stale_unit"
    if state.room_temp is None or abs(state.room_temp - remote) > MAX_DELTA_C:
        return "delta"
    return None


def ema(
    value: float | None, seen: float, sample: float, dt: float, tau: float
) -> tuple[float, float]:
    """Plain average until tau seconds of samples are seen, then a time-weighted EMA."""
    if value is None or seen <= 0:
        return sample, dt
    seen += dt
    if seen <= tau:
        return value + (sample - value) * dt / seen, seen
    return value + (sample - value) * (1 - math.exp(-dt / tau)), seen


def shift_bounds(
    mode: HvacMode | None, heat: float | None, cool: float | None, caps: Capabilities
) -> tuple[float, float]:
    """Shift range that keeps every steered setpoint within the unit's range."""
    lows: list[float] = []
    highs: list[float] = []
    for side in steered_sides(mode):
        target = heat if side == HEAT else cool
        if target is None:
            continue
        rng = caps.heat_range(mode) if side == HEAT else caps.cool_range(mode)
        lows.append(rng.low - target)
        highs.append(rng.high - target)
    if not lows:
        return 0.0, 0.0
    low, high = max(lows), min(highs)
    return (low, high) if low <= high else (0.0, 0.0)


def quantize(value: float, current: float | None) -> float | None:
    """value rounded to 0.5 C when it is at least 0.35 C from current, else None."""
    if current is not None and abs(value - current) < WRITE_THRESHOLD_C:
        return None
    return round_half(value)


def is_ours(
    reported: float, written: float | None, history: list[tuple[float, float]], now: float
) -> bool:
    """reported is the last written value, or one of the recent ones within the echo window."""
    if written is not None and abs(reported - written) < MATCH_C:
        return True
    return any(
        abs(reported - value) < MATCH_C and now - at <= ECHO_S
        for value, at in history[-ECHO_DEPTH:]
    )


def side_value(state: DeviceState, side: str) -> float | None:
    return state.sp_heat if side == HEAT else state.sp_cool
