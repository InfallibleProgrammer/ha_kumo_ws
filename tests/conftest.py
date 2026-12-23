"""Shared test setup."""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

# Home Assistant makes `httpx` an alias of `httpx2` when it is imported, and refuses
# if httpx was imported first. Load it before any test module, as at runtime.
import homeassistant  # noqa: F401
import httpx
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.credentials.models import UnitCredentials

from .kumo import SITE, USER, FakeAdapter, FakeKumo, jwt

PACKAGE = "custom_components.ha_kumo_ws"
PASSWORDS = f"{PACKAGE}.pykumo2.cloud.socket.CloudSocketSession.request_adapter_status"

type LoadEntry = Callable[..., Awaitable[MockConfigEntry]]


@pytest.fixture
def kumo(enable_custom_integrations: None) -> Iterator[FakeKumo]:
    """The integration, talking to a fake Kumo Cloud; the push socket never connects."""
    fake = FakeKumo()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    socket = f"{PACKAGE}.pykumo2.cloud.socket.CloudSocketSession"
    with (
        patch(f"{PACKAGE}.hub.cloud_http_client", return_value=client),
        patch(f"{PACKAGE}.config_flow.cloud_http_client", return_value=client),
        patch(f"{socket}.acquire", AsyncMock()),
        patch(f"{socket}.release", AsyncMock()),
    ):
        yield fake


@pytest.fixture
def adapters(kumo: FakeKumo) -> Iterator[dict[str, FakeAdapter]]:
    """The local adapters the hub connected to, by serial."""
    made: dict[str, FakeAdapter] = {}

    def connect(address: str, creds: UnitCredentials) -> FakeAdapter:
        made[creds.serial] = FakeAdapter(address, creds)
        return made[creds.serial]

    with (
        patch(f"{PACKAGE}.hub._local_client", connect),
        patch(f"{PACKAGE}.hub.SignedProber.probe", AsyncMock(return_value=True)),
        patch(f"{PACKAGE}.adapters.discovery.fingerprint_scan", AsyncMock(return_value=[])),
        patch(PASSWORDS, AsyncMock(return_value={})),
    ):
        yield made


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """An entry that is not set up, for tests that run one controller."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def load_entry(hass: HomeAssistant, kumo: FakeKumo) -> AsyncIterator[LoadEntry]:
    """Set up a cloud entry with the given options."""
    entries: list[MockConfigEntry] = []

    async def load(**options: Any) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=2,
            unique_id=USER,
            data={
                "setup_method": "cloud_ws",
                "username": USER,
                "refresh_token": jwt(),
                "site_ids": [SITE],
            },
            options=options,
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entries.append(entry)
        return entry

    yield load
    for entry in entries:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


def suggested(result: Any) -> dict[str, Any]:
    """What a form's fields are filled in with; a section is a dict of its own fields."""

    def filled(schema: Any) -> dict[str, Any]:
        return {
            str(marker): filled(field.schema)
            if isinstance(field, section)
            else (marker.description or {}).get("suggested_value")
            for marker, field in schema.schema.items()
        }

    return filled(result["data_schema"])
