"""Polling, pushes and commands of one unit, seen through its entities."""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

from custom_components.kumo_comfort.const import DOMAIN
from custom_components.kumo_comfort.pykumo2.cloud.transport import CloudTransport
from custom_components.kumo_comfort.pykumo2.errors import (
    CloudError,
    LocalAuthError,
    LocalTimeoutError,
)

from .conftest import ENTRY_ID, PACKAGE, LoadEntry, Setup, pass_time
from .kumo import BEDROOM, OFFICE, FakeAdapter, FakeKumo

LOCAL_ONLY: dict[str, Any] = {"connection_mode": "local_only"}


def _office(hass: HomeAssistant) -> tuple[str, Any]:
    state = hass.states.get("climate.office")
    assert state is not None
    return state.state, state.attributes.get("temperature")


async def _heat_to(hass: HomeAssistant, temperature: float) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.office", "temperature": temperature},
        blocking=True,
    )


async def _polls(hass: HomeAssistant, freezer: FrozenDateTimeFactory, count: int) -> None:
    for _ in range(count):
        await pass_time(hass, freezer, 61)


async def test_local_only_unit_is_unavailable_until_it_answers(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    await setup(OFFICE, BEDROOM, **LOCAL_ONLY)
    adapters[OFFICE].error = LocalTimeoutError("no answer")
    await _polls(hass, freezer, 4)
    assert _office(hass)[0] == "unavailable"
    bedroom = hass.states.get("climate.bedroom")
    assert bedroom is not None
    assert bedroom.state == "heat"

    adapters[OFFICE].error = None
    await _polls(hass, freezer, 4)
    assert _office(hass)[0] == "heat"


async def test_refused_credentials_raise_a_repair_until_they_work(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    await setup(OFFICE, BEDROOM, **LOCAL_ONLY)
    issues = ir.async_get(hass)
    issue = (DOMAIN, f"local_auth_stale_{OFFICE}")
    adapters[OFFICE].error = LocalAuthError("no")
    await _polls(hass, freezer, 4)
    assert issues.async_get_issue(*issue)
    adapters[OFFICE].error = None
    await _polls(hass, freezer, 4)
    assert not issues.async_get_issue(*issue)


async def test_lost_adapter_is_found_at_its_new_address(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    discovery = f"{PACKAGE}.adapters.discovery"
    with (
        patch(f"{discovery}.fingerprint_scan", AsyncMock(return_value=["192.0.2.99"])) as scan,
        patch(f"{discovery}.match_units", AsyncMock(return_value={OFFICE: "192.0.2.99"})),
    ):
        await setup(OFFICE, cidrs=["192.0.2.0/24"])
        adapters[OFFICE].error = LocalTimeoutError("no answer")
        await _polls(hass, freezer, 4)
    assert scan.await_args is not None
    assert scan.await_args.args == (["192.0.2.0/24"],)
    assert adapters[OFFICE].address == "192.0.2.99"


async def test_fixed_address_is_used(
    hass: HomeAssistant, setup: Setup, adapters: dict[str, FakeAdapter]
) -> None:
    overrides = {OFFICE: "192.0.2.50", BEDROOM: "", "SERIAL-GONE": "192.0.2.51"}
    await setup(OFFICE, BEDROOM, ip_overrides=overrides)
    assert {serial: adapter.address for serial, adapter in adapters.items()} == {
        OFFICE: "192.0.2.50",
        BEDROOM: "192.0.2.10",
    }


async def test_firmware_version_is_shown_on_the_device(
    hass: HomeAssistant, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    await load_entry()

    def version() -> str | None:
        device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, OFFICE), ENTRY_ID)
        assert device is not None
        return device.sw_version

    for firmware in ("2.0.1", "2.0.2"):
        kumo.push(OFFICE, "adapter_update", firmwareVersion=firmware)
        assert version() == firmware
    kumo.push("SERIAL-GONE", "adapter_update", firmwareVersion="9")  # not ours; ignored
    assert version() == "2.0.2"


async def test_failed_status_request_is_only_logged(
    hass: HomeAssistant, load_entry: LoadEntry, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await load_entry()
    coordinator = entry.runtime_data.coordinators[OFFICE]
    caplog.set_level("DEBUG")
    with patch.object(CloudTransport, "async_request_status", side_effect=CloudError("no")):
        await coordinator.async_request_status()
    assert "failed: CloudError" in caplog.text


async def test_change_the_unit_never_takes_is_undone(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, load_entry: LoadEntry, kumo: FakeKumo
) -> None:
    await load_entry()
    await _heat_to(hass, 23)
    kumo.push(OFFICE, spHeat=21)
    assert _office(hass) == ("heat", 23)  # may be an older report
    await pass_time(hass, freezer, 11)
    assert _office(hass) == ("heat", 21)


@pytest.mark.parametrize(
    ("statuses", "shown"),
    [
        pytest.param((0, 1, 0), "off", id="old status in between"),
        pytest.param((0, 1), "heat", id="turned on at the unit"),
    ],
)
async def test_last_status_counts_after_turning_off(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    kumo: FakeKumo,
    statuses: tuple[int, ...],
    shown: str,
) -> None:
    await setup()
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.office"}, blocking=True
    )
    for power in statuses:
        kumo.push(OFFICE, power=power, operationMode="heat" if power else "off")
        await hass.async_block_till_done()
        assert _office(hass)[0] == "off"
    await pass_time(hass, freezer, 11)
    assert _office(hass)[0] == shown


async def test_local_change_the_unit_never_takes_is_undone(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    await setup(OFFICE)
    with patch.object(adapters[OFFICE], "send", AsyncMock(return_value={"r": {}})):
        await _heat_to(hass, 23)
    assert _office(hass) == ("heat", 23)
    await pass_time(hass, freezer, 9)
    await _polls(hass, freezer, 2)
    assert _office(hass) == ("heat", 21)


async def test_change_is_undone_after_an_unexpected_error(
    hass: HomeAssistant,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await setup(OFFICE)
    adapters[OFFICE].error = RuntimeError("bug")
    with pytest.raises(HomeAssistantError):
        await _heat_to(hass, 23)
    assert _office(hass) == ("heat", 21)
    assert "Unexpected error in a command" in caplog.text
