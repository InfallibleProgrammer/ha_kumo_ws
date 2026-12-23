"""RoutingPolicy decisions and the local circuit breaker."""

import random
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.commands import SetPower
from custom_components.ha_kumo_ws.pykumo2.domain.enums import ConnectionMode, LinkState, SetupMethod
from custom_components.ha_kumo_ws.pykumo2.errors import LocalAuthError, LocalTimeoutError
from custom_components.ha_kumo_ws.pykumo2.routing.health import CircuitState, HealthTracker
from custom_components.ha_kumo_ws.pykumo2.routing.policy import (
    CLOUD_DISABLED,
    LOCAL_UNAVAILABLE,
    NOT_SUPPORTED_CLOUD,
    NoRouteError,
    RoutingPolicy,
)
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

from .fakes import FakeClock

AUTO, LOCAL_ONLY, CLOUD_ONLY = (
    ConnectionMode.AUTO,
    ConnectionMode.LOCAL_ONLY,
    ConnectionMode.CLOUD_ONLY,
)
CMD = SetPower(True)


@pytest.mark.parametrize(
    ("mode", "has_local", "has_cloud"),
    [(LOCAL_ONLY, False, True), (CLOUD_ONLY, True, False), (AUTO, False, False)],
)
def test_policy_rejects_missing_transport(
    mode: ConnectionMode, has_local: bool, has_cloud: bool
) -> None:
    with pytest.raises(ValueError, match="needs a"):
        RoutingPolicy(mode, has_local=has_local, has_cloud=has_cloud)


@pytest.mark.parametrize(
    ("has_local", "has_cloud", "expected"),
    [(True, False, LOCAL_ONLY), (False, True, CLOUD_ONLY), (True, True, AUTO)],
)
def test_auto_degrades_to_the_only_transport(
    has_local: bool, has_cloud: bool, expected: ConnectionMode
) -> None:
    policy = RoutingPolicy(AUTO, has_local=has_local, has_cloud=has_cloud)
    assert policy.mode is expected
    assert policy.allow_cloud_retry_on_local_failure is (expected is AUTO)


def test_cloud_ws_setup_is_always_cloud_only() -> None:
    policy = RoutingPolicy.for_setup(SetupMethod.CLOUD_WS, AUTO, has_cloud=True)
    assert policy.mode is CLOUD_ONLY
    assert not policy.has_local
    assert policy.poll_transport(LinkState.LOCAL_OK) is TransportKind.CLOUD


def test_local_setup_keeps_the_mode() -> None:
    policy = RoutingPolicy.for_setup(SetupMethod.CLOUD_FETCH, AUTO, has_cloud=True)
    assert policy.mode is AUTO
    assert policy.has_local
    assert policy.has_cloud


@pytest.mark.parametrize(
    ("state", "ready"),
    [
        (LinkState.LOCAL_OK, True),
        (LinkState.LOCAL_DEGRADED, True),
        (LinkState.RECOVERING, True),
        (LinkState.CLOUD_FALLBACK, False),
        (LinkState.ADDRESS_LOST, False),
        (LinkState.NO_CREDENTIALS, False),
    ],
)
def test_auto_polls_local_only_in_local_states(state: LinkState, ready: bool) -> None:
    policy = RoutingPolicy(AUTO, has_local=True, has_cloud=True)
    assert policy.local_ready(state) is ready
    assert policy.poll_transport(state) is (TransportKind.LOCAL if ready else TransportKind.CLOUD)


def test_local_only_keeps_trying_local_until_credentials_are_missing() -> None:
    policy = RoutingPolicy(LOCAL_ONLY, has_local=True, has_cloud=False)
    assert policy.local_ready(LinkState.ADDRESS_LOST)
    assert not policy.local_ready(LinkState.NO_CREDENTIALS)
    assert policy.poll_transport(LinkState.NO_CREDENTIALS) is None


def test_command_prefers_local_then_cloud() -> None:
    policy = RoutingPolicy(AUTO, has_local=True, has_cloud=True)
    assert policy.command_transport(CMD, LinkState.LOCAL_OK, True, True) is TransportKind.LOCAL
    assert (
        policy.command_transport(CMD, LinkState.CLOUD_FALLBACK, True, True) is TransportKind.CLOUD
    )
    assert policy.command_transport(CMD, LinkState.LOCAL_OK, False, True) is TransportKind.CLOUD


@pytest.mark.parametrize(
    ("mode", "has_local", "has_cloud", "local_supports", "reason"),
    [
        (CLOUD_ONLY, False, True, False, NOT_SUPPORTED_CLOUD),
        (AUTO, True, True, True, LOCAL_UNAVAILABLE),
        (LOCAL_ONLY, True, False, False, CLOUD_DISABLED),
        (AUTO, True, True, False, NOT_SUPPORTED_CLOUD),
    ],
)
def test_command_without_a_route(
    mode: ConnectionMode, has_local: bool, has_cloud: bool, local_supports: bool, reason: str
) -> None:
    policy = RoutingPolicy(mode, has_local=has_local, has_cloud=has_cloud)
    with pytest.raises(NoRouteError) as err:
        policy.command_transport(CMD, LinkState.CLOUD_FALLBACK, local_supports, False)
    assert err.value.reason == reason
    assert err.value.command == CMD


def _health(clock: FakeClock, **kwargs: Any) -> HealthTracker:
    return HealthTracker(clock, jitter=0.0, rng=random.Random(0), **kwargs)


def test_health_rejects_bad_thresholds() -> None:
    with pytest.raises(ValueError, match="degrade_after <= open_after"):
        HealthTracker(FakeClock(), degrade_after=3, open_after=2)


def test_health_degrades_then_opens() -> None:
    clock = FakeClock()
    health = _health(clock)
    assert health.state is CircuitState.CLOSED
    health.record_failure(LocalTimeoutError())
    assert health.state is CircuitState.DEGRADED
    health.record_failure(LocalTimeoutError())
    health.record_failure(LocalTimeoutError())
    assert health.is_open
    assert health.state is CircuitState.OPEN
    assert health.next_probe_at == clock.t + 60.0


def test_health_probe_backoff_doubles_up_to_the_cap() -> None:
    clock = FakeClock()
    health = _health(clock, probe_initial=60.0, probe_max=200.0)
    health.trip()
    delays = []
    for _ in range(4):
        health.record_failure()
        assert health.next_probe_at is not None
        delays.append(health.next_probe_at - clock.t)
    assert delays == [120.0, 200.0, 200.0, 200.0]


def test_health_closes_after_two_probe_successes() -> None:
    clock = FakeClock()
    health = _health(clock)
    health.trip()
    clock.advance(60)
    assert health.probe_due
    assert health.state is CircuitState.HALF_OPEN
    health.record_success()
    assert health.is_open
    assert health.state is CircuitState.HALF_OPEN
    health.record_success()
    assert not health.is_open
    assert health.state is CircuitState.CLOSED


def test_health_failed_probe_resets_progress() -> None:
    health = _health(FakeClock())
    health.trip()
    health.record_success()
    health.record_failure()
    assert health.probe_successes == 0
    assert health.is_open


def test_health_counts_auth_failures_in_a_row() -> None:
    health = _health(FakeClock())
    health.record_failure(LocalAuthError())
    health.record_failure(LocalAuthError())
    assert health.consecutive_auth_failures == 2
    health.record_failure(LocalTimeoutError())
    assert health.consecutive_auth_failures == 0
    assert isinstance(health.last_error, LocalTimeoutError)


def test_health_request_probe_makes_it_due_now() -> None:
    health = _health(FakeClock())
    health.request_probe()  # closed: nothing to do
    assert health.next_probe_at is None
    health.trip()
    health.trip()  # already open: no-op
    assert not health.probe_due
    health.request_probe()
    assert health.probe_due
