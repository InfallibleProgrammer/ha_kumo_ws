"""Steering state per unit, kept across restarts: targets, written setpoints and learned terms."""

import math
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .steer_model import SIDES

STORAGE_VERSION = 1


def empty_sides() -> dict[str, float | None]:
    return dict.fromkeys(SIDES)


def _zeros() -> dict[str, float]:
    return dict.fromkeys(SIDES, 0.0)


@dataclass(slots=True)
class SteerRecord:
    """Persisted steering state of one unit."""

    targets: dict[str, float | None] = field(default_factory=empty_sides)
    written: dict[str, float | None] = field(default_factory=empty_sides)
    bias: dict[str, float | None] = field(default_factory=empty_sides)
    trim: dict[str, float] = field(default_factory=_zeros)
    n: dict[str, float] = field(default_factory=_zeros)
    auto_side: str | None = None

    @property
    def pending(self) -> bool:
        """The unit holds a shifted setpoint that is owed a restore."""
        return any(value is not None for value in self.written.values())


def _number(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(raw):
        return None
    return float(raw)


def _per_side(raw: Any) -> dict[str, float | None]:
    raw = raw if isinstance(raw, dict) else {}
    return {side: _number(raw.get(side)) for side in SIDES}


def _record(raw: dict[str, Any]) -> SteerRecord:
    side = raw.get("auto_side")
    return SteerRecord(
        targets=_per_side(raw.get("targets")),
        written=_per_side(raw.get("written")),
        bias=_per_side(raw.get("bias")),
        trim={k: v or 0.0 for k, v in _per_side(raw.get("trim")).items()},
        n={k: v or 0.0 for k, v in _per_side(raw.get("n")).items()},
        auto_side=side if side in SIDES else None,
    )


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.steer", private=True)


class SteerRecords:
    """Virtual targets, written setpoints and learned terms by serial."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _store(hass, entry_id)
        self._data: dict[str, SteerRecord] = {}

    async def async_load(self) -> None:
        raw = await self._store.async_load() or {}
        self._data = {
            serial: _record(record) for serial, record in raw.items() if isinstance(record, dict)
        }

    def _raw(self) -> dict[str, Any]:
        return {
            serial: {
                "targets": record.targets,
                "written": record.written,
                "bias": record.bias,
                "trim": record.trim,
                "n": record.n,
                "auto_side": record.auto_side,
            }
            for serial, record in sorted(self._data.items())
        }

    def get(self, serial: str) -> SteerRecord | None:
        return self._data.get(serial)

    def record(self, serial: str) -> SteerRecord:
        """The record of serial, created empty when missing."""
        return self._data.setdefault(serial, SteerRecord())

    def pending(self, serial: str) -> bool:
        record = self._data.get(serial)
        return record is not None and record.pending

    def serials(self) -> set[str]:
        return set(self._data)

    async def async_save(self) -> None:
        await self._store.async_save(self._raw())

    def delay_save(self) -> None:
        self._store.async_delay_save(self._raw, 60)

    async def async_forget_targets(self, serial: str) -> None:
        """Steering is off: next time, start from the target the unit has by then."""
        record = self._data.get(serial)
        if record is not None and record.targets != empty_sides():
            record.targets = empty_sides()
            await self.async_save()

    async def async_clear_written(self, serial: str) -> None:
        if (record := self._data.get(serial)) is not None and record.pending:
            record.written = empty_sides()
            await self.async_save()

    async def async_pop(self, serial: str) -> None:
        if self._data.pop(serial, None) is not None:
            await self.async_save()


async def async_remove_records(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the steering Store for entry_id."""
    await _store(hass, entry_id).async_remove()
