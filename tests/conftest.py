"""Shared test setup."""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, PropertyMock, patch

# Home Assistant makes `httpx` an alias of `httpx2` when it is imported, and refuses
# if httpx was imported first. Load it before any test module, as at runtime.
import homeassistant  # noqa: F401
import httpx
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.kumo_comfort.const import DOMAIN
from custom_components.kumo_comfort.pykumo2.credentials.models import UnitCredentials
from custom_components.kumo_comfort.storage import async_save_units

from .kumo import PASSWORD, SITE, USER, FakeAdapter, FakeKumo, credentials, jwt

PACKAGE = "custom_components.kumo_comfort"
PASSWORDS = f"{PACKAGE}.pykumo2.cloud.socket.CloudSocketSession.request_adapter_status"

type LoadEntry = Callable[..., Awaitable[MockConfigEntry]]
type Setup = Callable[..., Awaitable[MockConfigEntry]]

ENTRY_ID = "entry"
SENSOR = "sensor.room"
DAY = 86401


@pytest.fixture
def kumo(enable_custom_integrations: None) -> Iterator[FakeKumo]:
    """The integration, talking to a fake Kumo Cloud; no real push socket is opened."""
    fake = FakeKumo()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    socket = f"{PACKAGE}.pykumo2.cloud.socket.CloudSocketSession"

    def set_listener(_session: Any, listener: Any) -> None:
        fake.listener = listener

    subscribed = PropertyMock(side_effect=lambda: frozenset(fake.units if fake.live else ()))
    with (
        patch(f"{PACKAGE}.hub.cloud_http_client", return_value=client),
        patch(f"{PACKAGE}.config_flow.cloud_http_client", return_value=client),
        patch(f"{socket}.acquire", AsyncMock()),
        patch(f"{socket}.release", AsyncMock()),
        patch(f"{socket}.set_listener", set_listener),
        patch(f"{socket}.subscribed", subscribed),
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
            entry_id=ENTRY_ID,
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


def report(hass: HomeAssistant, value: str = "19") -> None:
    hass.states.async_set(SENSOR, value, {"unit_of_measurement": "°C"}, force_update=True)


@pytest.fixture
async def setup(hass: HomeAssistant, adapters: dict[str, FakeAdapter]) -> Any:
    """Set up an entry; `local` lists the units with stored local credentials."""
    entries: list[MockConfigEntry] = []
    if hass.states.get(SENSOR) is None:
        report(hass)

    async def run(
        *local: str, method: str = "cloud_fetch", password: str = PASSWORD, **options: Any
    ) -> MockConfigEntry:
        if local:
            await async_save_units(hass, USER, [credentials(serial) for serial in local])
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=2,
            entry_id=ENTRY_ID,
            unique_id=USER,
            data={
                "setup_method": method,
                "username": USER,
                "password": password,
                "site_ids": [SITE],
            },
            options=options,
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entries.append(entry)
        return entry

    yield run
    for entry in entries:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


async def pass_time(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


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
