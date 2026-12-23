"""The number, select and button entities, and what each sends."""

from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .conftest import PASSWORDS, SENSOR, Setup, pass_time
from .kumo import BEDROOM, OFFICE, FakeAdapter, FakeKumo

OFFSET = "number.{}_local_temperature_calibration"
SOURCE = "select.office_temperature_source"


def _state(hass: HomeAssistant, entity_id: str) -> tuple[str, Mapping[str, Any]]:
    state = hass.states.get(entity_id)
    assert state is not None, hass.states.async_entity_ids()
    return state.state, state.attributes


async def _set_offset(hass: HomeAssistant, unit: str, value: float) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": OFFSET.format(unit), "value": value}, blocking=True
    )


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        "select", "select_option", {"entity_id": SOURCE, "option": option}, blocking=True
    )


# --- temperature offset -------------------------------------------------------------------


async def test_offset_is_relayed_by_the_cloud(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    await setup()
    await _set_offset(hass, "office", 1.5)
    assert [body["adapter"] for body in kumo.relayed] == [{"status": {"roomTempOffset": 1.5}}]
    # The unit moves its setpoints along with the offset, so they are sent again.
    sent = {key: value for c in kumo.commands for key, value in c["commands"].items()}
    assert (sent["spHeat"], sent["spCool"]) == (21, 25)
    assert _state(hass, OFFSET.format("office"))[0] == "1.5"


async def test_offset_is_sent_locally_when_allowed(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter], kumo: FakeKumo
) -> None:
    await setup(OFFICE, local_room_temp_offset=True)
    await _set_offset(hass, "office", -1)
    assert adapters[OFFICE].sent == [{"roomTempOffset": -1}, {"spHeat": 21.0}, {"spCool": 25.0}]
    assert kumo.relayed == []


async def test_offset_alone_when_the_setpoints_are_unknown(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    del kumo.adapter["spHeat"], kumo.adapter["spCool"]
    await setup()
    await _set_offset(hass, "office", 1)
    assert len(kumo.relayed) == 1
    assert kumo.commands == []


async def test_offset_needs_a_way_to_send_it(hass: HomeAssistant, setup: Setup) -> None:
    await setup(OFFICE, BEDROOM, connection_mode="local_only")
    assert hass.states.async_entity_ids("number") == []


async def test_offset_is_unavailable_while_a_sensor_steers(
    hass: HomeAssistant, setup: Setup
) -> None:
    await setup(remote_temp={BEDROOM: {"entity_id": SENSOR}})
    assert _state(hass, OFFSET.format("bedroom"))[0] == "unavailable"
    assert _state(hass, OFFSET.format("office"))[0] != "unavailable"


# --- temperature source -------------------------------------------------------------------


async def test_source_offers_what_the_unit_can_use(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    await setup(OFFICE)
    state, attributes = _state(hass, SOURCE)
    assert state == "returnair"
    options = set(attributes["options"])
    assert "api_setup_required" in options  # no room sensor chosen yet
    assert not options & {"api", "unset", "sensor0", "sensor1"}

    adapters[OFFICE].sensors = {"0": {"uuid": "abc", "temperature": 19.5}}
    for _ in range(6):
        await pass_time(hass, freezer, 61)
    options = set(_state(hass, SOURCE)[1]["options"])
    assert "sensor0" in options
    assert "sensor1" not in options

    await _select(hass, "sensor0")
    assert adapters[OFFICE].sent == [{"tempSource": "sensor0"}]
    assert _state(hass, SOURCE)[0] == "sensor0"


async def test_source_that_cannot_be_set_is_refused(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    with patch.dict(FakeAdapter.DEFAULTS, {"tempSource": "unset"}):
        await setup(OFFICE)
    assert _state(hass, SOURCE)[0] == "unset"
    for option, key in (
        ("api_setup_required", "api_setup_required"),
        ("unset", "temp_source_not_settable"),
    ):
        with pytest.raises(HomeAssistantError) as raised:
            await _select(hass, option)
        assert raised.value.translation_key == key
    with pytest.raises(ServiceValidationError):
        await _select(hass, "sensor3")
    assert adapters[OFFICE].sent == []


async def test_source_exists_only_with_local_control(hass: HomeAssistant, setup: Setup) -> None:
    await setup(method="cloud_ws")
    assert hass.states.async_entity_ids("select") == []
    assert hass.states.async_entity_ids("button") == []


# --- buttons ------------------------------------------------------------------------------


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_reboot_reads_the_profile_again(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    await setup(OFFICE)
    office = adapters[OFFICE]
    await pass_time(hass, freezer, 61)
    office.reads.clear()
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.office_reboot_adapter"}, blocking=True
    )
    assert office.sent == [{"runState": "reboot"}]
    await pass_time(hass, freezer, 61)
    assert "profile" in office.reads


async def test_failed_credential_refresh_is_reported(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo, caplog: pytest.LogCaptureFixture
) -> None:
    await setup(OFFICE)
    press = {"entity_id": hass.states.async_entity_ids("button")}
    # Kumo answers without passwords: the units are named, nothing is wrong.
    with patch(PASSWORDS, AsyncMock(return_value={})):
        await hass.services.async_call("button", "press", press, blocking=True)
    assert "Credential refresh failed" in caplog.text
    assert BEDROOM in caplog.text

    kumo.down = True
    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call("button", "press", press, blocking=True)
    assert raised.value.translation_key == "refresh_credentials_failed"
