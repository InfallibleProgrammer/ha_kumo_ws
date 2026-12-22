"""Deleting units that left the Kumo account, and what diagnostics reveal."""

import base64
import json
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.diagnostics import async_get_config_entry_diagnostics
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState

PACKAGE = "custom_components.ha_kumo_ws"
SITE = "site-1234"
OFFICE, BEDROOM = "SERIAL-OFFICE", "SERIAL-BEDROOM"


def _jwt(lifetime: float) -> str:
    def part(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'exp': time.time() + lifetime})}.sig"


class FakeKumo:
    """Kumo Cloud with one site; `units` maps serial to name."""

    def __init__(self) -> None:
        self.units = {OFFICE: "Office", BEDROOM: "Bedroom"}
        self.down = False
        self.commands: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v3/refresh":
            return httpx.Response(200, json={"access": _jwt(1200), "refresh": _jwt(86400)})
        if self.down:
            return httpx.Response(503)
        if path == "/v3/sites/":
            return httpx.Response(200, json=[{"id": SITE, "name": "Home"}])
        if path == f"/v3/sites/{SITE}/zones":
            return httpx.Response(200, json=[self._zone(s, n) for s, n in self.units.items()])
        if path == "/v3/devices/send-command":
            self.commands.append(json.loads(request.content))
        return httpx.Response(200, json={})

    @staticmethod
    def _zone(serial: str, name: str) -> dict[str, Any]:
        adapter = {
            "deviceSerial": serial,
            "connected": True,
            "power": 1,
            "operationMode": "heat",
            "roomTemp": 20,
            "spHeat": 21,
            "spCool": 25,
        }
        return {"name": name, "adapter": adapter}


@pytest.fixture(autouse=True)
def _custom_integration(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from custom_components."""


@pytest.fixture
def kumo() -> Iterator[FakeKumo]:
    fake = FakeKumo()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    socket = f"{PACKAGE}.pykumo2.cloud.socket.CloudSocketSession"
    with (
        patch(f"{PACKAGE}.hub.cloud_http_client", return_value=client),
        patch(f"{socket}.acquire", AsyncMock()),
        patch(f"{socket}.release", AsyncMock()),
    ):
        yield fake


@pytest.fixture
async def entry(hass: HomeAssistant, kumo: FakeKumo) -> MockConfigEntry:
    """A loaded cloud entry; a room sensor steers the bedroom, which also has smart control."""
    hass.states.async_set("sensor.bedroom", "19", {"unit_of_measurement": "°C"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="user@example.com",
        data={
            "setup_method": "cloud_ws",
            "username": "user@example.com",
            "refresh_token": _jwt(86400),
            "site_ids": [SITE],
        },
        options={
            "remote_temp": {BEDROOM: {"entity_id": "sensor.bedroom"}},
            "fan_park": {BEDROOM: {"enabled": True}},
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _device(hass: HomeAssistant, entry: MockConfigEntry, identifier: str) -> dr.DeviceEntry | None:
    return dr.async_get(hass).async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)


async def _delete(hass: HomeAssistant, hass_ws_client: Any, device: dr.DeviceEntry | None) -> bool:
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
        assert not await _delete(hass, hass_ws_client, _device(hass, entry, identifier))
        assert _device(hass, entry, identifier) is not None
    assert BEDROOM in entry.runtime_data.coordinators


async def test_unit_that_left_the_account_can_be_deleted(
    hass: HomeAssistant, entry: MockConfigEntry, kumo: FakeKumo, hass_ws_client: Any
) -> None:
    hub = entry.runtime_data
    assert BEDROOM in hub.steerers and BEDROOM in hub.controllers
    del kumo.units[BEDROOM]
    await hub.async_refresh_inventory()
    kumo.commands.clear()

    assert await _delete(hass, hass_ws_client, _device(hass, entry, BEDROOM))

    assert _device(hass, entry, BEDROOM) is None
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert not [e for e in entities if BEDROOM in e.unique_id]
    for owned in (hub.devices, hub.links, hub.coordinators, hub.steerers, hub.controllers):
        assert BEDROOM not in owned
    assert hub.steer_records.get(BEDROOM) is None
    assert kumo.commands == []  # nothing is sent to a unit that is gone

    # The other unit keeps running.
    assert OFFICE in hub.coordinators
    assert hass.states.get("climate.office").state == "heat"


async def test_deleted_unit_comes_back_when_listed_again(
    hass: HomeAssistant, entry: MockConfigEntry, kumo: FakeKumo, hass_ws_client: Any
) -> None:
    hub = entry.runtime_data
    name = kumo.units.pop(BEDROOM)
    await hub.async_refresh_inventory()
    assert await _delete(hass, hass_ws_client, _device(hass, entry, BEDROOM))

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
    assert not await _delete(hass, hass_ws_client, _device(hass, entry, BEDROOM))


async def test_unit_that_answers_locally_cannot_be_deleted(
    hass: HomeAssistant, entry: MockConfigEntry, kumo: FakeKumo, hass_ws_client: Any
) -> None:
    hub = entry.runtime_data
    del kumo.units[BEDROOM]
    await hub.async_refresh_inventory()
    with patch.object(hub.links[BEDROOM], "_state", LinkState.LOCAL_OK):
        assert not await _delete(hass, hass_ws_client, _device(hass, entry, BEDROOM))


async def test_diagnostics_hide_identifiers_and_keep_call_counts(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics, default=str)
    for private in (SITE, OFFICE, BEDROOM, "sensor.bedroom", entry.data["refresh_token"]):
        assert private not in text
    assert diagnostics["cloud"]["calls_last_hour"]["refresh"] == 1
