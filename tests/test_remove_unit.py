"""Deleting units that left the Kumo account, and what diagnostics reveal."""

import json
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.diagnostics import async_get_config_entry_diagnostics
from custom_components.ha_kumo_ws.pykumo2.errors import LocalTimeoutError
from custom_components.ha_kumo_ws.steer_records import SteerRecords

from .conftest import DAY, ENTRY_ID, SENSOR, LoadEntry, Setup, pass_time
from .kumo import BEDROOM, OFFICE, SITE, FakeAdapter, FakeKumo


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
    # A new login: the default one expires when a test lets a day pass.
    user = next(user for user in await hass.auth.async_get_users() if user.refresh_tokens)
    token = hass.auth.async_create_access_token(next(iter(user.refresh_tokens.values())))
    client = await hass_ws_client(hass, token)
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
    assert hass.states.get("climate.bedroom").state == "heat"


async def test_unit_that_left_the_account_can_be_deleted(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    load_entry: LoadEntry,
    kumo: FakeKumo,
    hass_ws_client: Any,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Steering has moved the setpoint, which stopping would normally undo.
    records = SteerRecords(hass, ENTRY_ID)
    record = records.record(BEDROOM)
    record.targets["heat"], record.written["heat"] = 19.0, 21.0
    await records.async_save()
    hass.states.async_set("sensor.bedroom", "19", {"unit_of_measurement": "°C"})
    entry = await load_entry(
        remote_temp={BEDROOM: {"entity_id": "sensor.bedroom"}},
        fan_park={BEDROOM: {"enabled": True}},
    )
    bedroom = hass.states.get("climate.bedroom")
    assert bedroom is not None
    assert bedroom.attributes["temperature"] == 19  # steered

    del kumo.units[BEDROOM]
    await pass_time(hass, freezer, DAY)
    kumo.commands.clear()
    assert await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))

    assert _device(hass, entry, BEDROOM) is None
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert not [e for e in entities if BEDROOM in e.unique_id]
    await pass_time(hass, freezer, 3600)
    assert hass.states.get("climate.bedroom") is None
    assert kumo.commands == []  # nothing is sent to a unit that is gone
    assert "Could not restore" not in caplog.text
    for name in ("steer", "fan_park"):
        store = hass_storage.get(f"{DOMAIN}.{ENTRY_ID}.{name}", {"data": {}})
        assert BEDROOM not in store["data"]

    # The other unit keeps running.
    assert hass.states.get("climate.office").state == "heat"


async def test_deleted_unit_comes_back_when_listed_again(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entry: MockConfigEntry,
    kumo: FakeKumo,
    hass_ws_client: Any,
) -> None:
    name = kumo.units.pop(BEDROOM)
    await pass_time(hass, freezer, DAY)
    assert await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))

    kumo.units[BEDROOM] = name
    await pass_time(hass, freezer, DAY)
    assert _device(hass, entry, BEDROOM) is not None
    assert hass.states.get("climate.bedroom").state == "heat"


async def test_cloud_outage_does_not_make_units_deletable(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entry: MockConfigEntry,
    kumo: FakeKumo,
    hass_ws_client: Any,
) -> None:
    kumo.down = True
    await pass_time(hass, freezer, DAY)
    assert not await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))


async def test_unit_that_answers_locally_cannot_be_deleted(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    kumo: FakeKumo,
    hass_ws_client: Any,
) -> None:
    entry = await setup(BEDROOM, cn105_enabled=True, remote_temp={BEDROOM: {"entity_id": SENSOR}})
    del kumo.units[BEDROOM]
    await pass_time(hass, freezer, DAY)
    assert not await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))

    adapters[BEDROOM].error = LocalTimeoutError("no answer")
    for _ in range(4):
        await pass_time(hass, freezer, 61)
    assert await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))
    assert hass.states.get("climate.bedroom") is None


async def test_unit_cannot_be_deleted_while_the_entry_is_unloaded(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    entry: MockConfigEntry,
    kumo: FakeKumo,
    hass_ws_client: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    del kumo.units[BEDROOM]
    await pass_time(hass, freezer, DAY)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not await delete_device(hass, hass_ws_client, _device(hass, entry, BEDROOM))
    assert "AttributeError" not in caplog.text  # refused, not crashed


async def test_diagnostics_hide_identifiers_and_keep_call_counts(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics, default=str)
    for private in (SITE, OFFICE, BEDROOM, "sensor.bedroom", entry.data["refresh_token"]):
        assert private not in text
    assert diagnostics["cloud"]["calls_last_hour"]["refresh"] == 1
