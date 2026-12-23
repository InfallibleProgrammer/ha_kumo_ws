"""Setting up, migrating and removing the entry."""

from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.entity import unique_id
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError, CloudError

from .conftest import ENTRY_ID, PACKAGE, SENSOR, Setup, reload
from .kumo import OFFICE, PASSWORD, SITE, USER, FakeAdapter, FakeKumo


def _old_entry(hass: HomeAssistant, version: int) -> MockConfigEntry:
    """What the first, cloud-only release stored."""
    data = {"username": USER, "password": PASSWORD, "site_ids": [SITE], "refresh_on_connect": False}
    entry = MockConfigEntry(domain=DOMAIN, version=version, unique_id=USER, data=data)
    entry.add_to_hass(hass)
    return entry


async def test_first_version_is_migrated(hass: HomeAssistant, kumo: FakeKumo) -> None:
    entry = _old_entry(hass, 1)
    registry = er.async_get(hass)
    old = {
        key: registry.async_get_or_create(
            "sensor", DOMAIN, unique_id(OFFICE, key), config_entry=entry
        ).entity_id
        for key in ("RSSI", "Two-Figures Code", "other")
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (entry.version, entry.state) == (2, ConfigEntryState.LOADED)
    assert entry.data["setup_method"] == "cloud_ws"
    assert entry.data["site_ids"] == [SITE]
    assert entry.options["connection_mode"] == "cloud_only"
    assert entry.options["refresh_on_connect"] is False
    # The sensors keep their entity IDs, and so their history.
    kept = {}
    for key, entity_id in old.items():
        entity = registry.async_get(entity_id)
        assert entity is not None
        kept[key] = entity.unique_id
    assert kept == {
        "RSSI": unique_id(OFFICE, "wifi_rssi"),
        "Two-Figures Code": unique_id(OFFICE, "two_figures_code"),
        "other": unique_id(OFFICE, "other"),
    }
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_entry_from_a_newer_version_is_refused(hass: HomeAssistant, kumo: FakeKumo) -> None:
    entry = _old_entry(hass, 3)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (AuthenticationError("no"), ConfigEntryState.SETUP_ERROR),
        (CloudError("down"), ConfigEntryState.SETUP_RETRY),
        (RuntimeError(), ConfigEntryState.SETUP_ERROR),
    ],
)
@pytest.mark.parametrize("step", ["hub.async_default_cidrs", "async_setup_repairs"])
async def test_failed_setup_closes_the_connections(
    hass: HomeAssistant,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    step: str,
    error: Exception,
    state: ConfigEntryState,
) -> None:
    entry = await setup(OFFICE)
    first = adapters.pop(OFFICE)
    with patch(f"{PACKAGE}.{step}", side_effect=error):
        await hass.config_entries.async_reload(entry.entry_id)
    assert first.closed
    if step == "async_setup_repairs":  # nothing there is expected to fail
        state = ConfigEntryState.SETUP_ERROR
        assert adapters[OFFICE].closed
    assert entry.state is state


async def test_cn105_sensors_follow_the_selected_codes(hass: HomeAssistant, setup: Setup) -> None:
    entry = await setup(OFFICE, cn105_enabled=True, cn105_codes=[3, 9])
    registry = er.async_get(hass)

    def disabled_by(key: str) -> er.RegistryEntryDisabler | None:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id(OFFICE, key))
        assert entity_id is not None
        entity = registry.async_get(entity_id)
        assert entity is not None
        return entity.disabled_by

    async def select(**options: Any) -> None:
        hass.config_entries.async_update_entry(entry, options=options)
        await reload(hass, entry)

    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id(OFFICE, "sub_mode"))
    assert entity_id is not None
    registry.async_update_entity(entity_id, disabled_by=None)
    integration, user = er.RegistryEntryDisabler.INTEGRATION, er.RegistryEntryDisabler.USER

    await select(cn105_enabled=True, cn105_codes=[3])
    assert disabled_by("sub_mode") is integration
    await select(cn105_enabled=True, cn105_codes=[3, 9])
    assert disabled_by("sub_mode") is None

    registry.async_update_entity(entity_id, disabled_by=user)
    await select(cn105_enabled=False)
    await select(cn105_enabled=True, cn105_codes=[3, 9])
    assert disabled_by("sub_mode") is user  # their choice stays


async def test_retired_sensors_are_removed(hass: HomeAssistant, setup: Setup) -> None:
    entry = await setup(OFFICE)
    registry = er.async_get(hass)
    for key in ("defrost", "standby"):
        registry.async_get_or_create(
            "binary_sensor", DOMAIN, unique_id(OFFICE, key), config_entry=entry
        )
    await reload(hass, entry)
    for key in ("defrost", "standby"):
        assert registry.async_get_entity_id("binary_sensor", DOMAIN, unique_id(OFFICE, key)) is None
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, unique_id(OFFICE, "filter_dirty"))


async def test_removing_the_entry_deletes_what_it_stored(
    hass: HomeAssistant, setup: Setup, hass_storage: dict[str, Any]
) -> None:
    entry = await setup(
        OFFICE, remote_temp={OFFICE: {"entity_id": SENSOR}}, fan_park_defaults={"smart_fan": True}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [key for key in hass_storage if key.startswith(DOMAIN)]
    await hass.config_entries.async_remove(ENTRY_ID)
    await hass.async_block_till_done()
    assert not [key for key in hass_storage if key.startswith(DOMAIN)]
    assert entry.state is ConfigEntryState.NOT_LOADED
