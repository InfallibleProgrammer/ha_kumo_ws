"""Debug log of the traffic with a local adapter."""

import json
import logging
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.errors import LocalConnectionError, LocalError
from custom_components.ha_kumo_ws.pykumo2.local.client import LocalUnitClient
from custom_components.ha_kumo_ws.pykumo2.local.codec import LocalCodec
from custom_components.ha_kumo_ws.pykumo2.local.discovery import match_units
from custom_components.ha_kumo_ws.pykumo2.local.transport import LocalTransport
from custom_components.ha_kumo_ws.pykumo2.local.wire_log import loggable
from custom_components.ha_kumo_ws.pykumo2.util.redact import REDACTED

from .conftest import StartAdapter
from .http_adapter import BUSY, CREDS, REJECTED, SERIAL

QUERY = b'{"c":{"indoorUnit":{"status":{}}}}'
LOGGER = "custom_components.ha_kumo_ws"


def _reply(value: Any) -> bytes:
    return json.dumps(value).encode()


async def test_request_and_reply_are_logged(
    start_adapter: StartAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, LOGGER)
    adapter = await start_adapter(nodes={"indoorUnit": {"status": {"mode": "heat"}}})
    client = LocalUnitClient(adapter.address, CREDS)
    await client.request(QUERY)
    assert "adapter …ABCD: " in caplog.text
    assert QUERY.decode() in caplog.text
    assert "-> HTTP 200 in " in caplog.text
    assert '{"r":{"indoorUnit":{"status":{"mode":"heat"}}}}' in caplog.text
    assert SERIAL not in caplog.text
    assert client.address not in caplog.text


@pytest.mark.parametrize(
    ("reply", "logged"),
    [
        (REJECTED, "device_authentication_error"),
        (BUSY, "serializer_error"),
        ({"r": {"adapter": "__no_memory"}}, "__no_memory"),
        (500, "HTTP 500"),
        (b"<html>MyWifi</html>", "<19 bytes, not JSON>"),
    ],
)
async def test_a_reply_that_is_an_error_is_logged_too(
    start_adapter: StartAdapter,
    caplog: pytest.LogCaptureFixture,
    reply: Any,
    logged: str,
) -> None:
    caplog.set_level(logging.DEBUG, LOGGER)
    adapter = await start_adapter([reply])
    client = LocalUnitClient(adapter.address, CREDS, retry_rejected=False)
    with pytest.raises(LocalError):
        await client.request(QUERY)
    assert logged in caplog.text
    assert "MyWifi" not in caplog.text


async def test_a_missing_reply_is_logged_without_the_address(
    socket_enabled: None, unused_tcp_port: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, LOGGER)
    client = LocalUnitClient(f"127.0.0.1:{unused_tcp_port}", CREDS)
    with pytest.raises(LocalConnectionError):
        await client.request(QUERY)
    assert "-> ClientConnectorError in " in caplog.text
    assert "127.0.0.1" not in caplog.text


async def test_nothing_is_logged_without_debug_logging(
    start_adapter: StartAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, LOGGER)
    adapter = await start_adapter()
    await LocalUnitClient(adapter.address, CREDS).request(QUERY)
    assert "adapter" not in caplog.text


async def test_a_skipped_read_does_not_log_the_whole_serial(
    start_adapter: StartAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = await start_adapter()
    transport = LocalTransport(
        LocalCodec(), client_factory=lambda _address, creds: LocalUnitClient(adapter.address, creds)
    )
    transport.add_unit(SERIAL, CREDS)
    await transport.async_fetch(SERIAL, frozenset({"adapter"}))
    assert "local fetch skipped serial=…ABCD node=adapter" in caplog.text
    assert SERIAL not in caplog.text


async def test_an_unmatched_unit_does_not_log_the_whole_serial(
    start_adapter: StartAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, LOGGER)
    adapter = await start_adapter([REJECTED])
    assert await match_units([adapter.address], {SERIAL: CREDS}) == {}
    assert "unmatched serials=…ABCD" in caplog.text
    assert SERIAL not in caplog.text


def test_only_harmless_values_are_kept() -> None:
    reply = {
        "r": {
            "adapter": {
                "info": {"firmwareVersion": "02.06.26", "macAddress": "aa:bb", "vendor": "?"},
                "status": {
                    "name": "Bedroom",
                    "password": "secret",
                    "runState": "normal",
                    "roomTempOffset": 0,
                    "userHasModeDry": True,
                    "localNetwork": {
                        "stationMode": {"RSSI": -50, "SSID": "MyWifi", "ip": "10.0.0.5"}
                    },
                },
            },
            "indoorUnit": {
                "status": {"fanSpeed": "quiet", "spHeat": 20.5},
                "serialNumber": 12345,
                "token": "abc",
            },
            "sensors": {"0": {"uuid": "abc", "battery": 90, "tags": ["x", 1]}, "1": {"uuid": ""}},
        }
    }
    assert json.loads(loggable(_reply(reply))) == {
        "r": {
            "adapter": {
                "info": {
                    "firmwareVersion": "02.06.26",
                    "macAddress": REDACTED,
                    "vendor": REDACTED,
                },
                "status": {
                    "name": REDACTED,
                    "password": REDACTED,
                    "runState": "normal",
                    "roomTempOffset": 0,
                    "userHasModeDry": True,
                    "localNetwork": {
                        "stationMode": {"RSSI": -50, "SSID": REDACTED, "ip": REDACTED}
                    },
                },
            },
            "indoorUnit": {
                "status": {"fanSpeed": "quiet", "spHeat": 20.5},
                "serialNumber": REDACTED,
                "token": REDACTED,
            },
            "sensors": {
                "0": {"uuid": REDACTED, "battery": 90, "tags": [REDACTED, 1]},
                "1": {"uuid": ""},
            },
        }
    }
