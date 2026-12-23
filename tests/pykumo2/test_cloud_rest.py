"""CloudRestClient + TokenManager against a fake Kumo server (httpx.MockTransport)."""

import base64
import json
import logging
from collections.abc import Callable

import httpx
import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.budget import CloudCallLedger
from custom_components.ha_kumo_ws.pykumo2.cloud.const import APP_VERSION, BASE_URL
from custom_components.ha_kumo_ws.pykumo2.cloud.rest import CloudRestClient
from custom_components.ha_kumo_ws.pykumo2.cloud.tokens import TokenManager
from custom_components.ha_kumo_ws.pykumo2.errors import (
    AuthenticationError,
    CloudError,
    RateLimitedError,
)

from .fakes import FakeClock

YEAR = 365 * 86400


def _jwt(exp: float, sub: str) -> str:
    def part(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'exp': exp, 'sub': sub, 'id': 42})}.sig"


class FakeKumo:
    """Minimal Kumo Cloud: login, refresh, sites, devices, commands."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.password = "pw"
        self.issued = 0
        self.valid_access: set[str] = set()
        self.valid_refresh: set[str] = set()
        self.requests: list[httpx.Request] = []
        self.override: Callable[[httpx.Request], httpx.Response | None] | None = None
        self.headers: dict[str, str] = {}

    def _pair(self) -> dict[str, str]:
        self.issued += 1
        now = self.clock.now()
        access, refresh = _jwt(now + 1200, f"a{self.issued}"), _jwt(now + YEAR, f"r{self.issued}")
        self.valid_access.add(access)
        self.valid_refresh.add(refresh)
        return {"access": access, "refresh": refresh}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.override is not None and (response := self.override(request)) is not None:
            return response
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        if path == "/v3/login":
            if body["password"] != self.password:
                return httpx.Response(403, json={"message": "bad login"})
            return httpx.Response(200, json={"token": self._pair()}, headers=self.headers)
        if path == "/v3/refresh":
            if body["refresh"] not in self.valid_refresh:
                return httpx.Response(401)
            self.valid_refresh.discard(body["refresh"])
            return httpx.Response(200, json=self._pair(), headers=self.headers)
        if bearer not in self.valid_access:
            return httpx.Response(401)
        if path == "/v3/sites/":
            return httpx.Response(200, json=[{"id": "site1", "name": "Home"}, "junk"])
        if path == "/v3/devices/S1":
            return httpx.Response(200, json={"serial": "S1"}, headers=self.headers)
        if path == "/v3/devices/send-command":
            return httpx.Response(200, json={"ok": True})
        if path == "/v3/devices/S1/relay-command":
            return httpx.Response(204)
        return httpx.Response(404)


class Rig:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.kumo = FakeKumo(self.clock)
        self.ledger = CloudCallLedger(self.clock)
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.kumo.handle))
        self.rest = CloudRestClient(http, self.ledger, self.clock)
        self.saved: list[str] = []
        self.tokens = TokenManager(
            self.rest, "user@example.com", "pw", self.clock, on_refresh_token=self.saved.append
        )
        self.rest.bind_tokens(self.tokens)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.kumo.requests]


async def test_login_then_authed_calls_reuse_the_access_token() -> None:
    rig = Rig()
    sites = await rig.rest.get_sites()
    assert sites == [{"id": "site1", "name": "Home"}]
    assert await rig.rest.get_device("S1") == {"serial": "S1"}
    assert rig.paths() == ["/v3/login", "/v3/sites/", "/v3/devices/S1"]
    assert rig.tokens.user_id == "42"
    assert len(rig.saved) == 1

    login = rig.kumo.requests[0]
    assert str(login.url) == f"{BASE_URL}/v3/login"
    assert json.loads(login.content) == {
        "username": "user@example.com",
        "password": "pw",
        "appVersion": APP_VERSION,
    }
    assert login.headers["x-app-version"] == APP_VERSION


async def test_only_command_bodies_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, "custom_components.ha_kumo_ws")
    rig = Rig()
    body = {"deviceSerial": "12Z34P567F100123A", "commands": {"power": 1}}
    await rig.rest.send_command(body)
    rig.clock.advance(1300)
    await rig.rest.send_command(body)
    assert rig.paths()[0] == "/v3/login"
    assert "/v3/refresh" in rig.paths()
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("HTTP body")]
    assert logged == ["HTTP body {'deviceSerial': '…123A', 'commands': {'power': 1}}"] * 2
    for private in ("user@example.com", "'pw'", "Bearer", *rig.saved):
        assert private not in caplog.text


async def test_expired_access_token_is_refreshed_not_relogged() -> None:
    rig = Rig()
    await rig.rest.get_sites()
    rig.clock.advance(1300)
    await rig.rest.get_sites()
    assert rig.paths() == ["/v3/login", "/v3/sites/", "/v3/refresh", "/v3/sites/"]
    refresh = rig.kumo.requests[2]
    assert refresh.headers["authorization"].startswith("Bearer ")
    assert len(rig.saved) == 2
    assert rig.saved[0] != rig.saved[1]


async def test_a_401_renews_the_token_and_retries_once() -> None:
    rig = Rig()
    await rig.rest.get_sites()
    rig.kumo.valid_access.clear()  # server revoked the access token
    assert await rig.rest.get_device("S1") == {"serial": "S1"}
    assert rig.paths()[-3:] == ["/v3/devices/S1", "/v3/refresh", "/v3/devices/S1"]


async def test_a_second_401_is_an_authentication_error() -> None:
    rig = Rig()
    await rig.rest.get_sites()
    rig.kumo.override = lambda r: httpx.Response(401) if r.url.path == "/v3/sites/" else None
    with pytest.raises(AuthenticationError):
        await rig.rest.get_sites()
    assert rig.paths().count("/v3/sites/") == 3


async def test_rejected_password() -> None:
    rig = Rig()
    rig.kumo.password = "changed"
    with pytest.raises(AuthenticationError):
        await rig.rest.get_sites()
    assert rig.tokens.auth_failed
    # The cooldown stops a second login attempt hammering the server.
    with pytest.raises(AuthenticationError):
        await rig.rest.get_sites()
    assert rig.paths() == ["/v3/login"]


async def test_stored_refresh_token_is_used_and_rotated() -> None:
    rig = Rig()
    await rig.rest.get_sites()
    stored = rig.saved[-1]
    restarted = TokenManager(rig.rest, "user@example.com", None, rig.clock, refresh_token=stored)
    rig.rest.bind_tokens(restarted)
    await rig.rest.get_sites()
    assert rig.paths()[-2:] == ["/v3/refresh", "/v3/sites/"]
    assert restarted.refresh_token not in (None, stored)


async def test_revoked_refresh_token_without_password_needs_a_new_login() -> None:
    rig = Rig()
    tokens = TokenManager(
        rig.rest, "user@example.com", None, rig.clock, refresh_token=_jwt(rig.clock.t + YEAR, "x")
    )
    rig.rest.bind_tokens(tokens)
    with pytest.raises(AuthenticationError):
        await rig.rest.get_sites()
    assert "/v3/login" not in rig.paths()
    assert tokens.auth_failed


async def test_commands_and_relays() -> None:
    rig = Rig()
    assert await rig.rest.send_command({"deviceSerial": "S1", "power": 1}) == {"ok": True}
    assert await rig.rest.relay_command("S1", {"c": {}}) is None
    relay = rig.kumo.requests[-1]
    assert relay.headers["x-allow-cache"] == "true"
    assert rig.ledger.total_for("command") == 1
    assert rig.ledger.total_for("relay") == 1


async def test_429_carries_retry_after() -> None:
    rig = Rig()
    await rig.rest.get_sites()
    rig.kumo.override = lambda r: httpx.Response(429, headers={"retry-after": "12"})
    with pytest.raises(RateLimitedError) as err:
        await rig.rest.get_sites()
    assert err.value.retry_after == 12.0


@pytest.mark.parametrize(
    ("response", "call"),
    [
        (httpx.Response(500), "get_sites"),
        (httpx.Response(200, json={"not": "a list"}), "get_sites"),
        (httpx.Response(200, content=b"not json"), "get_device"),
    ],
)
async def test_server_errors_and_bad_payloads(response: httpx.Response, call: str) -> None:
    rig = Rig()
    await rig.rest.get_sites()
    rig.kumo.override = lambda r: response
    request = rig.rest.get_device("S1") if call == "get_device" else rig.rest.get_sites()
    with pytest.raises(CloudError):
        await request


async def test_network_errors_become_cloud_errors() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    clock = FakeClock()
    rest = CloudRestClient(
        httpx.AsyncClient(transport=httpx.MockTransport(broken)), CloudCallLedger(clock), clock
    )
    with pytest.raises(CloudError, match="ConnectError"):
        await rest.login("u", "p")


async def test_unbound_tokens_and_owned_client() -> None:
    clock = FakeClock()
    made: list[httpx.AsyncClient] = []

    def factory() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        made.append(client)
        return client

    rest = CloudRestClient(factory, CloudCallLedger(clock), clock)
    with pytest.raises(AuthenticationError):
        await rest.get_sites()
    with pytest.raises(AuthenticationError):  # empty body: no access token
        await rest.login("u", "p")
    assert len(made) == 1
    await rest.async_close()
    assert made[0].is_closed


async def test_low_headroom_reserves_calls_for_commands() -> None:
    rig = Rig()
    rig.kumo.headers = {"x-ratelimit-remaining": "3", "x-ratelimit-reset": "120"}
    await rig.rest.get_device("S1")
    with pytest.raises(RateLimitedError) as err:
        await rig.rest.get_sites()
    assert err.value.retry_after == 120.0
    assert await rig.rest.send_command({"deviceSerial": "S1"}) == {"ok": True}


def _ledger() -> tuple[FakeClock, CloudCallLedger]:
    clock = FakeClock()
    return clock, CloudCallLedger(clock)


def test_ledger_counts_a_rolling_hour() -> None:
    clock, ledger = _ledger()
    seen: list[int] = []
    remove = ledger.add_listener(lambda: seen.append(ledger.total))
    ledger.record("get")
    clock.advance(1800)
    ledger.record("command")
    assert ledger.count_last_hour() == 2
    clock.advance(1800)
    assert ledger.counts_last_hour()["get"] == 0
    assert ledger.count_last_hour("command") == 1
    assert ledger.total == 2
    assert seen == [1, 2]
    remove()
    ledger.record("get")
    assert seen == [1, 2]


@pytest.mark.parametrize(
    ("headers", "limit", "remaining", "reset_in"),
    [
        ({"x-ratelimit-limit": "100", "x-ratelimit-remaining": "40"}, 100, 40, None),
        ({"RateLimit-Remaining": "7", "RateLimit-Reset": "30"}, None, 7, 30.0),
        ({"x-rate-limit-remaining": "9"}, None, 9, None),
        ({"RateLimit": "limit=50, remaining=5, reset=60"}, 50, 5, 60.0),
        ({"ratelimit": "r=4;t=10"}, None, 4, 10.0),
        ({"content-type": "application/json"}, None, None, None),
    ],
)
def test_ledger_reads_rate_limit_headers(
    headers: dict[str, str], limit: int | None, remaining: int | None, reset_in: float | None
) -> None:
    _clock, ledger = _ledger()
    ledger.update_from_headers(headers)
    assert ledger.limit == limit
    assert ledger.remaining == remaining
    assert ledger.seconds_until_reset() == reset_in


def test_ledger_reset_can_be_an_epoch_time() -> None:
    clock, ledger = _ledger()
    ledger.update_from_headers(
        {"x-ratelimit-remaining": "2", "x-ratelimit-reset": str(clock.t + 90)}
    )
    assert ledger.reset_at == clock.t + 90
    assert not ledger.allow(essential=False)
    assert ledger.allow(essential=True)
    clock.advance(90)
    assert ledger.remaining is None  # window over
    assert ledger.allow(essential=False)


def test_ledger_forgets_remaining_after_an_hour_without_a_reset_time() -> None:
    clock, ledger = _ledger()
    ledger.update_from_headers({"x-ratelimit-remaining": "1"})
    assert not ledger.allow(essential=False)
    clock.advance(3600)
    assert ledger.remaining is None


def test_ledger_listener_errors_are_contained() -> None:
    _clock, ledger = _ledger()

    def boom() -> None:
        raise RuntimeError("listener bug")

    ledger.add_listener(boom)
    ledger.record("get")
    assert ledger.total == 1
