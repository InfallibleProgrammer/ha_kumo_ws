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
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN

from .kumo import SITE, USER, FakeKumo, jwt

PACKAGE = "custom_components.ha_kumo_ws"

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
