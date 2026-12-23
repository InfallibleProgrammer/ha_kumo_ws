"""The Configure menu."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.errors import LocalAuthError
from custom_components.ha_kumo_ws.storage import async_load_service, async_save_units

from .conftest import PACKAGE, PASSWORDS, LoadEntry, suggested
from .kumo import (
    BEDROOM,
    CRYPTO,
    LOCAL_PASSWORD,
    OFFICE,
    PASSWORD,
    SITE,
    USER,
    FakeAdapter,
    FakeKumo,
    credentials,
)

LOCAL = "local:test"
NEW_PASSWORD = "c2VjcmV0LWI="
DISCOVERY = f"{PACKAGE}.adapters.discovery"
OFFICE_LABEL = f"Office ({OFFICE})"


@pytest.fixture
def no_setup() -> Iterator[None]:
    """Saving options reloads the entry; don't contact a local unit."""
    with patch(f"{PACKAGE}.async_setup_entry", return_value=True):
        yield


@pytest.fixture
async def local(hass: HomeAssistant, kumo: FakeKumo, no_setup: None) -> MockConfigEntry:
    """An entry with one local unit and no cloud login, not loaded."""
    unit = UnitCredentials(
        OFFICE, Secret(LOCAL_PASSWORD), Secret(CRYPTO), label="Office", address="192.0.2.10"
    )
    await async_save_units(hass, LOCAL, [unit])
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=LOCAL, data={"setup_method": "local_backup"}
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def mixed(
    hass: HomeAssistant, adapters: dict[str, FakeAdapter]
) -> AsyncIterator[MockConfigEntry]:
    """A loaded entry with a cloud login; only the office has local credentials."""
    await async_save_units(hass, USER, [credentials(OFFICE)])
    data = {"username": USER, "password": PASSWORD, "site_ids": [SITE]}
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=USER, data={"setup_method": "cloud_fetch", **data}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(entry.entry_id)


def _has_dynamic_fan(hass: HomeAssistant, name: str) -> bool:
    state = hass.states.get(f"climate.{name}")
    assert state is not None
    return "dynamic" in state.attributes["fan_modes"]


def _fields(result: Any) -> list[str]:
    return [str(marker) for marker in result["data_schema"].schema]


async def _open(hass: HomeAssistant, entry: MockConfigEntry, *path: str) -> Any:
    result: Any = await hass.config_entries.options.async_init(entry.entry_id)
    for step in path:
        assert result["type"] is FlowResultType.MENU
        result = await _next(hass, result, next_step_id=step)
    return result


async def _next(hass: HomeAssistant, result: Any, **user_input: Any) -> Any:
    """Submit a step, then wait out any progress screen."""
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    if result["type"] is FlowResultType.CREATE_ENTRY:
        await hass.async_block_till_done()  # the reload
    return result


async def test_local_menu(hass: HomeAssistant, local: MockConfigEntry) -> None:
    assert (await _open(hass, local))["menu_options"] == [
        "connection",
        "climate",
        "fan_park",
        "network",
        "cn105",
        "remote_temp",
        "credentials",
    ]


async def test_cloud_menu_has_no_local_steps(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    menu = (await _open(hass, await load_entry()))["menu_options"]
    assert menu == ["connection", "climate", "fan_park", "remote_temp"]


async def test_connection(hass: HomeAssistant, mixed: MockConfigEntry) -> None:
    result = await _open(hass, mixed, "connection")
    form = {
        "connection_mode": "auto",
        "socket_idle_disconnect": 300,
        "refresh_on_connect": True,
    }
    with pytest.raises(InvalidData):
        await _next(hass, result, poll_interval=1, **form)
    await _next(hass, result, poll_interval=60, **form)
    assert mixed.options["poll_interval"] == 60


async def test_cloud_entry_has_no_poll_interval(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    """Only local connections are polled; a value saved earlier is kept."""
    entry = await load_entry(poll_interval=45)
    result = await _open(hass, entry, "connection")
    assert _fields(result) == ["socket_idle_disconnect", "refresh_on_connect"]
    await _next(hass, result, socket_idle_disconnect=300, refresh_on_connect=False)
    assert entry.options["socket_idle_disconnect"] == 300
    assert entry.options["poll_interval"] == 45


async def test_connection_mode_needs_both_routes(
    hass: HomeAssistant, local: MockConfigEntry, mixed: MockConfigEntry
) -> None:
    assert _fields(await _open(hass, local, "connection")) == ["poll_interval"]
    result = await _open(hass, mixed, "connection")
    form = {"poll_interval": 30, "socket_idle_disconnect": 600, "refresh_on_connect": True}
    await _next(hass, result, connection_mode="local_only", **form)
    assert mixed.options["connection_mode"] == "local_only"


async def test_entry_without_units(hass: HomeAssistant, kumo: FakeKumo, no_setup: None) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=LOCAL, data={"setup_method": "local_backup"}
    )
    entry.add_to_hass(hass)
    assert "unit" not in _fields(await _open(hass, entry, "network"))
    for step, reason in (("remote_temp", "no_units"), ("fan_park", "no_devices")):
        result = await _open(hass, entry, step)
        assert (result["type"], result["reason"]) == (FlowResultType.ABORT, reason)


async def test_temperature_step(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    entry = await load_entry()
    await _next(hass, await _open(hass, entry, "climate"), target_temp_step="whole")
    state = hass.states.get("climate.office")
    assert state is not None
    assert state.attributes["target_temp_step"] == 1


# --- network ------------------------------------------------------------------------------


async def test_bad_subnet_is_refused(hass: HomeAssistant, local: MockConfigEntry) -> None:
    result = await _open(hass, local, "network")
    typed = {"cidrs": ["nonsense"], "unit": OFFICE, "rescan": True}
    result = await _next(hass, result, **typed)
    assert result["errors"] == {"cidrs": "invalid_cidr"}
    assert suggested(result) == typed


async def test_pin_an_address(hass: HomeAssistant, local: MockConfigEntry) -> None:
    result = await _next(hass, await _open(hass, local, "network"), unit=OFFICE, rescan=False)
    assert result["description_placeholders"]["address"] == "192.0.2.10"
    result = await _next(hass, result, address="nonsense")
    assert result["errors"] == {"address": "invalid_ip"}
    assert suggested(result) == {"address": "nonsense"}
    await _next(hass, result, address="192.0.2.50")
    assert local.options["ip_overrides"] == {OFFICE: "192.0.2.50"}


async def test_clear_a_pinned_address(hass: HomeAssistant, local: MockConfigEntry) -> None:
    hass.config_entries.async_update_entry(local, options={"ip_overrides": {OFFICE: "192.0.2.50"}})
    service = await async_load_service(hass, LOCAL)
    await service.async_set_address(OFFICE, "192.0.2.50", pinned=True)
    result = await _next(hass, await _open(hass, local, "network"), unit=OFFICE, rescan=False)
    assert result["description_placeholders"]["address"] == "192.0.2.50"
    assert suggested(result) == {"address": "192.0.2.50"}
    await _next(hass, result)
    assert local.options["ip_overrides"] == {}
    unit = (await async_load_service(hass, LOCAL)).get(OFFICE)
    assert unit is not None
    assert not unit.address_pinned


async def test_rescan_saves_the_address_found(hass: HomeAssistant, local: MockConfigEntry) -> None:
    with (
        patch(f"{DISCOVERY}.signed_probe", AsyncMock(return_value=False)),
        patch(f"{DISCOVERY}.fingerprint_scan", AsyncMock(return_value=["192.0.2.77"])),
        patch(f"{DISCOVERY}.match_units", AsyncMock(return_value={OFFICE: "192.0.2.77"})),
    ):
        result = await _open(hass, local, "network")
        result = await _next(hass, result, cidrs=["192.0.2.0/24"], rescan=True)
    assert result["description_placeholders"] == {"found": "1", "total": "1"}
    await _next(hass, result)
    assert local.options["cidrs"] == ["192.0.2.0/24"]
    unit = (await async_load_service(hass, LOCAL)).get(OFFICE)
    assert unit is not None
    assert unit.address == "192.0.2.77"


async def test_failed_rescan_finds_nothing(hass: HomeAssistant, local: MockConfigEntry) -> None:
    with patch(f"{DISCOVERY}.signed_probe", side_effect=RuntimeError):
        result = await _next(hass, await _open(hass, local, "network"), rescan=True)
    assert result["description_placeholders"] == {"found": "0", "total": "1"}


async def test_cn105(hass: HomeAssistant, local: MockConfigEntry) -> None:
    result = await _open(hass, local, "cn105")
    await _next(hass, result, cn105_enabled=True, cn105_codes=["6", "3"], cn105_interval=120)
    assert local.options["cn105_enabled"] is True
    assert local.options["cn105_codes"] == [3, 6]
    assert local.options["cn105_interval"] == 120


# --- room sensor --------------------------------------------------------------------------

STEERING = {
    "trim": True,
    "bias_tau": 25,
    "trim_time": 120,
    "max_trim": 3.6,
    "min_write": 5,
    "warmup": 10,
    "steady_band": 1.8,
}


async def test_map_and_remove_a_room_sensor(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    """Form values are in minutes and the user's degrees; stored ones in seconds and Celsius."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await load_entry()
    result = await _next(hass, await _open(hass, entry, "remote_temp"), unit=OFFICE)
    form = {"stale_auto": False, "stale_after": 10, "lost_after": 45, "steering": STEERING}
    await _next(hass, result, entity_id="sensor.office", **form)
    assert entry.options["remote_temp"] == {
        OFFICE: {
            "entity_id": "sensor.office",
            "stale_after": 600,
            "lost_after": 2700,
            "trim": True,
            "bias_tau": 1500,
            "trim_time": 7200,
            "max_trim": 2.0,
            "min_write": 300,
            "warmup": 600,
            "steady_band": 1.0,
        }
    }
    result = await _open(hass, entry, "remote_temp")
    assert result["description_placeholders"]["mapped"] == f"{OFFICE_LABEL} = sensor.office"
    result = await _next(hass, result, unit=OFFICE)
    assert suggested(result) == {"entity_id": "sensor.office", **form}
    await _next(hass, result, **form)
    assert entry.options["remote_temp"] == {}


async def test_local_room_sensor(hass: HomeAssistant, local: MockConfigEntry) -> None:
    result = await _next(hass, await _open(hass, local, "remote_temp"), unit=OFFICE)
    await _next(
        hass,
        result,
        entity_id="sensor.office",
        interval=30,
        manage_source=False,
        stale_auto=True,
        stale_after=10,
        lost_after=30,
    )
    assert local.options["remote_temp"][OFFICE] == {
        "entity_id": "sensor.office",
        "interval": 30,
        "manage_source": False,
        "lost_after": 1800,
    }


# --- smart control ------------------------------------------------------------------------

FAN = {"smart_fan": True, "full_speed_at": 3.6, "fan_hysteresis": 0.45, "fan_hold": 120}
AUTO_OFF = {
    "enabled": False,
    "off_margin": 0.9,
    "restart_margin": 1.8,
    "dwell": 3,
    "idle_dwell": 1,
    "min_on": 10,
    "min_off": 5,
}


async def test_smart_control_defaults(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    entry = await load_entry()
    result = await _open(hass, entry, "fan_park")
    assert result["description_placeholders"]["enabled"] == "-"
    await _next(hass, result, smart_fan=True, enabled=False)
    assert entry.options["fan_park_defaults"] == {"smart_fan": True, "enabled": False}
    assert _has_dynamic_fan(hass, "office")
    assert _has_dynamic_fan(hass, "bedroom")


async def test_tune_one_unit_then_return_to_defaults(
    hass: HomeAssistant, load_entry: LoadEntry
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await load_entry()
    result = await _open(hass, entry, "fan_park")
    result = await _next(hass, result, smart_fan=False, enabled=False, unit=OFFICE)
    await _next(hass, result, use_defaults=False, fan=FAN, auto_off=AUTO_OFF)
    stored = entry.options["fan_park"][OFFICE]
    assert (stored["full_speed_at"], stored["restart_margin"]) == (2.0, 1.0)
    assert (stored["dwell"], stored["fan_hold"]) == (180, 120)
    assert _has_dynamic_fan(hass, "office")
    assert not _has_dynamic_fan(hass, "bedroom")

    result = await _open(hass, entry, "fan_park")
    assert result["description_placeholders"]["enabled"] == OFFICE_LABEL
    result = await _next(hass, result, smart_fan=False, enabled=False, unit=OFFICE)
    assert suggested(result) == {"use_defaults": False, "fan": FAN, "auto_off": AUTO_OFF}
    await _next(hass, result, use_defaults=True, fan=FAN, auto_off=AUTO_OFF)
    assert entry.options["fan_park"] == {}


async def test_unit_with_everything_off_is_not_stored(
    hass: HomeAssistant, load_entry: LoadEntry
) -> None:
    entry = await load_entry(fan_park={OFFICE: {"smart_fan": True}})
    result = await _open(hass, entry, "fan_park")
    result = await _next(hass, result, smart_fan=False, enabled=False, unit=OFFICE)
    off = {**FAN, "smart_fan": False}
    await _next(hass, result, use_defaults=False, fan=off, auto_off=AUTO_OFF)
    assert entry.options["fan_park"] == {}


# --- credentials --------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["view_credentials", "export_kumo_cache"])
async def test_export_shows_secrets_only_in_the_copy_field(
    hass: HomeAssistant, local: MockConfigEntry, step: str
) -> None:
    result = await _next(hass, await _open(hass, local, "credentials", step))
    assert result["step_id"] == "credentials_copy"
    assert LOCAL_PASSWORD not in str(result["description_placeholders"])
    (field,) = result["data_schema"].schema
    assert LOCAL_PASSWORD in field.description["suggested_value"]
    await _next(hass, result)
    assert local.options == {}


async def test_import_credentials(hass: HomeAssistant, local: MockConfigEntry) -> None:
    result = await _open(hass, local, "credentials", "import_credentials")
    result = await _next(hass, result, backup="not json")
    assert result["errors"] == {"base": "invalid_backup"}
    assert suggested(result) == {"backup": "not json"}
    result = await _next(hass, result, backup="{}")
    assert result["errors"] == {"base": "no_units"}
    table = (
        f'{{"{BEDROOM}": {{"serial": "{BEDROOM}", "password": "{LOCAL_PASSWORD}",'
        f' "cryptoSerial": "{CRYPTO}"}}, "X": {{"serial": "X"}}}}'
    )
    result = await _next(hass, result, backup=table)
    assert result["description_placeholders"]["added"] == BEDROOM
    assert result["description_placeholders"]["rejected"] == "X: missing_password"
    await _next(hass, result)
    assert set((await async_load_service(hass, LOCAL)).all()) == {OFFICE, BEDROOM}


async def test_export_marks_pinned_addresses(hass: HomeAssistant, local: MockConfigEntry) -> None:
    service = await async_load_service(hass, LOCAL)
    await service.async_set_address(OFFICE, "192.0.2.50", pinned=True)
    result = await _next(hass, await _open(hass, local, "credentials", "view_credentials"))
    assert "192.0.2.50 (pinned)" in result["description_placeholders"]["units"]


async def _import(
    hass: HomeAssistant, entry: MockConfigEntry, serial: str, password: str = LOCAL_PASSWORD
) -> Any:
    result = await _open(hass, entry, "credentials", "import_credentials")
    unit = {"serial": serial, "password": password, "cryptoSerial": CRYPTO, "label": "Attic"}
    result = await _next(hass, result, backup=json.dumps({serial: unit}))
    await _next(hass, result)
    await hass.async_block_till_done(wait_background_tasks=True)
    return result["description_placeholders"]


async def test_import_connects_a_running_unit(
    hass: HomeAssistant, mixed: MockConfigEntry, adapters: dict[str, FakeAdapter]
) -> None:
    """The hub picks imported credentials up itself; the entry isn't reloaded."""
    office = adapters[OFFICE]
    assert (await _import(hass, mixed, BEDROOM))["added"] == BEDROOM
    assert set(adapters) == {OFFICE, BEDROOM}
    assert adapters[OFFICE] is office

    bedroom = adapters[BEDROOM]
    assert (await _import(hass, mixed, BEDROOM, NEW_PASSWORD))["updated"] == BEDROOM
    assert adapters[BEDROOM] is bedroom  # the same connection, with the new password
    assert bedroom.credentials.password_b64.reveal() == NEW_PASSWORD


@pytest.fixture
def wants_new_password() -> Iterator[None]:
    """Adapters refuse every password except the new one."""
    real = FakeAdapter.retrieve

    async def retrieve(self: FakeAdapter, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if self.credentials.password_b64.reveal() != NEW_PASSWORD:
            raise LocalAuthError("no")
        return await real(self, *args, **kwargs)

    with patch.object(FakeAdapter, "retrieve", retrieve):
        yield


async def test_import_tries_a_unit_that_refused_its_credentials_at_once(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    wants_new_password: None,
    mixed: MockConfigEntry,
    adapters: dict[str, FakeAdapter],
) -> None:
    for _ in range(2):
        freezer.tick(timedelta(seconds=61))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    link = hass.states.get("sensor.office_link_state")
    assert link is not None
    assert link.state == "auth_stale"
    requests = adapters[OFFICE].requests
    requests.clear()
    await _import(hass, mixed, OFFICE, NEW_PASSWORD)
    assert len(requests) == 1  # without waiting for a poll


async def test_import_adds_a_unit_that_is_not_in_the_account(
    hass: HomeAssistant, mixed: MockConfigEntry, adapters: dict[str, FakeAdapter]
) -> None:
    await _import(hass, mixed, "SERIAL-ATTIC")
    assert "SERIAL-ATTIC" in adapters
    climate = hass.states.get("climate.attic")
    assert climate is not None
    assert climate.state == "heat"
    assert hass.states.get("sensor.attic_active_connection") is not None


async def test_cloud_refresh(
    hass: HomeAssistant,
    mixed: MockConfigEntry,
    adapters: dict[str, FakeAdapter],
    kumo: FakeKumo,
) -> None:
    kumo.crypto[BEDROOM] = CRYPTO
    with patch(PASSWORDS, AsyncMock(return_value={BEDROOM: LOCAL_PASSWORD})):
        result = await _open(hass, mixed, "credentials", "refresh_from_cloud")
    assert result["description_placeholders"] == {
        "refreshed": BEDROOM,
        "missing": f"{OFFICE} (no_crypto_serial)",
        "error": "-",
    }
    await _next(hass, result)
    assert BEDROOM in adapters
    assert mixed.options == {}


async def test_cloud_refresh_reports_an_unexpected_error(
    hass: HomeAssistant, mixed: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    with patch(f"{PACKAGE}.adapters.CloudInventory.async_list_units", side_effect=RuntimeError):
        result = await _open(hass, mixed, "credentials", "refresh_from_cloud")
    assert result["description_placeholders"]["error"] == "unknown"
    assert "Unexpected error refreshing credentials" in caplog.text


async def test_cloud_refresh_ends_when_the_entry_is_unloaded(
    hass: HomeAssistant, mixed: MockConfigEntry, kumo: FakeKumo
) -> None:
    kumo.crypto[BEDROOM] = CRYPTO
    waiting = asyncio.Event()

    async def wait(*_args: Any) -> dict[str, str]:
        waiting.set()
        await asyncio.Event().wait()
        return {}

    options = hass.config_entries.options
    result = await _open(hass, mixed, "credentials")
    with patch(PASSWORDS, wait):
        result = await options.async_configure(
            result["flow_id"], {"next_step_id": "refresh_from_cloud"}
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await waiting.wait()
        assert await hass.config_entries.async_unload(mixed.entry_id)
    result = await options.async_configure(result["flow_id"])
    assert result["description_placeholders"]["error"] == "cancelled"


async def test_cloud_refresh_needs_a_loaded_entry(
    hass: HomeAssistant, local: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        local, data={**local.data, "username": "user@example.com", "refresh_token": "token"}
    )
    result = await _open(hass, local, "credentials", "refresh_from_cloud")
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "not_loaded")
