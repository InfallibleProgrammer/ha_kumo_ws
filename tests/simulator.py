"""A simulated indoor unit that sends the same status messages as Kumo Cloud.

    unit = SimulatedUnit(PMFY_P06NBMU_ER5, app_open=True, roomTemp=20)
    unit.command({"power": 1, "operationMode": "heat", "spHeat": 21})
    for message in unit.advance(600):
        ...

Each `UnitModel` is a real indoor unit, named after its model number, with timings from the
messages in `recordings/<model number>/`. So far units were only recorded in heat, fan and off.
What was not seen there is not simulated: defrost and standby stay off, and how a unit cools is
a guess that mirrors heating.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RECORDINGS = Path(__file__).parent / "recordings"

# Kumo Cloud's own timing.
FAST_DELAY_S = 1  # guess: the recordings do not hold the commands
FULL_DELAY_S = 12  # a full message follows a fast one by 2 to 20 s
IDLE_FULL_S = 180  # full messages when nothing changes


@dataclass(frozen=True, slots=True)
class UnitModel:
    """How one real indoor unit behaves."""

    number: str  # model number, also the name of its folder in `recordings/`
    apply_s: int  # until it has taken over a change and `realValues` is empty again
    preheat_s: int
    half_degree_s: int  # how long it takes to warm the room by 0.5 °C; depends on the room


# One-way ceiling cassette, cloud only. It preheated for 463 s in heat_start.
PMFY_P06NBMU_ER5 = UnitModel("PMFY-P06NBMU-ER5", apply_s=20, preheat_s=460, half_degree_s=190)

MODELS = {model.number: model for model in (PMFY_P06NBMU_ER5,)}


def recording(model: UnitModel, name: str) -> list[dict[str, Any]]:
    """The messages of one recording; `t` is seconds since the first."""
    lines = (RECORDINGS / model.number / f"{name}.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


class SimulatedUnit:
    """One unit behind Kumo Cloud. Time only passes in `advance`."""

    def __init__(self, model: UnitModel, *, app_open: bool = False, **values: Any) -> None:
        self.model = model
        self.app_open = app_open  # fast messages are only sent while the Comfort app is open
        self.now = 0
        self.preheating = False
        self.filter_reminder = False
        self.wanted: dict[str, Any] = {
            "power": 0,
            "operationMode": "off",
            "spCool": 24,
            "spHeat": 20,
            "fanSpeed": "auto",
            "airDirection": "auto",
        }
        self.sensor_lost = False
        self.room = {"roomTemp": 20, "humidity": 50}
        for key, value in values.items():
            (self.room if key in self.room else self.wanted)[key] = value
        self.actual = dict(self.wanted)  # what the unit is doing; lags behind `wanted`
        self._warm = False  # the coil has been heated since the unit was turned on
        self._apply_at: int | None = None
        self._preheated_at = 0
        self._fast_at: int | None = None
        self._full_at = IDLE_FULL_S
        self._room_s = 0

    def command(self, changes: Mapping[str, Any]) -> None:
        """Take the `commands` of a send-command request."""
        self.wanted.update(changes)
        self._apply_at = self.now + self.model.apply_s
        self._announce()

    def lose_sensor(self) -> None:
        """Stop getting room readings, as in no_humidity: no humidity, and the last temperature."""
        self.sensor_lost = True

    def restore_sensor(self) -> None:
        self.sensor_lost = False

    def advance(self, seconds: int) -> list[dict[str, Any]]:
        """Let time pass; the messages sent meanwhile, with `t` in seconds."""
        messages = []
        for _ in range(seconds):
            self.now += 1
            self._step()
            if self.app_open and self._fast_at is not None and self.now >= self._fast_at:
                messages.append({"t": self.now, **self.message("fast")})
                self._fast_at = None
            if self.now >= self._full_at:
                messages.append({"t": self.now, **self.message("full")})
                self._full_at = self.now + IDLE_FULL_S
        return messages

    def message(self, kind: str = "full") -> dict[str, Any]:
        """The unit's status as a full or fast message."""
        display = {
            # Fast messages always said True, full ones False, whatever the real reminder was.
            "filter": True if kind == "fast" else self.filter_reminder,
            "defrost": False,
            "hotAdjust": self.preheating,
            "standby": False,
        }
        room: dict[str, Any] = dict(self.room)
        if self.sensor_lost:
            room["humidity"] = None
        if kind == "fast":
            del room["humidity"]
        return {
            "payloadType": kind,
            "connected": True,
            **self.wanted,
            **room,
            "twoFiguresCode": "A0",
            "unusualFigures": 32768,
            "statusDisplay": 5 if self.preheating else 1,
            "displayConfigFast" if kind == "fast" else "displayConfig": display,
            # The old values of settings the unit has not taken over yet.
            "realValues": {k: v for k, v in self.actual.items() if v != self.wanted[k]},
        }

    def _announce(self) -> None:
        self._fast_at = self.now + FAST_DELAY_S
        self._full_at = min(self._full_at, self.now + FULL_DELAY_S)

    def _step(self) -> None:
        if self._apply_at is not None and self.now >= self._apply_at:
            self._apply_at = None
            self.actual = dict(self.wanted)
            self._announce()
        mode = self.actual["operationMode"] if self.actual["power"] else "off"
        if mode != "heat":
            self._warm = False
            self._set_preheating(False)
        elif not self._warm and self.room["roomTemp"] < self.actual["spHeat"]:
            # Once started, preheating goes on even if the setpoint is lowered.
            self._warm = True
            self._preheated_at = self.now + self.model.preheat_s
            self._set_preheating(True)
        elif self.now >= self._preheated_at:
            self._set_preheating(False)
        self._change_room(mode)

    def _set_preheating(self, on: bool) -> None:
        if on != self.preheating:
            self.preheating = on
            self._announce()

    def _change_room(self, mode: str) -> None:
        if self.sensor_lost:
            return
        room = self.room["roomTemp"]
        heats = mode == "heat" and not self.preheating and room < self.actual["spHeat"]
        cools = mode == "cool" and room > self.actual["spCool"]
        self._room_s = self._room_s + 1 if heats or cools else 0
        if self._room_s == self.model.half_degree_s:
            self._room_s = 0
            self.room["roomTemp"] = room + (0.5 if heats else -0.5)
            self._announce()
