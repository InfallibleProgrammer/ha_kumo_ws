"""Finding units: the account's list, the local network, and stored credentials."""

import dataclasses
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_kumo_ws.adapters import (
    CloudInventory,
    SignedProber,
    async_default_cidrs,
    async_discover_addresses,
)
from custom_components.ha_kumo_ws.cloud_client import cloud_http_client
from custom_components.ha_kumo_ws.pykumo2.errors import CloudError

from .conftest import PACKAGE, LoadEntry
from .kumo import BEDROOM, OFFICE, FakeKumo, credentials

DISCOVERY = f"{PACKAGE}.adapters.discovery"


class Rest:
    """Two sites; the second has a zone without an adapter."""

    async def get_sites(self) -> list[dict[str, Any]]:
        return [{"id": "a"}, {"id": "b"}, {"name": "no id"}]

    async def get_zones(self, site_id: str) -> list[dict[str, Any]]:
        zone = {"name": site_id, "adapter": {"deviceSerial": f"S-{site_id}", "macAddress": "m"}}
        return [zone] if site_id == "a" else [zone, {"name": "empty"}, {"adapter": None}]


@pytest.mark.parametrize(("sites", "serials"), [([], ["S-a", "S-b"]), (["b"], ["S-b"])])
async def test_units_come_from_the_chosen_sites(sites: list[str], serials: list[str]) -> None:
    units = await CloudInventory(Rest(), sites).async_list_units()  # type: ignore[arg-type]
    assert [(unit.serial, unit.mac) for unit in units] == [(serial, "m") for serial in serials]


async def test_unit_without_details_is_still_added(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    details = f"{PACKAGE}.pykumo2.cloud.rest.CloudRestClient.get_device"
    with patch(details, AsyncMock(side_effect=CloudError("no"))):
        await load_entry()
    assert hass.states.get("climate.office") is not None


async def test_scanned_networks_come_from_the_enabled_adapters(hass: HomeAssistant) -> None:
    def adapter(enabled: bool, *ipv4: tuple[str, int]) -> dict[str, Any]:
        addresses = [{"address": ip, "network_prefix": prefix} for ip, prefix in ipv4]
        return {"enabled": enabled, "ipv4": addresses}

    found = [
        adapter(True, ("192.0.2.5", 24), ("192.0.2.6", 24), ("127.0.0.1", 8)),
        adapter(True, ("10.1.2.3", 8), ("169.254.1.1", 16)),  # a large network is cut down
        adapter(True, ("198.51.100.130", 25)),
        adapter(False, ("203.0.113.1", 24)),
    ]
    with patch(f"{PACKAGE}.adapters.network.async_get_adapters", AsyncMock(return_value=found)):
        cidrs = await async_default_cidrs(hass)
    assert cidrs == ["192.0.2.0/24", "10.1.2.0/24", "198.51.100.128/25"]


@pytest.mark.parametrize("scan_works", [True, False])
async def test_known_addresses_are_tried_before_a_scan(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, scan_works: bool
) -> None:
    units = {
        OFFICE: credentials(OFFICE, "192.0.2.10"),
        BEDROOM: credentials(BEDROOM, "192.0.2.11"),
    }
    scan = AsyncMock(return_value=["192.0.2.10", "192.0.2.12"])
    if not scan_works:
        scan.side_effect = OSError("no network")
    match = AsyncMock(return_value={BEDROOM: "192.0.2.12"})
    with (
        patch(f"{DISCOVERY}.signed_probe", AsyncMock(side_effect=lambda ip, _: ip[-1] == "0")),
        patch(f"{DISCOVERY}.fingerprint_scan", scan),
        patch(f"{DISCOVERY}.match_units", match),
    ):
        found = await async_discover_addresses(hass, units, ["192.0.2.0/24"])
    if scan_works:
        assert found == {OFFICE: "192.0.2.10", BEDROOM: "192.0.2.12"}
        # The office's address is taken, so only the other one is checked.
        match.assert_awaited_once_with(["192.0.2.12"], {BEDROOM: units[BEDROOM]})
    else:
        assert found == {OFFICE: "192.0.2.10"}
        assert "Unit discovery failed" in caplog.text


async def test_credentials_without_an_address_are_not_tried() -> None:
    unit = credentials(OFFICE)
    with patch(f"{DISCOVERY}.signed_probe", AsyncMock(return_value=True)) as probe:
        assert not await SignedProber().probe(dataclasses.replace(unit, address=""))
        probe.assert_not_awaited()
        assert await SignedProber().probe(unit)


async def test_cloud_client_is_shared(hass: HomeAssistant) -> None:
    assert cloud_http_client(hass) is cloud_http_client(hass)
