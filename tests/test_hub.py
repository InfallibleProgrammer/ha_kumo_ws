"""The hub: which units it finds, and which background services it runs for them."""

from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.cn105_task import Cn105Poller
from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.pykumo2.credentials.models import UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode, TempSource
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError
from custom_components.ha_kumo_ws.remote_steer import SetpointSteerer, SteerRecords
from custom_components.ha_kumo_ws.remote_temp import RemoteTempFeeder, SourceRecords
from custom_components.ha_kumo_ws.smart_control import ParkRecords, SmartController
from custom_components.ha_kumo_ws.storage import async_save_units

from .conftest import PACKAGE
from .kumo import BEDROOM, OFFICE, PASSWORD, SITE, USER, FakeAdapter, FakeKumo, credentials

SENSOR = "sensor.room"
ENTRY_ID = "entry"
GONE = "SERIAL-GONE"

type Setup = Callable[..., Awaitable[MockConfigEntry]]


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
        patch(
            f"{PACKAGE}.pykumo2.cloud.socket.CloudSocketSession.request_adapter_status",
            AsyncMock(return_value={}),
        ),
    ):
        yield made


@pytest.fixture
async def setup(hass: HomeAssistant, adapters: dict[str, FakeAdapter]) -> Any:
    """Set up an entry; `local` lists the units with stored local credentials."""
    entries: list[MockConfigEntry] = []
    hass.states.async_set(SENSOR, "19", {"unit_of_measurement": "°C"})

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


def _services(entry: MockConfigEntry) -> Any:
    """What runs the feeders, steerers, controllers and pollers."""
    return entry.runtime_data.services


def _sensor_for(*serials: str) -> dict[str, Any]:
    return {serial: {"entity_id": SENSOR} for serial in serials}


# --- which services run -------------------------------------------------------------------


async def test_cloud_units_are_steered_and_local_units_are_fed(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    entry = await setup(
        OFFICE,
        remote_temp=_sensor_for(OFFICE, BEDROOM),
        fan_park={OFFICE: {"enabled": True}},
        fan_park_defaults={"smart_fan": True},
        cn105_enabled=True,
    )
    services = _services(entry)
    assert set(services.feeders) == {OFFICE}
    assert set(services.steerers) == {BEDROOM}
    assert adapters[OFFICE].sent[:2] == [{"tempSource": "api"}, {"roomTemp": 19.0}]
    # The unit's own options, or else the defaults for all units.
    assert services.controllers[OFFICE].options.auto_off
    assert not services.controllers[OFFICE].options.smart_fan
    assert services.controllers[BEDROOM].options.smart_fan
    # Only a unit with a mapped sensor offers the other temperature sources.
    assert services.remote_temp_mapping(OFFICE) == {"entity_id": SENSOR}
    assert set(services.cn105_pollers) == {OFFICE, BEDROOM}


async def test_nothing_runs_without_options(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    services = _services(await setup(OFFICE))
    assert not services.feeders and not services.steerers
    assert not services.controllers and not services.cn105_pollers
    assert services.remote_temp_mapping(OFFICE) == {}
    assert adapters[OFFICE].sent == []


async def test_stale_limit_and_targets_come_from_the_running_service(
    hass: HomeAssistant, setup: Setup
) -> None:
    entry = await setup(
        OFFICE,
        remote_temp={
            OFFICE: {"entity_id": SENSOR, "stale_after": 700},
            BEDROOM: {"entity_id": SENSOR, "stale_after": 800},
        },
    )
    services = _services(entry)
    assert services.remote_stale_after(OFFICE) == services.feeders[OFFICE].stale_after == 700
    assert services.remote_stale_after(BEDROOM) == services.steerers[BEDROOM].stale_after == 800
    state = entry.runtime_data.coordinators[OFFICE].data
    assert services.targets(OFFICE, state) == (21, 25)
    services.steer_records.record(BEDROOM).targets.update(heat=18.0, cool=None)
    assert services.targets(BEDROOM, state) == (18.0, 25)


async def test_steered_unit_that_gains_credentials_is_fed_instead(
    hass: HomeAssistant, setup: Setup
) -> None:
    entry = await setup(OFFICE, remote_temp=_sensor_for(BEDROOM))
    services = _services(entry)
    steerer = services.steerers[BEDROOM]
    with patch.object(steerer, "async_stop", wraps=steerer.async_stop) as stop:
        await entry.runtime_data.credentials.async_merge([credentials(BEDROOM)], verified=True)
        await hass.async_block_till_done()
    stop.assert_awaited_once()
    assert not services.steerers and set(services.feeders) == {BEDROOM}


# --- leftovers from before a restart ------------------------------------------------------


async def test_records_of_unknown_units_are_dropped(hass: HomeAssistant, setup: Setup) -> None:
    parks, sources = ParkRecords(hass, ENTRY_ID), SourceRecords(hass, ENTRY_ID)
    steers = SteerRecords(hass, ENTRY_ID)
    await parks.async_set(GONE, HvacMode.HEAT, 0)
    await sources.async_set(GONE, TempSource.RETURNAIR)
    steers.record(GONE)
    await steers.async_save()

    services = _services(await setup())
    for records in (services.park_records, services.source_records, services.steer_records):
        assert records.serials() == set()


async def test_setpoint_is_restored_once_steering_is_turned_off(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    records = SteerRecords(hass, ENTRY_ID)
    record = records.record(BEDROOM)
    record.targets["heat"], record.written["heat"] = 19.0, 21.0
    await records.async_save()

    services = _services(await setup())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [c["commands"] for c in kumo.commands if c["deviceSerial"] == BEDROOM] == [
        {"operationMode": "heat", "spHeat": 19}
    ]
    assert not services.steer_records.pending(BEDROOM)


async def test_temperature_source_is_restored_once_feeding_is_turned_off(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    await SourceRecords(hass, ENTRY_ID).async_set(OFFICE, TempSource.RETURNAIR)
    with patch.dict(FakeAdapter.DEFAULTS, {"tempSource": "api"}):
        services = _services(await setup(OFFICE))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert adapters[OFFICE].sent == [{"tempSource": "returnair"}]
    assert not services.source_records.pending(OFFICE)


async def test_parked_unit_resumes_once_auto_off_is_turned_off(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    kumo.adapter |= {"power": 0, "operationMode": "off"}
    await ParkRecords(hass, ENTRY_ID).async_set(BEDROOM, HvacMode.HEAT, 0)
    services = _services(await setup())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [c["deviceSerial"] for c in kumo.commands] == [BEDROOM]
    assert kumo.commands[0]["commands"]["operationMode"] == "heat"
    assert services.park_records.get(BEDROOM) is None


# --- stopping -----------------------------------------------------------------------------


async def test_stop_order(hass: HomeAssistant, setup: Setup) -> None:
    """Restores run while the coordinators still work, and smart control can't react to them."""
    entry = await setup(
        OFFICE,
        remote_temp=_sensor_for(OFFICE, BEDROOM),
        fan_park_defaults={"enabled": True},
        cn105_enabled=True,
    )
    services = _services(entry)
    stopped: list[str] = []

    def record(cls: type, method: str) -> Any:
        real = getattr(cls, method)

        async def stop(self: Any) -> None:
            stopped.append(cls.__name__)
            await real(self)

        return patch.object(cls, method, stop)

    with (
        record(SmartController, "async_stop"),
        record(SetpointSteerer, "async_stop"),
        record(Cn105Poller, "async_stop"),
        record(RemoteTempFeeder, "async_stop"),
        record(KumoDeviceCoordinator, "async_shutdown"),
    ):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert list(dict.fromkeys(stopped)) == [
        "SmartController",
        "SetpointSteerer",
        "Cn105Poller",
        "RemoteTempFeeder",
        "KumoDeviceCoordinator",
    ]
    assert not services.controllers and not services.steerers
    assert not services.feeders and not services.cn105_pollers


# --- the device list ----------------------------------------------------------------------


def _device(hass: HomeAssistant, serial: str) -> dr.DeviceEntry:
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, serial), ENTRY_ID)
    assert device is not None
    return device


async def test_units_are_remembered_for_a_start_without_the_cloud(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    kumo.models[OFFICE] = "MSZ-1"
    entry = await setup(OFFICE)
    assert _device(hass, OFFICE).model == "MSZ-1"

    kumo.down = True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    devices = entry.runtime_data.devices
    assert {s: (d.name, d.model, d.site_id) for s, d in devices.items()} == {
        OFFICE: ("Office", "MSZ-1", SITE),
        BEDROOM: ("Bedroom", None, SITE),
    }
    # An outage says nothing about which units are still in the account.
    assert not entry.runtime_data.can_remove_unit(BEDROOM)


async def test_cloud_outage_without_stored_units_retries(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    kumo.down = True
    assert (await setup()).state is ConfigEntryState.SETUP_RETRY


async def test_rejected_login_asks_to_sign_in_only_if_a_unit_needs_the_cloud(
    hass: HomeAssistant, setup: Setup
) -> None:
    entry = await setup(password="wrong")
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert [flow["context"]["source"] for flow in hass.config_entries.flow.async_progress()] == [
        "reauth"
    ]


async def test_daily_refresh_adds_and_renames_units(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    del kumo.units[BEDROOM]
    entry = await setup(fan_park_defaults={"enabled": True})
    hub = entry.runtime_data
    assert set(hub.devices) == {OFFICE}

    kumo.units = {OFFICE: "Study", BEDROOM: "Bedroom"}
    kumo.models[OFFICE] = "MSZ-2"
    await hub.async_refresh_inventory()
    await hass.async_block_till_done()
    assert (_device(hass, OFFICE).name, _device(hass, OFFICE).model) == ("Study", "MSZ-2")
    assert hass.states.get("climate.bedroom") is not None
    assert set(_services(entry).controllers) == {OFFICE, BEDROOM}


async def test_rejected_login_during_refresh_raises_a_repair(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    hub = (await setup(OFFICE)).runtime_data
    issue = (DOMAIN, f"cloud_auth_failed_{ENTRY_ID}")
    zones = f"{PACKAGE}.adapters.CloudInventory.async_zones"
    with patch(zones, AsyncMock(side_effect=AuthenticationError("no"))):
        await hub.async_refresh_inventory()
    assert ir.async_get(hass).async_get_issue(*issue)
    await hub.async_refresh_inventory()
    assert not ir.async_get(hass).async_get_issue(*issue)
