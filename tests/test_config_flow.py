"""Setup, reauth, reconfigure and DHCP flows."""

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_DHCP, SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.config_flow import local_unique_id
from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.credentials.provider import FetchResult
from custom_components.ha_kumo_ws.pykumo2.errors import CloudError
from custom_components.ha_kumo_ws.storage import async_load_service, async_save_units, storage_key

from .conftest import PACKAGE, LoadEntry, suggested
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
    jwt,
)

LOGIN = {"username": USER, "password": PASSWORD}
MAC = "00:11:22:33:44:55"


def _unit(serial: str = OFFICE, **fields: Any) -> UnitCredentials:
    return UnitCredentials(serial, Secret(LOCAL_PASSWORD), Secret(CRYPTO), **fields)


def _backup(*serials: str) -> str:
    units = [{"serial": s, "password": LOCAL_PASSWORD, "cryptoSerial": CRYPTO} for s in serials]
    return json.dumps({"format": "ha_kumo_ws.credentials", "version": 1, "units": units})


@pytest.fixture
def no_setup() -> Iterator[AsyncMock]:
    """Create entries without starting them, so no local unit is contacted."""
    with patch(f"{PACKAGE}.async_setup_entry", return_value=True) as setup:
        yield setup


@pytest.fixture
def discovered() -> Iterator[AsyncMock]:
    """Network discovery finds the office unit."""
    found = AsyncMock(return_value={OFFICE: "192.0.2.10"})
    with patch(f"{PACKAGE}.config_flow.async_discover_addresses", found):
        yield found


@pytest.fixture
def fetched() -> Iterator[AsyncMock]:
    """The cloud credential fetch."""
    fetch = AsyncMock(return_value=FetchResult(units=[_unit(label="Office")]))
    with patch(f"{PACKAGE}.config_flow.CloudCredentialProvider.fetch", fetch):
        yield fetch


async def _start(hass: HomeAssistant, method: str) -> Any:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    return await _next(hass, result, next_step_id=method)


async def _next(hass: HomeAssistant, result: Any, **user_input: Any) -> Any:
    """Submit a step, then wait out any progress screen."""
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


def _entry(hass: HomeAssistant, method: str, **data: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=USER, data={"setup_method": method, **data}
    )
    entry.add_to_hass(hass)
    return entry


# --- cloud setup --------------------------------------------------------------------------


async def test_cloud_setup(hass: HomeAssistant, kumo: FakeKumo) -> None:
    result = await _start(hass, "cloud_ws")
    assert result["step_id"] == "cloud_login"
    result = await _next(hass, result, **LOGIN)
    assert result["step_id"] == "sites"
    result = await _next(hass, result, site_ids=[SITE])
    assert result["step_id"] == "remote_sensors"
    result = await _next(hass, result, **{f"Office ({OFFICE})": "sensor.office"})
    assert result["step_id"] == "smart_control"
    result = await _next(hass, result, smart_fan=True, enabled=False)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == USER
    assert entry.data == {
        "setup_method": "cloud_ws",
        "username": USER,
        "refresh_token": kumo.issued[-1],
        "site_ids": [SITE],
    }
    assert entry.options["connection_mode"] == "cloud_only"
    assert entry.options["remote_temp"] == {OFFICE: {"entity_id": "sensor.office"}}
    assert entry.options["fan_park_defaults"] == {"smart_fan": True, "enabled": False}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_account_without_units_skips_the_sensor_step(
    hass: HomeAssistant, kumo: FakeKumo
) -> None:
    kumo.units = {}
    result = await _next(hass, await _start(hass, "cloud_ws"), **LOGIN)
    result = await _next(hass, result, site_ids=[SITE])
    assert result["step_id"] == "smart_control"


@pytest.mark.parametrize(
    ("password", "down", "error"),
    [("wrong", False, "invalid_auth"), (PASSWORD, True, "cannot_connect")],
)
async def test_login_error_can_be_corrected(
    hass: HomeAssistant, kumo: FakeKumo, password: str, down: bool, error: str
) -> None:
    kumo.down = down
    result = await _start(hass, "cloud_ws")
    result = await _next(hass, result, username=USER, password=password)
    assert (result["step_id"], result["errors"]) == ("cloud_login", {"base": error})
    kumo.down = False
    assert (await _next(hass, result, **LOGIN))["step_id"] == "sites"


async def test_unexpected_login_error(hass: HomeAssistant, kumo: FakeKumo) -> None:
    result = await _start(hass, "cloud_ws")
    with patch(f"{PACKAGE}.config_flow.CloudRestClient.get_sites", side_effect=RuntimeError):
        result = await _next(hass, result, **LOGIN)
    assert result["errors"] == {"base": "unknown"}


async def test_account_can_only_be_added_once(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    await load_entry()
    result = await _next(hass, await _start(hass, "cloud_ws"), **LOGIN)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "already_configured")


async def test_account_in_other_capitals_is_the_same_account(
    hass: HomeAssistant, load_entry: LoadEntry
) -> None:
    await load_entry()
    result = await _next(
        hass, await _start(hass, "cloud_ws"), username=USER.upper(), password=PASSWORD
    )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "already_configured")


# --- local backup -------------------------------------------------------------------------


async def test_backup_setup(
    hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock, discovered: AsyncMock
) -> None:
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, backup=_backup(OFFICE, BEDROOM), cidrs=["192.0.2.0/24"])
    assert result["step_id"] == "confirm_addresses"
    assert "192.0.2.10" in result["description_placeholders"]["units"]
    assert LOCAL_PASSWORD not in str(result["description_placeholders"])

    bad = await _next(hass, result, **{OFFICE: "192.0.2.10", BEDROOM: "not an address"})
    assert bad["errors"] == {BEDROOM: "invalid_ip"}
    result = await _next(hass, bad, **{OFFICE: "192.0.2.10", BEDROOM: "192.0.2.11"})
    assert result["step_id"] == "cn105"
    result = await _next(hass, result, cn105_enabled=True, cn105_codes=["9", "3"])
    result = await _next(hass, result)
    result = await _next(hass, result, smart_fan=False, enabled=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == local_unique_id([BEDROOM, OFFICE])
    assert entry.data == {"setup_method": "local_backup"}
    assert entry.options["connection_mode"] == "local_only"
    assert entry.options["cidrs"] == ["192.0.2.0/24"]
    assert entry.options["cn105_codes"] == [3, 9]
    units = (await async_load_service(hass, entry.unique_id)).all()
    assert {s: u.address for s, u in units.items()} == {
        OFFICE: "192.0.2.10",
        BEDROOM: "192.0.2.11",
    }
    # Only the address that discovery checked counts as verified.
    assert units[OFFICE].verified_at is not None
    assert units[BEDROOM].verified_at is None


@pytest.mark.parametrize(
    ("user_input", "errors"),
    [
        ({"backup": "not json"}, {"base": "invalid_backup"}),
        ({"backup": _backup()}, {"base": "no_units"}),
        ({"backup": _backup(OFFICE), "cidrs": ["nonsense"]}, {"cidrs": "invalid_cidr"}),
        ({"backup": _backup(OFFICE), "cidrs": ["10.0.0.0/8"]}, {"cidrs": "invalid_cidr"}),
    ],
)
async def test_bad_backup_is_refused(
    hass: HomeAssistant, kumo: FakeKumo, user_input: dict[str, Any], errors: dict[str, str]
) -> None:
    result = await _next(hass, await _start(hass, "import_backup"), **user_input)
    assert (result["step_id"], result["errors"]) == ("import_backup", errors)


async def test_setup_continues_when_discovery_fails(
    hass: HomeAssistant, kumo: FakeKumo, discovered: AsyncMock
) -> None:
    discovered.side_effect = OSError
    result = await _next(hass, await _start(hass, "import_backup"), backup=_backup(OFFICE))
    assert result["step_id"] == "confirm_addresses"


# --- credentials from the cloud -----------------------------------------------------------


async def _fetch(hass: HomeAssistant) -> Any:
    result = await _next(hass, await _start(hass, "cloud_fetch"), **LOGIN)
    return await _next(hass, result, site_ids=[SITE])


async def test_cloud_fetch_setup(
    hass: HomeAssistant,
    kumo: FakeKumo,
    no_setup: AsyncMock,
    discovered: AsyncMock,
    fetched: AsyncMock,
) -> None:
    result = await _fetch(hass)
    assert result["step_id"] == "confirm_addresses"
    result = await _next(hass, result, **{OFFICE: "192.0.2.10"})
    result = await _next(hass, result, cn105_enabled=False)
    result = await _next(hass, result)
    result = await _next(hass, result, smart_fan=False, enabled=False)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["setup_method"] == "cloud_fetch"
    assert "password" not in result["data"]
    assert result["options"]["connection_mode"] == "auto"


async def test_missing_credentials_can_be_retried(
    hass: HomeAssistant, kumo: FakeKumo, discovered: AsyncMock, fetched: AsyncMock
) -> None:
    complete = fetched.return_value
    fetched.return_value = FetchResult(missing={OFFICE: "no_password"})
    result = await _fetch(hass)
    assert result["step_id"] == "fetch_result"
    assert result["description_placeholders"]["missing"] == f"{OFFICE} (no_password)"
    fetched.return_value = complete
    result = await _next(hass, result, action="retry")
    assert result["step_id"] == "confirm_addresses"


@pytest.mark.parametrize("error", [CloudError("down"), TimeoutError(), RuntimeError()])
async def test_failed_fetch_can_be_aborted(
    hass: HomeAssistant, kumo: FakeKumo, fetched: AsyncMock, error: Exception
) -> None:
    fetched.side_effect = error
    result = await _fetch(hass)
    assert result["errors"] == {"base": "credential_fetch_failed"}
    result = await _next(hass, result, action="abort")
    assert result["reason"] == "fetch_aborted"


async def test_setup_can_continue_without_credentials(
    hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock, fetched: AsyncMock
) -> None:
    fetched.return_value = FetchResult(missing={OFFICE: "no_password"})
    result = await _next(hass, await _fetch(hass), action="continue")
    assert result["step_id"] == "smart_control"
    result = await _next(hass, result, smart_fan=False, enabled=False)
    assert result["data"]["setup_method"] == "cloud_fetch"


# --- reauth and reconfigure ---------------------------------------------------------------


async def test_reauth(hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock) -> None:
    entry = _entry(hass, "cloud_ws", username=USER, refresh_token=jwt(), site_ids=[SITE])
    result = await entry.start_reauth_flow(hass)
    result = await _next(hass, result, password="wrong")
    assert result["errors"] == {"base": "invalid_auth"}
    result = await _next(hass, result, password=PASSWORD)
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data["refresh_token"] == kumo.issued[-1]
    assert "password" not in entry.data


async def test_reconfigure_adds_a_cloud_login(
    hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock
) -> None:
    entry = _entry(hass, "local_backup")
    hass.config_entries.async_update_entry(entry, unique_id="local:test")
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure_login"
    result = await _next(hass, result, username=USER, password="wrong")
    assert result["errors"] == {"base": "invalid_auth"}
    result = await _next(hass, result, **LOGIN)
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["username"] == USER
    assert entry.data["refresh_token"] == kumo.issued[-1]
    assert "password" not in entry.data


async def test_reconfigure_accepts_the_account_in_other_capitals(
    hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock
) -> None:
    entry = _entry(hass, "cloud_fetch", username=USER, refresh_token=jwt())
    result = await entry.start_reconfigure_flow(hass)
    result = await _next(hass, result, username=USER.upper(), password=PASSWORD)
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == USER  # the stored credentials are filed under it


async def test_reconfigure_refuses_another_account(
    hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock
) -> None:
    entry = _entry(hass, "cloud_fetch", username=USER, refresh_token=jwt())
    result = await entry.start_reconfigure_flow(hass)
    result = await _next(hass, result, username="other@example.com", password=PASSWORD)
    assert result["reason"] == "wrong_account"


async def test_reconfigure_imports_a_backup(
    hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock, discovered: AsyncMock
) -> None:
    """A cloud entry becomes local first, with the cloud as fallback."""
    entry = _entry(hass, "cloud_ws", username=USER, refresh_token=jwt(), site_ids=[SITE])
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure_import"
    result = await _next(hass, result, backup=_backup(OFFICE))
    result = await _next(hass, result, **{OFFICE: "192.0.2.10"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["setup_method"] == "cloud_fetch"
    assert entry.options["connection_mode"] == "auto"
    assert list((await async_load_service(hass, USER)).all()) == [OFFICE]


async def test_reconfigure_refuses_a_backup_already_in_use(
    hass: HomeAssistant, kumo: FakeKumo
) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=local_unique_id([OFFICE])).add_to_hass(hass)
    entry = _entry(hass, "cloud_ws", username=USER, refresh_token=jwt())
    result = await entry.start_reconfigure_flow(hass)
    result = await _next(hass, result, backup=_backup(OFFICE))
    assert result["reason"] == "already_configured"


# --- DHCP ---------------------------------------------------------------------------------


async def _dhcp(hass: HomeAssistant, mac: str) -> str:
    info = DhcpServiceInfo(ip="192.0.2.99", hostname="kumo", macaddress=mac.replace(":", ""))
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=info
    )
    assert result["type"] is FlowResultType.ABORT
    return str(result["reason"])


async def test_dhcp_updates_a_known_unit(hass: HomeAssistant, kumo: FakeKumo) -> None:
    _entry(hass, "local_backup")
    await async_save_units(hass, USER, [_unit(mac=MAC, address="192.0.2.10")])
    assert await _dhcp(hass, MAC) == "already_configured"
    unit = (await async_load_service(hass, USER)).get(OFFICE)
    assert unit is not None
    assert unit.address == "192.0.2.99"


async def test_dhcp_ignores_other_devices(hass: HomeAssistant, load_entry: LoadEntry) -> None:
    await load_entry()
    assert await _dhcp(hass, "aa:bb:cc:dd:ee:ff") == "not_kumo_device"


async def test_dhcp_reaches_a_running_entry(
    hass: HomeAssistant, adapters: dict[str, FakeAdapter]
) -> None:
    await async_save_units(hass, USER, [_unit(mac=MAC, address="192.0.2.10")])
    entry = _entry(hass, "local_backup")
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert await _dhcp(hass, MAC) == "already_configured"
    await hass.async_block_till_done()
    assert adapters[OFFICE].address == "192.0.2.99"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dhcp_skips_entries_without_that_unit(
    hass: HomeAssistant, kumo: FakeKumo, hass_storage: dict[str, Any]
) -> None:
    _entry(hass, "local_backup")
    await async_save_units(hass, USER, [_unit(mac="00:00:00:00:00:01")])
    MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="cloud", data={"setup_method": "cloud_ws"}
    ).add_to_hass(hass)
    other = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="other", data={"setup_method": "local_backup"}
    )
    other.add_to_hass(hass)
    key = storage_key("other")
    hass_storage[key] = {"version": 1, "key": key, "data": {"units": "broken", "version": 99}}
    assert await _dhcp(hass, MAC) == "not_kumo_device"


@pytest.mark.parametrize(("error", "logged"), [(CloudError("down"), False), (RuntimeError(), True)])
async def test_setup_continues_when_units_cannot_be_listed(
    hass: HomeAssistant,
    kumo: FakeKumo,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    logged: bool,
) -> None:
    result = await _next(hass, await _start(hass, "cloud_ws"), **LOGIN)
    with patch(f"{PACKAGE}.adapters.CloudInventory.async_list_units", side_effect=error):
        result = await _next(hass, result, site_ids=[SITE])
    assert result["step_id"] == "smart_control"
    assert ("Unexpected error listing the units" in caplog.text) is logged


async def test_unexpected_fetch_error_can_be_retried(
    hass: HomeAssistant, kumo: FakeKumo, fetched: AsyncMock
) -> None:
    fetched.side_effect = RuntimeError
    result = await _fetch(hass)
    assert result["step_id"] == "fetch_result"
    assert result["errors"] == {"base": "credential_fetch_failed"}


async def test_password_is_kept_without_a_refresh_token(
    hass: HomeAssistant, kumo: FakeKumo, no_setup: AsyncMock
) -> None:
    kumo.gives_refresh_token = False
    entry = _entry(hass, "cloud_ws", username=USER, password="old", site_ids=[SITE])
    result = await entry.start_reauth_flow(hass)
    result = await _next(hass, result, password=PASSWORD)
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == PASSWORD
    assert "refresh_token" not in entry.data


async def test_long_list_of_skipped_units_is_shortened(
    hass: HomeAssistant, discovered: AsyncMock
) -> None:
    backup = json.loads(_backup(OFFICE))
    backup["units"] += [{"serial": f"BAD{i}"} for i in range(12)]
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, backup=json.dumps(backup))
    skipped = result["description_placeholders"]["skipped"]
    assert skipped.count("BAD") == 10
    assert skipped.endswith("(+2)")


async def test_setup_can_continue_with_the_units_that_were_fetched(
    hass: HomeAssistant, kumo: FakeKumo, fetched: AsyncMock, discovered: AsyncMock
) -> None:
    fetched.return_value = FetchResult(units=[_unit()], missing={BEDROOM: "no_password"})
    result = await _next(hass, await _fetch(hass), action="continue")
    assert result["step_id"] == "confirm_addresses"
    assert OFFICE in result["description_placeholders"]["units"]


async def test_cn105_is_not_offered_without_usable_credentials(
    hass: HomeAssistant, kumo: FakeKumo, fetched: AsyncMock, discovered: AsyncMock
) -> None:
    broken = UnitCredentials(OFFICE, Secret("not base64!"), Secret("zz"))
    fetched.return_value = FetchResult(units=[broken])
    result = await _next(hass, await _fetch(hass))
    assert result["step_id"] == "remote_sensors"


async def test_setup_keeps_what_was_typed_after_an_error(
    hass: HomeAssistant, discovered: AsyncMock
) -> None:
    typed = {"backup": _backup(OFFICE, BEDROOM), "cidrs": ["nonsense"]}
    result = await _next(hass, await _start(hass, "import_backup"), **typed)
    assert result["errors"] == {"cidrs": "invalid_cidr"}
    assert suggested(result) == typed
    result = await _next(hass, result, backup=typed["backup"])
    result = await _next(hass, result, **{BEDROOM: "192.0.2.5O"})  # and the office cleared
    assert result["errors"] == {BEDROOM: "invalid_ip"}
    assert suggested(result) == {BEDROOM: "192.0.2.5O", OFFICE: None}
