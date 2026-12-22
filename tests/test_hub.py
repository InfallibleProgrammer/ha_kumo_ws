"""The hub: which units it finds, and which background services it runs for them."""

from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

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
from .test_remove_unit import delete_device

SENSOR = "sensor.room"
ENTRY_ID = "entry"
GONE = "SERIAL-GONE"
DAY = 86401
PASSWORDS = f"{PACKAGE}.pykumo2.cloud.socket.CloudSocketSession.request_adapter_status"

type Setup = Callable[..., Awaitable[MockConfigEntry]]


def _report(hass: HomeAssistant, value: str = "19") -> None:
    hass.states.async_set(SENSOR, value, {"unit_of_measurement": "°C"}, force_update=True)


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
async def setup(hass: HomeAssistant, adapters: dict[str, FakeAdapter]) -> Any:
    """Set up an entry; `local` lists the units with stored local credentials."""
    entries: list[MockConfigEntry] = []
    if hass.states.get(SENSOR) is None:
        _report(hass)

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


def _sensor_for(*serials: str) -> dict[str, Any]:
    return {serial: {"entity_id": SENSOR} for serial in serials}


def _climate(hass: HomeAssistant, name: str) -> dict[str, Any]:
    state = hass.states.get(f"climate.{name}")
    assert state is not None
    return dict(state.attributes)


async def _pass(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


# --- which services run -------------------------------------------------------------------


async def test_cloud_units_are_steered_and_local_units_are_fed(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    await setup(OFFICE, remote_temp=_sensor_for(OFFICE, BEDROOM))
    # The adapter is told the sensor's temperature; a steered unit only shows it.
    assert adapters[OFFICE].sent[:2] == [{"tempSource": "api"}, {"roomTemp": 19.0}]
    assert set(adapters) == {OFFICE}
    assert _climate(hass, "bedroom")["current_temperature"] == 19


async def test_smart_control_uses_the_units_own_options_or_the_defaults(
    hass: HomeAssistant, setup: Setup
) -> None:
    await setup(fan_park={OFFICE: {"enabled": True}}, fan_park_defaults={"smart_fan": True})
    assert "dynamic" not in _climate(hass, "office")["fan_modes"]
    assert "dynamic" in _climate(hass, "bedroom")["fan_modes"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_cn105_is_read_only_when_enabled(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter], enabled: bool
) -> None:
    await setup(OFFICE, cn105_enabled=enabled)
    assert any("rawITPFrame" in body for body in adapters[OFFICE].requests) is enabled


async def test_nothing_is_sent_without_options(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter], kumo: FakeKumo
) -> None:
    await setup(OFFICE)
    assert adapters[OFFICE].sent == [] and kumo.commands == []
    assert _climate(hass, "bedroom")["current_temperature"] == 20
    assert "dynamic" not in _climate(hass, "bedroom")["fan_modes"]


@pytest.mark.parametrize("local", [(), (BEDROOM,)], ids=["steered", "fed"])
@pytest.mark.parametrize(("stale_after", "speed"), [(700, ["superPowerful"]), (100, [])])
async def test_smart_fan_trusts_the_sensor_as_long_as_the_unit_does(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    kumo: FakeKumo,
    local: tuple[str, ...],
    stale_after: int,
    speed: list[str],
) -> None:
    """The room is far too cold, but the sensor last reported 300 seconds ago."""
    await ParkRecords(hass, ENTRY_ID).async_set_smart_fan(BEDROOM, True)
    _report(hass, "11")
    freezer.tick(timedelta(seconds=300))
    await setup(
        *local,
        remote_temp={BEDROOM: {"entity_id": SENSOR, "stale_after": stale_after}},
        fan_park_defaults={"smart_fan": True},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    sent = adapters[BEDROOM].sent if local else [c["commands"] for c in kumo.commands]
    assert [c["fanSpeed"] for c in sent if "fanSpeed" in c] == speed


async def test_steered_unit_that_gains_credentials_is_fed_instead(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    kumo: FakeKumo,
) -> None:
    await setup(OFFICE, remote_temp=_sensor_for(BEDROOM))
    assert BEDROOM not in adapters

    kumo.crypto[BEDROOM] = CRYPTO
    with patch(PASSWORDS, AsyncMock(return_value={BEDROOM: LOCAL_PASSWORD})):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": hass.states.async_entity_ids("button")},
            blocking=True,
        )
    for _ in range(4):
        _report(hass)
        await _pass(hass, freezer, 61)
    assert {"tempSource": "api"} in adapters[BEDROOM].sent
    assert {"roomTemp": 19.0} in adapters[BEDROOM].sent


# --- leftovers from before a restart ------------------------------------------------------


async def test_records_of_unknown_units_are_dropped(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, setup: Setup, hass_storage: dict[str, Any]
) -> None:
    await ParkRecords(hass, ENTRY_ID).async_set(GONE, HvacMode.HEAT, 0)
    await SourceRecords(hass, ENTRY_ID).async_set(GONE, TempSource.RETURNAIR)
    steers = SteerRecords(hass, ENTRY_ID)
    steers.record(GONE)
    await steers.async_save()
    stores = [f"{DOMAIN}.{ENTRY_ID}.{name}" for name in ("fan_park", "temp_source", "steer")]
    assert all(GONE in hass_storage[key]["data"] for key in stores)

    await setup()
    await _pass(hass, freezer, 60)
    assert [hass_storage[key]["data"] for key in stores] == [{}, {}, {}]


async def test_setpoint_is_restored_once_steering_is_turned_off(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    records = SteerRecords(hass, ENTRY_ID)
    record = records.record(BEDROOM)
    record.targets["heat"], record.written["heat"] = 19.0, 21.0
    await records.async_save()

    entry = await setup()
    await _reload(hass, entry)  # once, not at every start
    assert [(c["deviceSerial"], c["commands"]) for c in kumo.commands] == [
        (BEDROOM, {"operationMode": "heat", "spHeat": 19})
    ]


async def test_temperature_source_is_restored_once_feeding_is_turned_off(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    await SourceRecords(hass, ENTRY_ID).async_set(OFFICE, TempSource.RETURNAIR)
    with patch.dict(FakeAdapter.DEFAULTS, {"tempSource": "api"}):
        entry = await setup(OFFICE)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert adapters[OFFICE].sent == [{"tempSource": "returnair"}]
        await _reload(hass, entry)
    assert adapters[OFFICE].sent == []  # a new connection, and nothing left to restore


async def test_parked_unit_resumes_once_auto_off_is_turned_off(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo
) -> None:
    kumo.adapter |= {"power": 0, "operationMode": "off"}
    await ParkRecords(hass, ENTRY_ID).async_set(BEDROOM, HvacMode.HEAT, 0)
    entry = await setup()
    await _reload(hass, entry)
    assert [(c["deviceSerial"], c["commands"]["operationMode"]) for c in kumo.commands] == [
        (BEDROOM, "heat")
    ]


# --- stopping -----------------------------------------------------------------------------


async def test_unload_hands_the_units_back(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    entry = await setup(
        OFFICE, remote_temp=_sensor_for(OFFICE), fan_park_defaults={"smart_fan": True}
    )
    sent = adapters[OFFICE].sent
    sent.clear()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert sent == [{"tempSource": "returnair"}]
    _report(hass)
    await _pass(hass, freezer, 3600)
    assert sent == [{"tempSource": "returnair"}]


async def test_smart_control_stops_first_and_coordinators_last(
    hass: HomeAssistant, setup: Setup
) -> None:
    """Smart control must not react to the restores, which need a working coordinator.

    This looks inside the integration: the wrong order only shows in rare timing.
    """
    entry = await setup(
        OFFICE,
        remote_temp=_sensor_for(OFFICE, BEDROOM),
        fan_park_defaults={"enabled": True},
        cn105_enabled=True,
    )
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


# --- the device list ----------------------------------------------------------------------


def _device(hass: HomeAssistant, serial: str) -> dr.DeviceEntry:
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, serial), ENTRY_ID)
    assert device is not None
    return device


async def test_units_are_remembered_for_a_start_without_the_cloud(
    hass: HomeAssistant, setup: Setup, kumo: FakeKumo, hass_ws_client: Any
) -> None:
    kumo.models[OFFICE] = "MSZ-1"
    entry = await setup(OFFICE)
    # Whatever the registry holds is replaced by what the integration remembers.
    dr.async_get(hass).async_update_device(_device(hass, OFFICE).id, name="?", model="?")

    kumo.down = True
    await _reload(hass, entry)
    assert (_device(hass, OFFICE).name, _device(hass, OFFICE).model) == ("Office", "MSZ-1")
    assert hass.states.get("climate.bedroom") is not None
    # An outage says nothing about which units are still in the account.
    assert not await delete_device(hass, hass_ws_client, _device(hass, BEDROOM))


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
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, setup: Setup, kumo: FakeKumo
) -> None:
    del kumo.units[BEDROOM]
    await setup(fan_park_defaults={"smart_fan": True})
    assert hass.states.get("climate.bedroom") is None

    kumo.units = {OFFICE: "Study", BEDROOM: "Bedroom"}
    kumo.models[OFFICE] = "MSZ-2"
    await _pass(hass, freezer, DAY)
    assert (_device(hass, OFFICE).name, _device(hass, OFFICE).model) == ("Study", "MSZ-2")
    assert "dynamic" in _climate(hass, "bedroom")["fan_modes"]


async def test_rejected_login_during_refresh_raises_a_repair(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, setup: Setup
) -> None:
    await setup(OFFICE)
    issue = (DOMAIN, f"cloud_auth_failed_{ENTRY_ID}")
    zones = f"{PACKAGE}.adapters.CloudInventory.async_zones"
    with patch(zones, AsyncMock(side_effect=AuthenticationError("no"))):
        await _pass(hass, freezer, DAY)
    assert ir.async_get(hass).async_get_issue(*issue)
    await _pass(hass, freezer, DAY)
    assert not ir.async_get(hass).async_get_issue(*issue)
