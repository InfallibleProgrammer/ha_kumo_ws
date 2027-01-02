"""CloudSocketSession and CloudTransport against a fake Socket.IO server."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from custom_components.kumo_comfort.pykumo2.cloud.budget import CloudCallLedger
from custom_components.kumo_comfort.pykumo2.cloud.codec import CloudCodec
from custom_components.kumo_comfort.pykumo2.cloud.rest import CloudRestClient
from custom_components.kumo_comfort.pykumo2.cloud.socket import CloudSocketSession
from custom_components.kumo_comfort.pykumo2.cloud.transport import CloudTransport
from custom_components.kumo_comfort.pykumo2.domain.commands import (
    RebootAdapter,
    SetPower,
    SetRoomTempOffset,
)
from custom_components.kumo_comfort.pykumo2.domain.enums import HvacMode
from custom_components.kumo_comfort.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.kumo_comfort.pykumo2.errors import (
    AuthenticationError,
    CloudError,
    CommandNotSupportedError,
)
from custom_components.kumo_comfort.pykumo2.transport import LeaseReason, TransportKind

from .fakes import FakeClock

FALLBACK, CLOUD_ONLY = LeaseReason.FALLBACK, LeaseReason.CLOUD_ONLY


class FakeTokens:
    user_id = "u1"

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.invalidated: list[str] = []

    async def async_access_token(self) -> str:
        if self.error is not None:
            raise self.error
        return "tok"

    async def async_invalidate(self, access_token: str) -> None:
        self.invalidated.append(access_token)


class FakeServer:
    """Socket.IO server stand-in; every connect makes a new FakeClient."""

    def __init__(self) -> None:
        self.clients: list[FakeClient] = []
        self.fail: Exception | None = None

    def factory(self, **_options: Any) -> FakeClient:
        client = FakeClient(self)
        self.clients.append(client)
        return client

    @property
    def client(self) -> FakeClient:
        return self.clients[-1]


class FakeClient:
    def __init__(self, server: FakeServer) -> None:
        self.server = server
        self.handlers: dict[str, Callable[..., Awaitable[None]]] = {}
        self.emitted: list[tuple[str, Any]] = []
        self.headers: dict[str, str] = {}
        self.auth: dict[str, str] = {}
        self.shut = False

    def on(self, event: str, handler: Callable[..., Awaitable[None]]) -> None:
        self.handlers[event] = handler

    async def connect(self, url: str, *, headers: Any, auth: Any, **_: Any) -> None:
        self.headers = await headers()
        self.auth = await auth()
        if self.server.fail is not None:
            raise self.server.fail
        await self.handlers["connect"]()

    async def emit(self, event: str, data: Any) -> None:
        self.emitted.append((event, data))

    async def shutdown(self) -> None:
        self.shut = True

    async def disconnect(self) -> None:
        self.shut = True

    async def fire(self, event: str, *args: Any) -> None:
        await self.handlers[event](*args)


class Sleeps:
    """Records requested delays; each sleep waits until released."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.release = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        await self.release.wait()
        await asyncio.sleep(0)  # like asyncio.sleep, always yield to the loop


async def _turns(n: int = 5) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


class Rig:
    def __init__(self, *, refresh_on_connect: bool = False) -> None:
        self.clock = FakeClock()
        self.tokens = FakeTokens()
        self.server = FakeServer()
        self.sleeps = Sleeps()
        self.ledger = CloudCallLedger(self.clock)
        self.socket = CloudSocketSession(
            self.tokens,
            self.ledger,
            self.clock,
            client_factory=self.server.factory,
            refresh_on_connect=refresh_on_connect,
            sleep=self.sleeps,
        )
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.socket.set_listener(lambda event, payload: self.events.append((event, dict(payload))))


async def test_first_lease_connects_and_subscribes() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK, force=("iuStatus",))
    client = rig.server.client
    assert rig.socket.connected
    assert client.headers == {"Authorization": "Bearer tok"}
    assert client.auth == {"token": "tok"}
    assert client.emitted == [
        ("subscribe", ("", "u1")),
        ("subscribe", "S1"),
        ("device_status_v2", "S1"),
        ("force_adapter_request", ("S1", "iuStatus")),
    ]
    assert rig.socket.subscribed == frozenset({"S1"})
    assert rig.ledger.total_for("socket_connect") == 1


async def test_more_leases_reuse_the_connection() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    await rig.socket.acquire("S2", CLOUD_ONLY)
    await rig.socket.acquire("S1", LeaseReason.PROFILE_BOOTSTRAP, force=("profile",))
    assert len(rig.server.clients) == 1
    assert rig.server.client.emitted[-3:] == [
        ("subscribe", "S2"),
        ("device_status_v2", "S2"),
        ("force_adapter_request", ("S1", "profile")),
    ]
    assert rig.socket.leased == frozenset({"S1", "S2"})


async def test_events_reach_the_listener_only_for_leased_units() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    client = rig.server.client
    await client.fire("device_update", {"deviceSerial": "S1", "power": 1})
    await client.fire("device_update", {"deviceSerial": "OTHER", "power": 1})
    await client.fire("device_update", "not a dict")
    assert rig.events == [("device_update", {"deviceSerial": "S1", "power": 1})]

    def broken(event: str, payload: Any) -> None:
        raise RuntimeError("listener bug")

    rig.socket.set_listener(broken)
    await client.fire("device_update", {"deviceSerial": "S1"})  # contained, not raised


async def test_log_has_no_full_serial_or_account_details(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, "custom_components.kumo_comfort")
    ours, other = "12Z34P567F100123A", "98Z76P543F100987B"
    rig = Rig()
    await rig.socket.acquire(ours, CLOUD_ONLY, force=("iuStatus",))
    client = rig.server.client
    await client.fire("device_update", {"deviceSerial": ours, "power": 1, "displayName": "Bedroom"})
    await client.fire("device_update", {"deviceSerial": other, "power": 1})
    await client.fire("device_update", {"power": 1})
    await rig.socket.release(ours, CLOUD_ONLY)
    await rig.socket.async_close()
    for private in (ours, other, "Bedroom", "u1"):
        assert private not in caplog.text
    for expected in (
        "Socket device_update: {'deviceSerial': '…123A', 'power': 1",
        "Socket emit force_adapter_request …123A iuStatus",
        "Socket emit subscribe account",
        "Socket emit unsubscribe …123A",
        "for unleased serial …987B",
        "Ignoring device_update without a serial",
    ):
        assert expected in caplog.text


async def test_last_release_unsubscribes_then_disconnects_when_idle() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    await rig.socket.acquire("S1", CLOUD_ONLY)
    client = rig.server.client
    await rig.socket.release("S1", FALLBACK)
    assert ("unsubscribe", "S1") not in client.emitted  # still leased
    await rig.socket.release("S1", CLOUD_ONLY)
    assert client.emitted[-1] == ("unsubscribe", "S1")
    await _turns()
    assert rig.sleeps.delays == [600.0]
    assert not client.shut
    rig.sleeps.release.set()
    await _turns()
    assert client.shut
    assert not rig.socket.connected


async def test_new_lease_during_idle_keeps_the_connection() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    await rig.socket.release("S1", FALLBACK)
    await _turns()
    await rig.socket.acquire("S1", FALLBACK)
    rig.sleeps.release.set()
    await _turns()
    assert not rig.server.client.shut
    assert len(rig.server.clients) == 1


async def test_connect_failure_raises_and_forgets_the_lease() -> None:
    rig = Rig()
    rig.server.fail = ConnectionError("refused")
    with pytest.raises(CloudError, match="ConnectionError"):
        await rig.socket.acquire("S1", FALLBACK)
    assert rig.socket.leased == frozenset()
    assert rig.server.client.shut


async def test_token_failure_surfaces_as_the_auth_error() -> None:
    rig = Rig()
    rig.tokens.error = AuthenticationError("login rejected")
    with pytest.raises(AuthenticationError):
        await rig.socket.acquire("S1", FALLBACK)


async def test_server_disconnect_reconnects_with_backoff_and_resubscribes() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    first = rig.server.client
    rig.server.fail = ConnectionError("still down")
    await first.fire("disconnect", "server disconnect")
    assert not rig.socket.connected
    assert rig.socket.reconnecting

    rig.sleeps.release.set()
    await _turns(10)
    assert rig.sleeps.delays[:2] == [2.0, 4.0]  # failed once, backing off
    rig.server.fail = None
    await _turns(10)
    assert rig.socket.connected
    assert ("subscribe", "S1") in rig.server.client.emitted
    await rig.socket.async_close()


async def test_transport_disconnect_leaves_reconnecting_to_socketio() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    await rig.server.client.fire("disconnect", "transport error")
    assert rig.socket.reconnecting
    assert len(rig.server.clients) == 1
    await rig.server.client.fire("connect")
    assert rig.socket.connected
    assert not rig.socket.reconnecting


async def test_auth_connect_error_renews_the_token() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    await rig.server.client.fire("connect_error", {"message": "jwt expired"})
    await rig.server.client.fire("connect_error", {"message": "timeout"})
    assert rig.tokens.invalidated == ["tok"]


async def test_refresh_on_connect_forces_status() -> None:
    rig = Rig(refresh_on_connect=True)
    await rig.socket.acquire("S1", FALLBACK)
    assert ("force_adapter_request", ("S1", "iuStatus")) in rig.server.client.emitted


async def test_adapter_passwords_are_collected_with_partial_results() -> None:
    rig = Rig()

    async def answer() -> None:
        await _turns()
        await rig.server.client.fire(
            "adapter_update", {"deviceSerial": "S1", "password": "adapter-pw"}
        )

    task = asyncio.create_task(answer())
    found = await rig.socket.request_adapter_status(["S1", "S2"], timeout=0.05)
    await task
    assert {k: v.reveal() for k, v in found.items()} == {"S1": "adapter-pw"}
    assert ("force_adapter_request", ("S2", "adapterStatus")) in rig.server.client.emitted
    assert rig.socket.leased == frozenset()
    await rig.socket.async_close()


async def test_close_drops_everything() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    await rig.socket.async_close()
    assert rig.server.client.shut
    assert rig.socket.leases == frozenset()


ZONES = [
    {"name": "Bedroom", "adapter": {"deviceSerial": "S1", "spHeat": 21, "power": 1}},
    {"name": "Office", "adapter": {"deviceSerial": "S2", "spCool": 25}},
]


class TransportRig:
    def __init__(self) -> None:
        self.socket_rig = Rig()
        self.clock = self.socket_rig.clock
        self.requests: list[httpx.Request] = []
        http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        self.rest = CloudRestClient(http, CloudCallLedger(self.clock), self.clock)
        self.rest.bind_tokens(self.socket_rig.tokens)
        self.transport = CloudTransport(self.rest, self.socket_rig.socket, CloudCodec(), self.clock)
        self.patches: list[tuple[str, StatePatch]] = []
        self.transport.set_listener(lambda serial, patch: self.patches.append((serial, patch)))
        self.transport.register("S1", "site1")

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/v3/sites/site1/zones":
            return httpx.Response(200, json=ZONES)
        return httpx.Response(200, json={})

    @property
    def client(self) -> FakeClient:
        return self.socket_rig.server.client


async def test_fetch_reads_status_from_cached_site_zones() -> None:
    rig = TransportRig()
    patch = await rig.transport.async_fetch("S1", frozenset({"status"}))
    assert patch.source is TransportKind.CLOUD
    assert patch.values["name"] == "Bedroom"
    assert patch.values["sp_heat"] == 21.0
    await rig.transport.async_fetch("S1", frozenset({"status"}))
    assert len(rig.requests) == 1  # zones cached for 10 s
    rig.clock.advance(10)
    await rig.transport.async_fetch("S1", frozenset({"status"}))
    assert len(rig.requests) == 2
    assert (await rig.transport.async_fetch("S1", frozenset({"profile"}))).values == {}


async def test_a_unit_is_live_while_the_socket_is_subscribed() -> None:
    rig = TransportRig()
    assert not rig.transport.is_live("S1")
    await rig.transport.async_acquire("S1", CLOUD_ONLY)
    assert rig.transport.is_live("S1")
    assert not rig.transport.is_live("S2")
    await rig.client.fire("disconnect", "transport close")
    assert not rig.transport.is_live("S1")
    await rig.client.fire("connect")
    assert rig.transport.is_live("S1")


async def test_fetch_errors_for_unknown_units() -> None:
    rig = TransportRig()
    with pytest.raises(CloudError, match="no site"):
        await rig.transport.async_fetch("S9", frozenset({"status"}))
    rig.transport.register("S9", "site1")
    with pytest.raises(CloudError, match="not found"):
        await rig.transport.async_fetch("S9", frozenset({"status"}))


async def test_execute_sends_commands_and_relays() -> None:
    rig = TransportRig()
    state = DeviceState("S1", power=True, mode=HvacMode.HEAT)
    await rig.transport.async_execute("S1", SetPower(False), state)
    await rig.transport.async_execute("S1", SetRoomTempOffset(1.5), state)
    assert [r.url.path for r in rig.requests] == [
        "/v3/devices/send-command",
        "/v3/devices/S1/relay-command",
    ]


async def test_execute_failure_reports_what_was_sent() -> None:
    rig = TransportRig()

    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    rig.rest = CloudRestClient(
        httpx.AsyncClient(transport=httpx.MockTransport(fail)),
        CloudCallLedger(rig.clock),
        rig.clock,
    )
    rig.rest.bind_tokens(rig.socket_rig.tokens)
    transport = CloudTransport(rig.rest, rig.socket_rig.socket, CloudCodec(), rig.clock)
    with pytest.raises(CloudError) as err:
        await transport.async_execute("S1", SetPower(False), DeviceState("S1", power=True))
    assert err.value.__dict__["sent_keys"] == set()


async def test_local_only_command_is_refused() -> None:
    rig = TransportRig()
    assert not rig.transport.supports(RebootAdapter())
    with pytest.raises(CommandNotSupportedError):
        await rig.transport.async_execute("S1", RebootAdapter(), DeviceState("S1"))


async def test_leases_force_the_right_requests() -> None:
    rig = TransportRig()
    await rig.transport.async_acquire("S1", FALLBACK, want_profile=True)
    await rig.transport.async_acquire("S2", LeaseReason.CREDENTIAL_REFRESH)
    forced = [data for event, data in rig.client.emitted if event == "force_adapter_request"]
    assert forced == [("S1", "iuStatus"), ("S1", "profile"), ("S2", "adapterStatus")]
    await rig.transport.async_request_profile("S1")
    assert ("S1", LeaseReason.PROFILE_BOOTSTRAP) not in rig.socket_rig.socket.leases
    await rig.transport.async_release("S1", FALLBACK)
    await rig.transport.async_close()
    assert rig.client.shut


async def test_pushes_become_state_patches() -> None:
    rig = TransportRig()
    await rig.transport.async_acquire("S1", FALLBACK)
    await rig.client.fire("device_update", {"deviceSerial": "S1", "spHeat": 22})
    await rig.client.fire("profile_update", {"deviceSerial": "S1", "hasModeHeat": True})
    await rig.client.fire("adapter_update", {"deviceSerial": "S1", "modeDry": False})
    await rig.client.fire("adapter_update", {"deviceSerial": "S1", "modeDry": False})
    values = [patch.values for _, patch in rig.patches]
    assert values[0] == {"sp_heat": 22.0}
    assert HvacMode.HEAT in values[1]["capabilities"].hvac_modes
    assert "capabilities" in values[2]  # overlay changed: profile decoded again
    assert len(values) == 3  # same overlay again: nothing new


async def test_reconnecting_keeps_trying_with_longer_waits() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    rig.sleeps.release.set()
    rig.server.fail = OSError("down")
    await rig.server.client.fire("disconnect", "server disconnect")
    for _ in range(200):
        await asyncio.sleep(0)
        if len(rig.sleeps.delays) >= 3:
            rig.server.fail = None
        if rig.socket.connected:
            break
    assert rig.socket.connected
    assert rig.sleeps.delays[:3] == sorted(set(rig.sleeps.delays[:3]))
    assert rig.socket.subscribed == frozenset({"S1"})
    await rig.socket.async_close()


async def test_events_of_a_replaced_connection_are_ignored() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    old = rig.server.client
    rig.sleeps.release.set()
    await old.fire("disconnect", "server disconnect")
    await _turns(20)
    assert rig.server.client is not old
    assert rig.socket.connected

    old.shut = False
    await old.fire("connect")
    assert old.shut  # it may not stay connected next to the new one
    await old.fire("disconnect", "transport close")
    await old.fire("connect_error", "unauthorized")
    await old.fire("device_update", {"deviceSerial": "S1", "power": 1})
    assert rig.socket.connected
    assert rig.events == []
    assert rig.tokens.invalidated == []
    await rig.socket.async_close()


async def test_failing_listener_does_not_break_the_socket(caplog: pytest.LogCaptureFixture) -> None:
    rig = Rig()

    def fail(_event: str, _payload: Any) -> None:
        raise RuntimeError

    rig.socket.set_listener(fail)
    await rig.socket.acquire("S1", FALLBACK)
    await rig.server.client.fire("device_update", {"deviceSerial": "S1"})
    assert "Socket listener failed for device_update" in caplog.text
    assert rig.socket.connected


async def test_failed_emit_does_not_raise() -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)

    async def fail(_event: str, _data: Any) -> None:
        raise OSError("closing")

    rig.server.client.emit = fail  # type: ignore[method-assign]
    await rig.socket.acquire("S2", FALLBACK)
    assert rig.socket.leased == frozenset({"S1", "S2"})


@pytest.mark.parametrize(
    ("message", "tried"), [("unauthorized", True), ("connection refused", False)]
)
async def test_failed_token_renewal_does_not_raise(message: str, tried: bool) -> None:
    rig = Rig()
    await rig.socket.acquire("S1", FALLBACK)
    calls: list[str] = []

    async def fail(token: str) -> None:
        calls.append(token)
        raise AuthenticationError("no")

    rig.tokens.async_invalidate = fail  # type: ignore[method-assign]
    await rig.server.client.fire("connect_error", message)
    assert calls == (["tok"] if tried else [])
