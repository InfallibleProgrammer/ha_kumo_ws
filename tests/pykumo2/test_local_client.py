"""The local HTTP client against a fake adapter that can misbehave."""

from collections.abc import Callable
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.errors import (
    LocalAuthError,
    LocalBusyError,
    LocalConnectionError,
    LocalError,
    LocalProtocolError,
    LocalTimeoutError,
)
from custom_components.ha_kumo_ws.pykumo2.local.client import LocalUnitClient

from .conftest import StartAdapter
from .fakes import FakeClock
from .http_adapter import BUSY, CREDS, DROP, HANG, OTHER_CREDS, REJECTED, SHORT, HttpAdapter

QUERY = b'{"c":{"indoorUnit":{"status":{}}}}'
PATH = ("indoorUnit", "status")
STATUS = {"indoorUnit": {"status": {"mode": "heat", "spHeat": 21}}}
REBOOT = {"adapter": {"status": {"runState": "reboot"}}}

type Connect = Callable[..., LocalUnitClient]


@pytest.fixture
def waits() -> list[float]:
    """How long the client waited each time; it doesn't really wait."""
    return []


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def connect(waits: list[float], clock: FakeClock) -> Connect:
    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    def _connect(adapter: HttpAdapter, **options: Any) -> LocalUnitClient:
        creds = options.pop("creds", CREDS)
        return LocalUnitClient(
            adapter.address, creds, **{"sleep": _sleep, "clock": clock, **options}
        )

    return _connect


# --- one request --------------------------------------------------------------------------


@pytest.mark.parametrize("problem", [DROP, HANG])
async def test_lost_reply_is_asked_for_again(
    start_adapter: StartAdapter, connect: Connect, problem: str
) -> None:
    adapter = await start_adapter([problem], nodes=STATUS)
    assert await connect(adapter, timeouts=SHORT).request(QUERY) == {"r": STATUS}
    assert len(adapter.requests) == 2


@pytest.mark.parametrize(
    ("problem", "error", "tries"),
    [
        (DROP, LocalConnectionError, 4),  # aiohttp repeats a dropped PUT once by itself
        (HANG, LocalTimeoutError, 2),
    ],
)
async def test_reply_that_stays_lost_is_an_error(
    start_adapter: StartAdapter,
    connect: Connect,
    problem: str,
    error: type[LocalError],
    tries: int,
) -> None:
    adapter = await start_adapter([problem] * 10)
    with pytest.raises(error):
        await connect(adapter, timeouts=SHORT).request(QUERY)
    assert len(adapter.requests) == tries


async def test_rejected_signature_is_tried_once_more(
    start_adapter: StartAdapter, connect: Connect, waits: list[float]
) -> None:
    """Adapters sometimes reject a valid signature."""
    adapter = await start_adapter([REJECTED], nodes=STATUS)
    assert await connect(adapter).request(QUERY) == {"r": STATUS}
    assert waits == [0.5]


async def test_wrong_credentials_are_an_auth_error(
    start_adapter: StartAdapter, connect: Connect
) -> None:
    adapter = await start_adapter()
    client = connect(adapter, creds=OTHER_CREDS)
    with pytest.raises(LocalAuthError):
        await client.send(QUERY)
    assert len(adapter.requests) == 2
    client.set_credentials(CREDS)
    assert await client.send(QUERY) == {"r": {}}


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (BUSY, LocalBusyError),
        ({"r": {"indoorUnit": "__no_memory"}}, LocalBusyError),
        ({"r": {"indoorUnit": {"status": {"mode": "__set_no_such_option"}}}}, LocalProtocolError),
        ({"r": {"indoorUnit": {"status": {"spHeat": "__set_out_of_bounds"}}}}, LocalProtocolError),
        ({}, LocalProtocolError),
        (b"[]", LocalProtocolError),
        (b"<html>", LocalProtocolError),
        (500, LocalProtocolError),
    ],
)
async def test_error_reply_is_not_repeated(
    start_adapter: StartAdapter, connect: Connect, reply: Any, error: type[LocalError]
) -> None:
    adapter = await start_adapter([reply])
    with pytest.raises(error):
        await connect(adapter).request(QUERY)
    assert len(adapter.requests) == 1


async def test_request_without_an_address_is_an_error() -> None:
    with pytest.raises(LocalConnectionError, match="address_not_set"):
        await LocalUnitClient("", CREDS).request(QUERY)


# --- connections --------------------------------------------------------------------------


async def test_a_cycle_uses_one_connection(start_adapter: StartAdapter, connect: Connect) -> None:
    adapter = await start_adapter()
    client = connect(adapter)
    async with client.cycle():
        await client.request(QUERY)
        await client.request(QUERY)
    await client.request(QUERY)
    first, second, third = adapter.connections
    assert first is second
    assert third is not first


async def test_new_address_is_used_within_a_cycle(
    start_adapter: StartAdapter, connect: Connect
) -> None:
    old, new = await start_adapter(), await start_adapter()
    client = connect(old)
    async with client.cycle():
        await client.request(QUERY)
        client.set_address(new.address)
        await client.request(QUERY)
    await client.aclose()
    assert (len(old.requests), len(new.requests)) == (1, 1)


# --- reading a node -----------------------------------------------------------------------


async def test_values_are_read_one_by_one_when_the_node_fails(
    start_adapter: StartAdapter, connect: Connect
) -> None:
    adapter = await start_adapter(
        [
            500,
            {"r": {"indoorUnit": {"status": {"mode": "heat"}}}},
            {"r": {"indoorUnit": {"status": {"spHeat": 21}}}},
        ]
    )
    assert await connect(adapter).retrieve(PATH, ("mode", "spHeat")) == {"r": STATUS}
    assert adapter.requests[1:] == [
        {"indoorUnit": {"status": {"mode": {}}}},
        {"indoorUnit": {"status": {"spHeat": {}}}},
    ]


async def test_missing_value_is_left_out(
    start_adapter: StartAdapter, connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    mode = {"r": {"indoorUnit": {"status": {"mode": "heat"}}}}
    adapter = await start_adapter([500, mode, {"r": {}}])
    assert await connect(adapter).retrieve(PATH, ("mode", "spHeat")) == mode
    assert "attribute missing path=indoorUnit.status attribute=spHeat" in caplog.text


async def test_rejected_reads_end_in_an_auth_error(
    start_adapter: StartAdapter, connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = await start_adapter()
    with pytest.raises(LocalAuthError):
        await connect(adapter, creds=OTHER_CREDS).retrieve(PATH, ("mode",))
    assert "adapter rejected every signed try path=indoorUnit.status" in caplog.text


async def test_busy_adapter_is_rebooted_and_read_again(
    start_adapter: StartAdapter, connect: Connect, waits: list[float]
) -> None:
    adapter = await start_adapter([BUSY], nodes=STATUS)
    assert await connect(adapter).retrieve(PATH, ("mode",)) == {"r": STATUS}
    assert adapter.requests[1] == REBOOT
    assert waits == [5.0]


async def test_busy_adapter_is_rebooted_at_most_every_half_hour(
    start_adapter: StartAdapter, connect: Connect, clock: FakeClock
) -> None:
    adapter = await start_adapter()
    client = connect(adapter)

    async def reboots() -> int:
        adapter.replies = [BUSY, {"r": {}}, BUSY]
        with pytest.raises(LocalBusyError):
            await client.retrieve(PATH, ("mode",))
        adapter.replies = []
        return adapter.requests.count(REBOOT)

    assert await reboots() == 1
    clock.advance(29 * 60)
    assert await reboots() == 1
    clock.advance(2 * 60)
    assert await reboots() == 2


async def test_failed_reboot_does_not_stop_the_read(
    start_adapter: StartAdapter, connect: Connect
) -> None:
    adapter = await start_adapter([BUSY, 500], nodes=STATUS)
    assert await connect(adapter).retrieve(PATH, ("mode",)) == {"r": STATUS}
