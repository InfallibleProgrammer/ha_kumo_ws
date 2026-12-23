"""Sensors that depend on the unit: how it is connected, and what it reports."""

import dataclasses
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_DHCP, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.entity import unique_id
from custom_components.ha_kumo_ws.storage import async_save_units

from .conftest import LoadEntry
from .kumo import BEDROOM, OFFICE, PASSWORD, SITE, USER, FakeAdapter, credentials

ROOM = "sensor.room"
MAC = "02:00:00:00:00:01"

type Setup = Callable[..., Awaitable[MockConfigEntry]]


@pytest.fixture
async def setup(hass: HomeAssistant, adapters: dict[str, FakeAdapter]) -> Any:
    """The office is local, the bedroom is reached over the cloud."""
    entries: list[MockConfigEntry] = []

    async def run(**options: Any) -> MockConfigEntry:
        await async_save_units(hass, USER, [dataclasses.replace(credentials(OFFICE), mac=MAC)])
        data = {"username": USER, "password": PASSWORD, "site_ids": [SITE]}
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=2,
            unique_id=USER,
            data={"setup_method": "cloud_fetch", **data},
            options=options,
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entries.append(entry)
        return entry

    yield run
    for entry in entries:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


def _keys(hass: HomeAssistant, entry: MockConfigEntry, serial: str) -> set[str]:
    """The sensors a unit has, enabled or not."""
    prefix = unique_id(serial, "")
    return {
        entity.unique_id.removeprefix(prefix)
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if entity.domain == "sensor" and entity.unique_id.startswith(prefix)
    }


async def _poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Six minutes; wireless sensors are read every five."""
    for _ in range(6):
        freezer.tick(timedelta(seconds=61))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_optional_sensors_follow_the_options(hass: HomeAssistant, setup: Setup) -> None:
    entry = await setup()
    basic = {"active_thermistor", "active_transport", "link_state", "two_figures_code", "wifi_rssi"}
    assert _keys(hass, entry, OFFICE) == _keys(hass, entry, BEDROOM) == basic

    hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
    options = {"cn105_enabled": True, "remote_temp": {BEDROOM: {"entity_id": ROOM}}}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    cn105 = {
        "compressor_runtime",
        "cn105_room_temperature",
        "fan_stage",
        "outdoor_temperature",
        "sub_mode",
    }
    assert _keys(hass, entry, OFFICE) == basic | cn105
    # Only a steered unit has a setpoint shift.
    steered = {"setpoint_shift", "unit_room_temperature"}
    assert _keys(hass, entry, BEDROOM) == basic | cn105 | steered


async def test_cloud_only_setup_has_no_local_sensors(
    hass: HomeAssistant, load_entry: LoadEntry
) -> None:
    entry = await load_entry(cn105_enabled=True)
    assert _keys(hass, entry, OFFICE) == {
        "active_transport",
        "link_state",
        "two_figures_code",
        "wifi_rssi",
    }


async def test_local_sensor_is_unavailable_over_the_cloud(
    hass: HomeAssistant, setup: Setup
) -> None:
    await setup()
    office = hass.states.get("sensor.office_active_thermistor")
    bedroom = hass.states.get("sensor.bedroom_active_thermistor")
    assert office is not None
    assert office.state == "unknown"
    assert bedroom is not None
    assert bedroom.state == "unavailable"


async def test_paired_wireless_sensor_appears_and_goes(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await setup()
    assert hass.states.get("sensor.office_sensor_1_temperature") is None
    adapters[OFFICE].sensors = {"0": {"uuid": "abc", "temperature": 19.5, "battery": 80}}
    await _poll(hass, freezer)
    temperature = hass.states.get("sensor.office_sensor_1_temperature")
    battery = hass.states.get("sensor.office_sensor_1_battery")
    assert temperature is not None
    assert temperature.state == "19.5"
    assert battery is not None
    assert battery.state == "80"

    adapters[OFFICE].sensors = {}
    await _poll(hass, freezer)
    gone = hass.states.get("sensor.office_sensor_1_temperature")
    assert gone is not None
    assert gone.state == "unavailable"
    assert "unique ID" not in caplog.text  # every sensor was added once


async def test_adapter_is_followed_to_a_new_address(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    await setup()
    office = adapters[OFFICE]
    sighting = DhcpServiceInfo(ip="192.0.2.77", hostname="", macaddress=MAC.replace(":", ""))
    result: Any = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=sighting
    )
    assert result["reason"] == "already_configured"
    assert adapters[OFFICE] is office
    assert office.address == "192.0.2.77"
