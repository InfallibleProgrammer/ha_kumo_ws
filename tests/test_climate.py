"""The climate entity: what it shows, and what each action sends to Kumo."""

import time
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.climate import DOMAIN as CLIMATE
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode
from custom_components.ha_kumo_ws.smart_control import ParkRecords

from .conftest import ENTRY_ID, LoadEntry, pass_time, reload
from .kumo import OFFICE, FakeKumo

ENTITY = "climate.office"
PROFILE = {
    "hasModeHeat": True,
    "hasModeDry": True,
    "hasModeVent": True,
    "hasFanSpeedAuto": True,
    "hasVaneDir": True,
    "hasVaneSwing": True,
    "numberOfFanSpeeds": 5,
    "usesSetPointInDryMode": True,
    "minimumSetPoints": {"heat": 10, "cool": 16, "auto": 16},
    "maximumSetPoints": {"heat": 28, "cool": 31, "auto": 31},
}


@pytest.fixture(autouse=True)
def _one_unit(kumo: FakeKumo) -> None:
    kumo.units = {OFFICE: "Office"}


def _state(hass: HomeAssistant) -> State:
    state = hass.states.get(ENTITY)
    assert state is not None
    return state


async def _call(hass: HomeAssistant, action: str, **data: Any) -> None:
    await hass.services.async_call(CLIMATE, action, {"entity_id": ENTITY, **data}, blocking=True)


def _sent(kumo: FakeKumo) -> dict[str, Any]:
    """The only command sent."""
    (command,) = kumo.commands
    assert command["deviceSerial"] == OFFICE
    return dict(command["commands"])


async def test_state_without_a_profile(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    await load_entry()
    state = _state(hass)
    assert state.state == "heat"
    assert state.attributes["current_temperature"] == 20
    assert state.attributes["temperature"] == 21
    assert state.attributes["hvac_action"] == "heating"
    assert set(state.attributes["hvac_modes"]) == {"off", "heat", "cool"}
    assert "swing_modes" not in state.attributes


async def test_profile_adds_modes_vanes_and_limits(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    await load_entry()
    kumo.push(OFFICE, "profile_update", **PROFILE)
    attributes = _state(hass).attributes
    assert set(attributes["hvac_modes"]) == {"off", "heat", "cool", "heat_cool", "dry", "fan_only"}
    assert "swing" in attributes["swing_modes"]
    assert (attributes["min_temp"], attributes["max_temp"]) == (10, 28)


@pytest.mark.parametrize(
    ("mode", "state", "target", "low", "high", "limits"),
    [
        ("cool", "cool", 25, None, None, (16, 31)),
        ("dry", "dry", 25, None, None, (16, 31)),
        ("auto", "heat_cool", None, 21, 25, (10, 31)),
        ("autoHeat", "heat_cool", None, 21, 25, (10, 31)),
        ("vent", "fan_only", None, None, None, (10, 31)),
        ("off", "off", 21, None, None, (10, 28)),
    ],
)
async def test_targets_follow_the_mode(
    hass: HomeAssistant,
    load_entry: LoadEntry,
    kumo: FakeKumo,
    mode: str,
    state: str,
    target: float | None,
    low: float | None,
    high: float | None,
    limits: tuple[float, float],
) -> None:
    await load_entry()
    kumo.push(OFFICE, "profile_update", **PROFILE)
    kumo.push(OFFICE, operationMode=mode, power=0 if mode == "off" else 1)
    shown = _state(hass)
    assert shown.state == state
    assert shown.attributes.get("temperature") == target
    assert shown.attributes.get("target_temp_low") == low
    assert shown.attributes.get("target_temp_high") == high
    assert (shown.attributes["min_temp"], shown.attributes["max_temp"]) == limits


@pytest.mark.parametrize(
    ("action", "data", "commands"),
    [
        ("turn_off", {}, {"power": 0, "operationMode": "off"}),
        ("turn_on", {}, {"power": 1, "operationMode": "heat"}),
        ("set_hvac_mode", {"hvac_mode": "off"}, {"power": 0, "operationMode": "off"}),
        ("set_hvac_mode", {"hvac_mode": "cool"}, {"power": 1, "operationMode": "cool"}),
        ("set_hvac_mode", {"hvac_mode": "heat_cool"}, {"power": 1, "operationMode": "auto"}),
        ("set_fan_mode", {"fan_mode": "quiet"}, {"fanSpeed": "quiet"}),
        ("set_swing_mode", {"swing_mode": "vertical"}, {"airDirection": "vertical"}),
        ("set_temperature", {"temperature": 22}, {"operationMode": "heat", "spHeat": 22}),
        (
            "set_temperature",
            {"temperature": 24, "hvac_mode": "cool"},
            {"power": 1, "operationMode": "cool", "spCool": 24},
        ),
        (
            "set_temperature",
            {"target_temp_low": 19, "target_temp_high": 26, "hvac_mode": "heat_cool"},
            {"power": 1, "operationMode": "auto", "spHeat": 19, "spCool": 26},
        ),
    ],
)
async def test_action_sends_one_command(
    hass: HomeAssistant,
    load_entry: LoadEntry,
    kumo: FakeKumo,
    action: str,
    data: dict[str, Any],
    commands: dict[str, Any],
) -> None:
    await load_entry()
    kumo.push(OFFICE, "profile_update", **PROFILE)
    await _call(hass, action, **data)
    assert _sent(kumo) == commands


async def test_new_target_shows_before_the_unit_confirms(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    await load_entry()
    await _call(hass, "set_temperature", temperature=23)
    assert _state(hass).attributes["temperature"] == 23
    kumo.push(OFFICE, spHeat=21)  # an older report, sent before the unit took the command
    assert _state(hass).attributes["temperature"] == 23


@pytest.mark.parametrize(
    ("push", "action", "data", "key"),
    [
        ({"operationMode": "auto"}, "set_temperature", {"temperature": 22}, "range_required"),
        ({"operationMode": "vent"}, "set_temperature", {"temperature": 22}, "no_setpoint_for_mode"),
    ],
)
async def test_target_that_does_not_fit_the_mode_is_refused(
    hass: HomeAssistant,
    load_entry: LoadEntry,
    kumo: FakeKumo,
    push: dict[str, Any],
    action: str,
    data: dict[str, Any],
    key: str,
) -> None:
    await load_entry()
    kumo.push(OFFICE, "profile_update", **PROFILE)
    kumo.push(OFFICE, power=1, **push)
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, action, **data)
    assert err.value.translation_key == key
    assert kumo.commands == []


@pytest.mark.parametrize(("status", "key"), [(500, "command_failed"), (429, "cloud_rate_limited")])
async def test_failed_command_is_reported_and_undone(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo, status: int, key: str
) -> None:
    await load_entry()
    kumo.command_status = status
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_temperature", temperature=25)
    assert err.value.translation_key == key
    assert _state(hass).attributes["temperature"] == 21


async def test_offline_unit_is_unavailable(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    await load_entry()
    kumo.push(OFFICE, "device_status_v2", status="disconnected")
    assert _state(hass).state == STATE_UNAVAILABLE
    kumo.push(OFFICE, "device_status_v2", status="connected")
    assert _state(hass).state == "heat"


# --- Fahrenheit ---------------------------------------------------------------------------


@pytest.fixture
def fahrenheit(hass: HomeAssistant) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM


async def test_fahrenheit_matches_the_comfort_app(
    hass: HomeAssistant, fahrenheit: None, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    """70 F is 21.5 C in Mitsubishi's table; plain arithmetic gives 21 C."""
    kumo.adapter["spHeat"] = 19.5
    await load_entry()
    attributes = _state(hass).attributes
    assert (attributes["temperature"], attributes["current_temperature"]) == (67, 68)
    assert attributes["target_temp_step"] == 1
    assert (attributes["min_temp"], attributes["max_temp"]) == (61, 88)
    await _call(hass, "set_temperature", temperature=70)
    assert _sent(kumo)["spHeat"] == 21.5
    assert _state(hass).attributes["temperature"] == 70


async def test_half_degree_option_skips_the_table(
    hass: HomeAssistant, fahrenheit: None, load_entry: LoadEntry
) -> None:
    await load_entry(target_temp_step="half")
    assert _state(hass).attributes["target_temp_step"] == 0.5


# --- smart control and room sensors -------------------------------------------------------


async def test_dynamic_fan_mode(hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo) -> None:
    await load_entry(fan_park_defaults={"smart_fan": True})
    assert "dynamic" in _state(hass).attributes["fan_modes"]
    await _call(hass, "set_fan_mode", fan_mode="dynamic")
    assert _state(hass).attributes["fan_mode"] == "dynamic"
    await hass.async_block_till_done(wait_background_tasks=True)
    kumo.commands.clear()  # the controller may have set a speed already

    await _call(hass, "set_fan_mode", fan_mode="low")  # any other speed hands control back
    assert _state(hass).attributes["fan_mode"] == "low"
    assert _sent(kumo) == {"fanSpeed": "low"}


@pytest.fixture
async def parked(hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo) -> MockConfigEntry:
    """Auto off turned the unit off past its target; Home Assistant still shows heat."""
    kumo.adapter |= {"power": 0, "operationMode": "off"}
    await ParkRecords(hass, ENTRY_ID).async_set(OFFICE, HvacMode.HEAT, time.time())
    return await load_entry(fan_park_defaults={"enabled": True})


async def test_parked_unit_looks_idle(hass: HomeAssistant, parked: MockConfigEntry) -> None:
    state = _state(hass)
    assert (state.state, state.attributes["hvac_action"]) == ("heat", "idle")
    assert state.attributes["temperature"] == 21


@pytest.mark.parametrize(
    ("action", "data", "commands", "state"),
    [
        ("turn_on", {}, {"power": 1, "operationMode": "heat"}, "heat"),
        ("turn_off", {}, {"power": 0, "operationMode": "off"}, "off"),
        ("set_hvac_mode", {"hvac_mode": "cool"}, {"power": 1, "operationMode": "cool"}, "cool"),
    ],
)
async def test_action_ends_parking(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    parked: MockConfigEntry,
    kumo: FakeKumo,
    action: str,
    data: dict[str, Any],
    commands: dict[str, Any],
    state: str,
) -> None:
    await _call(hass, action, **data)
    assert _sent(kumo) == commands
    assert _state(hass).state == state
    # Still so after a restart.
    kumo.adapter |= {"power": commands["power"], "operationMode": commands["operationMode"]}
    await pass_time(hass, freezer, 1)  # the record is saved a moment later
    await reload(hass, parked)
    assert _state(hass).state == state


async def test_choosing_the_parked_mode_keeps_it_parked(
    hass: HomeAssistant, parked: MockConfigEntry, kumo: FakeKumo
) -> None:
    await _call(hass, "set_hvac_mode", hvac_mode="heat")
    assert kumo.commands == []
    assert _state(hass).attributes["hvac_action"] == "idle"


async def test_room_sensor_replaces_the_unit_reading(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    hass.states.async_set("sensor.office", "18.5", {"unit_of_measurement": "°C"})
    await load_entry(remote_temp={OFFICE: {"entity_id": "sensor.office"}})
    assert _state(hass).attributes["current_temperature"] == 18.5
    kumo.commands.clear()

    await _call(hass, "set_temperature", temperature=23)
    assert _sent(kumo)["spHeat"] == 23
    kumo.commands.clear()
    await _call(hass, "set_temperature", temperature=24, hvac_mode="cool")
    assert _sent(kumo) == {"power": 1, "operationMode": "cool", "spCool": 24}
    assert _state(hass).attributes["temperature"] == 24


async def test_steered_target_can_be_set_while_switching_off(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    hass.states.async_set("sensor.office", "18.5", {"unit_of_measurement": "°C"})
    await load_entry(remote_temp={OFFICE: {"entity_id": "sensor.office"}})
    kumo.commands.clear()
    await _call(hass, "set_temperature", temperature=20, hvac_mode="off")
    assert _state(hass).state == "off"
    assert kumo.commands[0]["commands"]["power"] == 0
    assert _state(hass).attributes["temperature"] == 20


async def test_new_target_in_the_parked_mode_keeps_it_parked(
    hass: HomeAssistant, parked: MockConfigEntry, kumo: FakeKumo
) -> None:
    await _call(hass, "set_temperature", temperature=20, hvac_mode="heat")
    assert _state(hass).attributes["hvac_action"] == "idle"
    assert all("power" not in command["commands"] for command in kumo.commands)
    assert _state(hass).attributes["temperature"] == 20
