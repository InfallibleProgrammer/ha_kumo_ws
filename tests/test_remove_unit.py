"""Deleting units that left the Kumo account, and what diagnostics reveal."""

import json
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.diagnostics import async_get_config_entry_diagnostics
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState

from .conftest import LoadEntry
from .kumo import BEDROOM, OFFICE, SITE, FakeKumo


@pytest.fixture
async def entry(hass: HomeAssistant, load_entry: LoadEntry) -> MockConfigEntry:
    """A loaded cloud entry; a room sensor steers the bedroom, which also has smart control."""
    hass.states.async_set("sensor.bedroom", "19", {"unit_of_measurement": "°C"})
    return await load_entry(
        remote_temp={BEDROOM: {"entity_id": "sensor.bedroom"}},
        fan_park={BEDROOM: {"enabled": True}},
    )


def _device(hass: HomeAssistant, entry: MockConfigEntry, identifier: str) -> dr.DeviceEntry | None:
    return dr.async_get(hass).async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)


async def delete_device(
    hass: HomeAssistant, hass_ws_client: Any, device: dr.DeviceEntry | None
) -> bool:
    """Press Delete on the device page."""
    assert device is not None
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "config/device_registry/remove", "device_id": device.id}
    )
    response = await client.receive_json()
    await hass.async_block_till_done()
    return bool(response["success"])


async def test_listed_unit_and_hub_cannot_be_deleted(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any
) -> None:
    for identifier in (BEDROOM, f"{entry.entry_id}_hub"):
        assert not await delete_device(hass, hass_ws_client, _device(hass, entry, identifier))
        assert _device(hass, entry, identifier) is not None
    assert BEDROOM in entry.runtime_data.coordinators


async def test_unit_that_left_the_account_can_be_deleted(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    kumo: FakeKumo,
    hass_ws_client: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hub = entry.runtime_data
    assert BEDROOM in hub.services.steerers
    assert BEDROOM in hub.services.controllers
    del kumo.units[BEDROOM]
    await hub.async_refresh_inventory()
    kumo.commands.clear()
    # Steering has moved the setpoint, which stopping would normally undo.
    record = hub.services.steer_records.record(BEDROOM)
    record.targets["heat"], record.written["heat"] = 19.0, 21.0

    assert await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))

    assert _device(hass, entry, BEDROOM) is None
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert not [e for e in entities if BEDROOM in e.unique_id]
    services = hub.services
    for owned in (
        hub.devices,
        hub.links,
        hub.coordinators,
        services.steerers,
        services.controllers,
    ):
        assert BEDROOM not in owned
    assert services.steer_records.get(BEDROOM) is None
    assert kumo.commands == []  # nothing is sent to a unit that is gone
    assert "Could not restore" not in caplog.text

    # The other unit keeps running.
    assert OFFICE in hub.coordinators
    assert hass.states.get("climate.office").state == "heat"


async def test_deleted_unit_comes_back_when_listed_again(
    hass: HomeAssistant, entry: MockConfigEntry, kumo: FakeKumo, hass_ws_client: Any
) -> None:
    hub = entry.runtime_data
    name = kumo.units.pop(BEDROOM)
    await hub.async_refresh_inventory()
    assert await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))

    kumo.units[BEDROOM] = name
    await hub.async_refresh_inventory()
    await hass.async_block_till_done()
    assert _device(hass, entry, BEDROOM) is not None
    assert hass.states.get("climate.bedroom").state == "heat"


async def test_cloud_outage_does_not_make_units_deletable(
    hass: HomeAssistant, entry: MockConfigEntry, kumo: FakeKumo, hass_ws_client: Any
) -> None:
    kumo.down = True
    await entry.runtime_data.async_refresh_inventory()
    assert not await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))


async def test_unit_that_answers_locally_cannot_be_deleted(
    hass: HomeAssistant, entry: MockConfigEntry, kumo: FakeKumo, hass_ws_client: Any
) -> None:
    hub = entry.runtime_data
    del kumo.units[BEDROOM]
    await hub.async_refresh_inventory()
    with patch.object(hub.links[BEDROOM], "_state", LinkState.LOCAL_OK):
        assert not await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))


async def test_diagnostics_hide_identifiers_and_keep_call_counts(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics, default=str)
    for private in (SITE, OFFICE, BEDROOM, "sensor.bedroom", entry.data["refresh_token"]):
        assert private not in text
    assert diagnostics["cloud"]["calls_last_hour"]["refresh"] == 1
