"""Finding adapters. Only fake adapters on this machine are contacted."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.local.discovery import (
    fingerprint_scan,
    match_units,
    signed_probe,
)

from .conftest import StartAdapter
from .http_adapter import CREDS, OTHER_CREDS, SERIAL

OTHER = OTHER_CREDS.serial


async def test_scan_finds_an_adapter(start_adapter: StartAdapter) -> None:
    """An adapter gives itself away by asking for a signature."""
    adapter = await start_adapter()
    assert await fingerprint_scan(["127.0.0.1/32", "127.0.0.1/32"], port=adapter.port) == [
        "127.0.0.1"
    ]
    assert adapter.requests == [{"indoorUnit": {"status": {}}}]


@pytest.mark.parametrize("reply", [{"r": {}}, b"<html>", b"[]", "drop"])
async def test_scan_skips_other_devices(start_adapter: StartAdapter, reply: object) -> None:
    device = await start_adapter([reply] * 3)
    assert await fingerprint_scan(["127.0.0.1/32"], port=device.port) == []


async def test_scan_skips_a_closed_port(socket_enabled: None, unused_tcp_port: int) -> None:
    assert await fingerprint_scan(["127.0.0.1/32"], port=unused_tcp_port) == []


async def test_scan_of_nothing_finds_nothing() -> None:
    assert await fingerprint_scan([]) == []


async def test_scan_refuses_a_large_network() -> None:
    with pytest.raises(ValueError, match="broader than /22"):
        await fingerprint_scan(["10.0.0.0/21"])


async def test_units_are_matched_by_their_credentials(start_adapter: StartAdapter) -> None:
    first = await start_adapter(creds=OTHER_CREDS)
    second = await start_adapter()
    units = {SERIAL: CREDS, OTHER: OTHER_CREDS}
    assert await match_units([first.address, second.address], units) == {
        OTHER: first.address,
        SERIAL: second.address,
    }


async def test_unit_gets_one_address(start_adapter: StartAdapter) -> None:
    adapters = [await start_adapter(), await start_adapter()]
    found = await match_units([a.address for a in adapters], {SERIAL: CREDS})
    assert found in [{SERIAL: a.address} for a in adapters]


@pytest.mark.parametrize(
    "creds",
    [
        UnitCredentials(SERIAL, Secret(""), Secret("")),
        UnitCredentials(SERIAL, Secret("not base64!"), Secret("0123456789abcdef01")),
    ],
)
async def test_unusable_credentials_are_not_tried(
    start_adapter: StartAdapter, creds: UnitCredentials
) -> None:
    adapter = await start_adapter()
    assert await match_units([adapter.address], {SERIAL: creds}) == {}
    assert adapter.requests == []


async def test_probe_does_not_repeat_a_rejection(start_adapter: StartAdapter) -> None:
    adapter = await start_adapter()
    assert await signed_probe(adapter.address, OTHER_CREDS) is False
    assert len(adapter.requests) == 1
