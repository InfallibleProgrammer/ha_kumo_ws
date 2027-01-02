"""The simulated unit against the recordings, and the integration against both."""

import json
from pathlib import Path
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant

from custom_components.kumo_comfort.pykumo2.cloud.socket import CloudSocketSession
from custom_components.kumo_comfort.pykumo2.transport import LeaseReason
from scripts.log_to_recording import KEEP, main

from .conftest import LoadEntry, pass_time
from .kumo import OFFICE, FakeKumo
from .simulator import MODELS, PMFY_P06NBMU_ER5, RECORDINGS, SimulatedUnit, recording

RECORDED = sorted((path.parent.name, path.stem) for path in RECORDINGS.glob("*/*.jsonl"))
CLIMATE = "climate.office"


def _preheating(messages: list[dict[str, Any]]) -> list[tuple[float, bool]]:
    """When preheating started and ended."""
    changes = []
    last = False
    for message in messages:
        display = message.get("displayConfig") or message["displayConfigFast"]
        if display["hotAdjust"] is not last:
            last = display["hotAdjust"]
            changes.append((message["t"], last))
    return changes


def _action(hass: HomeAssistant) -> Any:
    state = hass.states.get(CLIMATE)
    assert state is not None
    return state.attributes["hvac_action"]


# --- the model matches the recordings ----------------------------------------------------


@pytest.mark.parametrize(("number", "name"), RECORDED)
def test_messages_have_the_recorded_fields(number: str, name: str) -> None:
    unit = SimulatedUnit(MODELS[number])
    for message in recording(MODELS[number], name):
        assert set(message) <= {"t", *KEEP}
        simulated = unit.message(message["payloadType"])
        assert set(simulated) == set(message) - {"t"}
        for display in ("displayConfig", "displayConfigFast"):
            assert set(simulated.get(display, ())) == set(message.get(display, ()))


def test_heat_start_follows_the_recording() -> None:
    recorded = recording(PMFY_P06NBMU_ER5, "heat_start")
    unit = SimulatedUnit(
        PMFY_P06NBMU_ER5, app_open=True, power=1, operationMode="heat", spHeat=18, roomTemp=20
    )
    unit.advance(72)
    unit.command({"spHeat": 21})
    simulated = unit.advance(600)
    # The setpoint shows at once, with the old one in realValues until the unit has it.
    assert simulated[0]["payloadType"] == "fast"
    assert (simulated[0]["spHeat"], simulated[0]["realValues"]) == (21, {"spHeat": 18})
    pairs = list(zip(_preheating(simulated), _preheating(recorded), strict=True))
    assert [ours[1] for ours, _ in pairs] == [True, False]
    for (ours, _), (theirs, _) in pairs:
        assert ours == pytest.approx(theirs, abs=15)


def test_preheating_outlasts_a_lower_setpoint_but_not_turning_off() -> None:
    assert [on for _, on in _preheating(recording(PMFY_P06NBMU_ER5, "setpoint_changes"))] == [
        True,
        False,
    ]
    unit = SimulatedUnit(PMFY_P06NBMU_ER5, power=1, operationMode="heat", spHeat=21.5, roomTemp=21)
    unit.advance(60)
    unit.command({"spHeat": 18.5})
    unit.advance(60)
    assert unit.preheating
    unit.command({"power": 0, "operationMode": "off"})
    unit.advance(60)
    assert not unit.preheating


def test_fast_messages_need_the_app() -> None:
    assert {message["payloadType"] for message in recording(PMFY_P06NBMU_ER5, "idle")} == {"full"}
    unit = SimulatedUnit(PMFY_P06NBMU_ER5)
    unit.command({"fanSpeed": "low"})
    assert {message["payloadType"] for message in unit.advance(600)} == {"full"}


def test_a_lost_sensor_sends_what_was_recorded() -> None:
    (recorded,) = recording(PMFY_P06NBMU_ER5, "no_humidity")
    unit = SimulatedUnit(PMFY_P06NBMU_ER5, spHeat=21, roomTemp=19.5)
    unit.lose_sensor()
    assert unit.message() == {key: value for key, value in recorded.items() if key != "t"}


def test_cooling_lowers_the_room_temperature() -> None:
    unit = SimulatedUnit(PMFY_P06NBMU_ER5, power=1, operationMode="cool", spCool=22, roomTemp=23)
    unit.advance(1000)
    assert unit.room["roomTemp"] == 22


# --- the integration --------------------------------------------------------------------


@pytest.mark.parametrize(("number", "name"), RECORDED)
async def test_replaying_a_recording(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, number: str, name: str
) -> None:
    await load_entry()
    for message in recording(MODELS[number], name):
        kumo.push(OFFICE, **message)
        await hass.async_block_till_done()
        state = hass.states.get(CLIMATE)
        assert state is not None
        assert state.state == {"vent": "fan_only"}.get(
            message["operationMode"], message["operationMode"]
        )
        if message["payloadType"] == "full":
            preheating = message["displayConfig"]["hotAdjust"]
            assert (_action(hass) == "preheating") is preheating


async def test_heating_a_room_from_home_assistant(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, freezer: FrozenDateTimeFactory
) -> None:
    unit = kumo.simulated[OFFICE] = SimulatedUnit(PMFY_P06NBMU_ER5, roomTemp=20, spHeat=21)

    async def run(seconds: int) -> None:
        for _ in range(seconds // 10):
            for message in unit.advance(10):
                kumo.push(OFFICE, **message)
            await pass_time(hass, freezer, 10)

    await load_entry()
    assert _action(hass) == "off"
    await hass.services.async_call(
        "climate", "set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "heat"}, blocking=True
    )
    await run(60)
    assert unit.actual["operationMode"] == "heat"
    assert _action(hass) == "preheating"
    await run(unit.model.preheat_s)
    assert _action(hass) == "heating"
    await run(600)
    state = hass.states.get(CLIMATE)
    assert state is not None
    assert (state.state, state.attributes["current_temperature"]) == ("heat", 21)


async def test_automatic_off_survives_a_wrong_on_report(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, freezer: FrozenDateTimeFactory
) -> None:
    unit = kumo.simulated[OFFICE] = SimulatedUnit(
        PMFY_P06NBMU_ER5, power=1, operationMode="heat", spHeat=20, roomTemp=22
    )

    async def run(minutes: int) -> None:
        for _ in range(minutes * 6):
            for message in unit.advance(10):
                kumo.push(OFFICE, **message)
            await pass_time(hass, freezer, 10)

    await load_entry(fan_park_defaults={"enabled": True})
    await run(20)
    assert unit.actual["power"] == 0
    assert _action(hass) == "idle"

    kumo.push(OFFICE, **{**unit.message(), "power": 1, "operationMode": "heat"})
    await run(5)  # its next regular messages say off
    assert _action(hass) == "idle"
    assert unit.actual["power"] == 0
    acquire: Any = CloudSocketSession.acquire
    assert (OFFICE, LeaseReason.STATUS_CHECK) in [call.args for call in acquire.await_args_list]

    unit.room["roomTemp"] = 18
    await run(5)
    assert unit.actual["power"] == 1
    assert _action(hass) in ("preheating", "heating")


async def test_automatic_off_survives_wrong_reports_without_live_updates(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, freezer: FrozenDateTimeFactory
) -> None:
    unit = kumo.simulated[OFFICE] = SimulatedUnit(
        PMFY_P06NBMU_ER5, power=1, operationMode="heat", spHeat=20, roomTemp=22
    )

    async def run(minutes: int, *, pushes: bool = True) -> None:
        for _ in range(minutes):
            for message in unit.advance(60):
                if pushes:
                    kumo.push(OFFICE, **message)
            await pass_time(hass, freezer, 60)

    await load_entry(fan_park_defaults={"enabled": True})
    await run(20)
    assert unit.actual["power"] == 0

    del kumo.simulated[OFFICE]
    kumo.adapter |= {"power": 1, "operationMode": "heat", "roomTemp": 22, "spHeat": 20}
    sent = [command["deviceSerial"] for command in kumo.commands].count(OFFICE)
    for _ in range(45):  # several status checks in a row say on
        await run(1, pushes=False)
        assert _action(hass) == "idle"
    assert [command["deviceSerial"] for command in kumo.commands].count(OFFICE) == sent

    kumo.simulated[OFFICE] = unit
    unit.room["roomTemp"] = 18
    await run(5)
    assert unit.actual["power"] == 1


async def test_humidity_is_unknown_while_the_unit_has_no_sensor(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, freezer: FrozenDateTimeFactory
) -> None:
    unit = kumo.simulated[OFFICE] = SimulatedUnit(PMFY_P06NBMU_ER5, app_open=True, humidity=52)

    async def readings(seconds: int) -> tuple[str, Any, Any]:
        for message in unit.advance(seconds):
            kumo.push(OFFICE, **message)
        await pass_time(hass, freezer, seconds)
        humidity, climate = hass.states.get("sensor.office_humidity"), hass.states.get(CLIMATE)
        assert humidity is not None
        assert climate is not None
        attributes = climate.attributes
        return humidity.state, attributes.get("current_humidity"), attributes["current_temperature"]

    await load_entry()
    assert await readings(200) == ("52.0", 52, 20)
    unit.command({"fanSpeed": "low"})
    assert [message["payloadType"] for message in unit.advance(5)] == ["fast"]
    kumo.push(OFFICE, **unit.message("fast"))  # leaves humidity out, which does not clear it
    assert await readings(1) == ("52.0", 52, 20)
    unit.lose_sensor()
    assert await readings(200) == ("unknown", None, 20)
    unit.restore_sensor()
    assert await readings(200) == ("52.0", 52, 20)


async def test_empty_room_temperature_leaves_the_unit_usable(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry
) -> None:
    """Not seen from a real unit, so not part of the simulated one."""
    await load_entry()
    message = SimulatedUnit(PMFY_P06NBMU_ER5, power=1, operationMode="heat", spHeat=21).message()
    kumo.push(OFFICE, **message)
    kumo.push(OFFICE, **{**message, "roomTemp": None})
    await hass.async_block_till_done()
    state = hass.states.get(CLIMATE)
    assert state is not None
    assert state.attributes["current_temperature"] is None
    assert (state.state, state.attributes["temperature"]) == ("heat", 21)
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 22}, blocking=True
    )
    assert kumo.commands[-1]["commands"]["spHeat"] == 22


# --- making a recording -------------------------------------------------------------------


def test_recordings_from_a_log_hold_nothing_private(tmp_path: Path) -> None:
    def line(time: str, **extra: Any) -> str:
        payload = {"deviceSerial": "SECRET1", "id": "SECRET2", "date": "SECRET3", **extra}
        return f"2026-01-02 {time} DEBUG (MainThread) [x] Socket device_update: {payload}\n"

    log = tmp_path / "home-assistant.log"
    log.write_text(
        line("10:00:00.000", power=1, timeZone="SECRET4", modelNumber="AB-12/C")
        + "2026-01-02 10:00:01.000 INFO something else SECRET5\n"
        + line("10:00:12.340", power=0)
        + line("10:30:00.000", power=1)
    )
    main(str(log), str(tmp_path / "out"))
    assert [folder.name for folder in (tmp_path / "out").iterdir()] == ["AB-12_C"]
    files = sorted((tmp_path / "out" / "AB-12_C").iterdir())
    read = [[json.loads(row) for row in file.read_text().splitlines()] for file in files]
    assert read == [[{"t": 0, "power": 1}, {"t": 12.3, "power": 0}], [{"t": 0, "power": 1}]]
