"""Debug log of the traffic with a local adapter."""

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.errors import LocalConnectionError, LocalError
from custom_components.ha_kumo_ws.pykumo2.local.client import LocalUnitClient
from custom_components.ha_kumo_ws.pykumo2.local.codec import LocalCodec
from custom_components.ha_kumo_ws.pykumo2.local.discovery import match_units
from custom_components.ha_kumo_ws.pykumo2.local.transport import LocalTransport
from custom_components.ha_kumo_ws.pykumo2.local.wire_log import loggable
from custom_components.ha_kumo_ws.pykumo2.util.redact import REDACTED

SERIAL = "1234P567890ABCD"
CREDS = UnitCredentials(SERIAL, Secret("cGFzc3dvcmQ="), Secret("0123456789abcdef01"))
QUERY = b'{"c":{"indoorUnit":{"status":{}}}}'
LOGGER = "custom_components.ha_kumo_ws"

type Adapter = Callable[[bytes, int], Awaitable[LocalUnitClient]]


@pytest.fixture
def adapter(socket_enabled: None, aiohttp_server: Any) -> Adapter:
    """Start an adapter that always gives the same answer; returns a client for it."""

    async def _start(reply: bytes, status: int = 200) -> LocalUnitClient:
        async def answer(request: web.Request) -> web.Response:
            return web.Response(body=reply, status=status)

        app = web.Application()
        app.router.add_put("/api", answer)
        server: TestServer = await aiohttp_server(app)
        return LocalUnitClient(f"{server.host}:{server.port}", CREDS, retry_rejected=False)

    return _start


def _reply(value: Any) -> bytes:
    return json.dumps(value).encode()


async def test_request_and_reply_are_logged(
    adapter: Adapter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, LOGGER)
    client = await adapter(_reply({"r": {"indoorUnit": {"status": {"mode": "heat"}}}}), 200)
    await client.request(QUERY)
    assert "adapter …ABCD: " in caplog.text
    assert QUERY.decode() in caplog.text
    assert "-> HTTP 200 in " in caplog.text
    assert '{"r":{"indoorUnit":{"status":{"mode":"heat"}}}}' in caplog.text
    assert SERIAL not in caplog.text
    assert client.address not in caplog.text


@pytest.mark.parametrize(
    ("reply", "status", "logged"),
    [
        (b'{"_api_error":"device_authentication_error"}', 200, "device_authentication_error"),
        (b'{"_api_error":"serializer_error"}', 200, "serializer_error"),
        (b'{"r":{"adapter":"__no_memory"}}', 200, "__no_memory"),
        (b'{"r":{}}', 500, "HTTP 500"),
        (b"<html>MyWifi</html>", 200, "<19 bytes, not JSON>"),
    ],
)
async def test_a_reply_that_is_an_error_is_logged_too(
    adapter: Adapter,
    caplog: pytest.LogCaptureFixture,
    reply: bytes,
    status: int,
    logged: str,
) -> None:
    caplog.set_level(logging.DEBUG, LOGGER)
    client = await adapter(reply, status)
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
    adapter: Adapter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, LOGGER)
    client = await adapter(b'{"r":{}}', 200)
    await client.request(QUERY)
    assert "adapter" not in caplog.text


async def test_a_skipped_read_does_not_log_the_whole_serial(
    adapter: Adapter, caplog: pytest.LogCaptureFixture
) -> None:
    client = await adapter(b'{"r":{}}', 200)
    transport = LocalTransport(LocalCodec(), client_factory=lambda address, creds: client)
    transport.add_unit(SERIAL, CREDS)
    await transport.async_fetch(SERIAL, frozenset({"adapter"}))
    assert "local fetch skipped serial=…ABCD node=adapter" in caplog.text
    assert SERIAL not in caplog.text


async def test_an_unmatched_unit_does_not_log_the_whole_serial(
    adapter: Adapter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, LOGGER)
    client = await adapter(b'{"_api_error":"device_authentication_error"}', 200)
    assert await match_units([client.address], {SERIAL: CREDS}) == {}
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
