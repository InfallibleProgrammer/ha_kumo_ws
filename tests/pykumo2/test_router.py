"""DeviceLink: local/cloud routing, failover, recovery and the cloud backstop."""

import asyncio
import random
from collections.abc import Awaitable, Callable

import pytest

from custom_components.kumo_comfort.pykumo2.domain.commands import CommandValidator, SetPower
from custom_components.kumo_comfort.pykumo2.domain.enums import ConnectionMode, LinkState
from custom_components.kumo_comfort.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.kumo_comfort.pykumo2.errors import (
    CloudError,
    CredentialsMissingError,
    LocalAuthError,
    LocalProtocolError,
    LocalTimeoutError,
)
from custom_components.kumo_comfort.pykumo2.routing.address import AddressResolver
from custom_components.kumo_comfort.pykumo2.routing.health import HealthTracker
from custom_components.kumo_comfort.pykumo2.routing.policy import RoutingPolicy
from custom_components.kumo_comfort.pykumo2.routing.router import DeviceLink
from custom_components.kumo_comfort.pykumo2.routing.session_manager import CloudLeaseManager
from custom_components.kumo_comfort.pykumo2.transport import LeaseReason, TransportKind

from .fakes import (
    FakeClock,
    FakeCloud,
    FakeCreds,
    FakeLocal,
    FakeRefresh,
    FakeScanner,
    no_sleep,
)

NODES = frozenset({"status"})


async def _never(_seconds: float) -> None:
    await asyncio.Event().wait()


STATE = DeviceState("S1", power=False)
ON = SetPower(True)


class Rig:
    """A DeviceLink wired to fakes."""

    def __init__(
        self,
        mode: ConnectionMode = ConnectionMode.AUTO,
        *,
        has_local: bool = True,
        has_cloud: bool = True,
        units: tuple[str, ...] = ("S1",),
        with_addresses: bool = False,
        cooldown: Callable[[float], Awaitable[None]] = no_sleep,
    ) -> None:
        self.clock = FakeClock()
        self.local = FakeLocal(self.clock, units)
        self.cloud = FakeCloud(self.clock)
        self.creds = FakeCreds()
        self.scanner = FakeScanner()
        self.leases = CloudLeaseManager(self.cloud, self.clock, sleep=cooldown)
        self.addresses = (
            AddressResolver(
                self.creds,
                self.local,
                self.scanner,
                self.clock,
                cidrs_provider=lambda: ["192.0.2.0/24"],
            )
            if with_addresses
            else None
        )
        self.link = DeviceLink(
            "S1",
            policy=RoutingPolicy(mode, has_local=has_local, has_cloud=has_cloud),
            health=HealthTracker(self.clock, jitter=0.0, rng=random.Random(0)),
            local=self.local,
            cloud=self.cloud,
            creds=self.creds,
            addresses=self.addresses,
            leases=self.leases,
            clock=self.clock,
            validator=CommandValidator(),
        )
        self.states: list[LinkState] = []
        self.link.add_listener(self.states.append)

    async def fail_local(self, error: Exception, times: int = 3) -> None:
        self.local.fetch_error = error
        for _ in range(times):
            await self.link.async_poll(NODES)

    async def settle(self) -> None:
        await self.link.async_drain()
        for _ in range(3):
            await asyncio.sleep(0)


def test_link_requires_the_transports_its_policy_uses() -> None:
    clock = FakeClock()
    with pytest.raises(ValueError, match="no local transport given"):
        DeviceLink(
            "S1",
            policy=RoutingPolicy(ConnectionMode.AUTO, has_local=True, has_cloud=True),
            health=HealthTracker(clock),
            local=None,
            cloud=FakeCloud(clock),
            creds=None,
            addresses=None,
            leases=None,
            clock=clock,
            validator=CommandValidator(),
        )


async def test_auto_polls_local_and_tags_the_link_state() -> None:
    rig = Rig()
    await rig.link.async_start()
    patch = await rig.link.async_poll(NODES)
    assert patch.source is TransportKind.LOCAL
    assert patch.values == {"power": True, "link_state": LinkState.LOCAL_OK}
    assert rig.cloud.acquired == []
    assert rig.link.active_transport is TransportKind.LOCAL


async def test_one_failure_degrades_without_touching_the_cloud() -> None:
    rig = Rig()
    await rig.link.async_start()
    await rig.fail_local(LocalProtocolError(), times=1)
    assert rig.link.state is LinkState.LOCAL_DEGRADED
    assert rig.cloud.acquired == []
    rig.local.fetch_error = None
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.LOCAL_OK


async def test_three_failures_fall_back_to_a_cloud_lease() -> None:
    rig = Rig()
    await rig.link.async_start()
    await rig.fail_local(LocalProtocolError())
    assert rig.link.state is LinkState.CLOUD_FALLBACK
    assert rig.cloud.acquired == [("S1", LeaseReason.FALLBACK, False)]
    assert rig.link.active_transport is TransportKind.CLOUD

    # The socket pushes state; polls stay empty until the backstop is due.
    polls_before = rig.local.fetches
    patch = await rig.link.async_poll(NODES)
    assert patch.values == {"link_state": LinkState.CLOUD_FALLBACK}
    assert rig.local.fetches == polls_before
    assert rig.cloud.fetches == 0


async def test_timeouts_mean_the_address_was_lost_and_trigger_a_rescan() -> None:
    rig = Rig(with_addresses=True)
    rig.scanner.matches = {"S1": "192.0.2.20"}
    await rig.link.async_start()
    await rig.fail_local(LocalTimeoutError())
    assert rig.link.state is LinkState.ADDRESS_LOST
    await rig.settle()
    # The rescan found a new address, saved it, and the probe started recovery.
    assert ("S1", "192.0.2.20") in rig.creds.set_addresses
    assert rig.local.addresses["S1"] == "192.0.2.20"
    assert rig.local.probes == 1


async def test_rejected_signatures_mean_stale_credentials_and_trigger_a_refresh() -> None:
    rig = Rig()
    rig.creds.result = FakeRefresh(refreshed=["S1"])
    await rig.link.async_start()
    await rig.fail_local(LocalAuthError())
    assert rig.link.state is LinkState.AUTH_STALE
    await rig.settle()
    assert rig.creds.refresh_calls == [(("S1",), "auth_stale")]
    assert rig.link.refresh_error is None
    assert rig.local.probes == 1  # probed with the new credentials


async def test_failed_refresh_is_reported() -> None:
    rig = Rig()
    rig.creds.result = FakeRefresh(error="cloud_unreachable")
    await rig.link.async_start()
    await rig.fail_local(LocalAuthError())
    await rig.settle()
    assert rig.link.refresh_error == "cloud_unreachable"
    assert rig.local.probes == 0


async def test_recovery_takes_two_probes_then_releases_the_lease() -> None:
    rig = Rig()
    await rig.link.async_start()
    await rig.fail_local(LocalProtocolError())
    rig.local.fetch_error = None

    rig.clock.advance(60)
    await rig.link.async_poll(NODES)  # first good probe: still open
    assert rig.local.probes == 1
    assert rig.link.state is LinkState.CLOUD_FALLBACK

    rig.clock.advance(60)
    patch = await rig.link.async_poll(NODES)  # second good probe: back to local
    assert rig.local.probes == 2
    assert patch.source is TransportKind.LOCAL
    assert rig.link.state is LinkState.RECOVERING

    await rig.settle()  # cooldown elapses, lease released
    assert rig.cloud.released == [("S1", LeaseReason.FALLBACK)]
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.LOCAL_OK
    assert rig.states == [
        LinkState.LOCAL_DEGRADED,
        LinkState.CLOUD_FALLBACK,
        LinkState.RECOVERING,
        LinkState.LOCAL_OK,
    ]


async def test_failure_while_recovering_trips_straight_back_to_fallback() -> None:
    rig = Rig(cooldown=_never)
    await rig.link.async_start()
    await rig.fail_local(LocalProtocolError())
    rig.local.fetch_error = None
    for _ in range(2):
        rig.clock.advance(60)
        await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.RECOVERING
    await rig.fail_local(LocalProtocolError(), times=1)
    assert rig.link.state is LinkState.CLOUD_FALLBACK
    await rig.link.async_close()


async def test_auto_command_retries_on_cloud_when_local_fails() -> None:
    rig = Rig()
    await rig.link.async_start()
    rig.local.execute_error = LocalTimeoutError()
    kind = await rig.link.async_execute(ON, STATE)
    assert kind is TransportKind.CLOUD
    assert rig.cloud.executed == [ON]
    assert rig.link.state is LinkState.LOCAL_DEGRADED


async def test_local_only_command_failure_is_raised() -> None:
    rig = Rig(ConnectionMode.LOCAL_ONLY, has_cloud=False)
    await rig.link.async_start()
    rig.local.execute_error = LocalTimeoutError()
    with pytest.raises(LocalTimeoutError):
        await rig.link.async_execute(ON, STATE)
    assert rig.cloud.executed == []


async def test_local_only_poll_failure_is_raised() -> None:
    rig = Rig(ConnectionMode.LOCAL_ONLY, has_cloud=False)
    await rig.link.async_start()
    rig.local.fetch_error = LocalProtocolError()
    with pytest.raises(LocalProtocolError):
        await rig.link.async_poll(NODES)


async def test_local_only_without_credentials_raises() -> None:
    rig = Rig(ConnectionMode.LOCAL_ONLY, has_cloud=False, units=())
    await rig.link.async_start()
    assert rig.link.state is LinkState.NO_CREDENTIALS
    with pytest.raises(CredentialsMissingError):
        await rig.link.async_poll(NODES)
    rig.local.units.add("S1")
    await rig.link.async_on_credentials_changed()
    assert rig.link.state is LinkState.LOCAL_OK


async def test_successful_local_command() -> None:
    rig = Rig()
    await rig.link.async_start()
    assert await rig.link.async_execute(ON, STATE) is TransportKind.LOCAL
    assert rig.local.executed == [ON]


async def test_auto_without_credentials_uses_the_cloud_until_they_arrive() -> None:
    rig = Rig(units=())
    await rig.link.async_start()
    assert rig.link.state is LinkState.NO_CREDENTIALS
    assert rig.cloud.acquired == [("S1", LeaseReason.FALLBACK, False)]

    rig.local.units.add("S1")
    await rig.link.async_poll(NODES)  # credentials arrived: probe once
    assert rig.local.probes == 1
    assert rig.link.state is LinkState.CLOUD_FALLBACK


async def test_cloud_only_holds_a_permanent_lease_and_backstops() -> None:
    rig = Rig(ConnectionMode.CLOUD_ONLY, has_local=False)
    await rig.link.async_start()
    assert rig.link.state is LinkState.CLOUD_ONLY
    assert rig.cloud.acquired == [("S1", LeaseReason.CLOUD_ONLY, False)]

    assert (await rig.link.async_poll(NODES)).values == {"link_state": LinkState.CLOUD_ONLY}
    assert rig.cloud.fetches == 0

    rig.clock.advance(300)
    patch = await rig.link.async_poll(NODES)
    assert rig.cloud.fetches == 1
    assert patch.values == {"power": False, "link_state": LinkState.CLOUD_ONLY}

    # A push resets the backstop; request_backstop forces one.
    rig.clock.advance(299)
    rig.link.on_push(StatePatch(TransportKind.CLOUD, {}, rig.clock.now()))
    rig.clock.advance(299)
    await rig.link.async_poll(NODES)
    assert rig.cloud.fetches == 1
    rig.link.request_backstop()
    await rig.link.async_poll(NODES)
    assert rig.cloud.fetches == 2
    assert await rig.link.async_execute(ON, STATE) is TransportKind.CLOUD


async def test_backstop_runs_every_minute_without_live_updates() -> None:
    rig = Rig(ConnectionMode.CLOUD_ONLY, has_local=False)
    await rig.link.async_start()
    rig.cloud.live = False
    for fetches in (1, 2, 3):
        rig.clock.advance(59.1)  # Home Assistant's 60 s timer can run early
        await rig.link.async_poll(NODES)
        assert rig.cloud.fetches == fetches
    rig.clock.advance(30)
    await rig.link.async_poll(NODES)
    assert rig.cloud.fetches == 3

    rig.cloud.live = True
    rig.clock.advance(200)
    await rig.link.async_poll(NODES)
    assert rig.cloud.fetches == 3


async def test_failed_backstop_keeps_state_and_waits_another_interval() -> None:
    rig = Rig(ConnectionMode.CLOUD_ONLY, has_local=False)
    await rig.link.async_start()
    rig.cloud.fetch_error = CloudError("boom")
    rig.clock.advance(900)
    patch = await rig.link.async_poll(NODES)
    assert patch.values == {"link_state": LinkState.CLOUD_ONLY}
    await rig.link.async_poll(NODES)
    assert rig.cloud.fetches == 1
    rig.cloud.fetch_error = None
    rig.clock.advance(900)
    assert "power" in (await rig.link.async_poll(NODES)).values


async def test_cloud_lease_failure_does_not_break_polling() -> None:
    rig = Rig(ConnectionMode.CLOUD_ONLY, has_local=False)
    rig.cloud.acquire_error = CloudError("socket down")
    await rig.link.async_start()
    assert not rig.leases.is_leased("S1")
    rig.clock.advance(900)
    rig.cloud.acquire_error = None
    await rig.link.async_poll(NODES)
    assert rig.leases.is_leased("S1")


async def test_profile_is_requested_again_with_backoff() -> None:
    rig = Rig(ConnectionMode.CLOUD_ONLY, has_local=False)
    rig.link.need_profile = True
    await rig.link.async_start()
    assert rig.cloud.acquired == [("S1", LeaseReason.CLOUD_ONLY, True)]
    await rig.link.async_poll(NODES)
    assert rig.cloud.profile_requests == 0
    rig.clock.advance(60)
    await rig.link.async_poll(NODES)
    assert rig.cloud.profile_requests == 1
    rig.clock.advance(60)
    await rig.link.async_poll(NODES)
    assert rig.cloud.profile_requests == 1  # next retry waits 120 s
    rig.link.on_push(StatePatch(TransportKind.CLOUD, {"capabilities": {}}, rig.clock.now()))
    assert not rig.link.need_profile


async def test_address_change_probes_while_in_fallback() -> None:
    rig = Rig()
    await rig.link.async_start()
    await rig.link.async_on_address_changed()  # local OK: nothing to do
    assert rig.local.probes == 0
    await rig.fail_local(LocalProtocolError())
    rig.local.fetch_error = None
    await rig.link.async_on_address_changed()
    await rig.link.async_on_credentials_changed()
    assert rig.local.probes == 2


async def test_close_releases_the_lease_and_stops_polling() -> None:
    rig = Rig()
    await rig.link.async_start()
    await rig.fail_local(LocalProtocolError())
    await rig.link.async_close()
    assert rig.cloud.released == [("S1", LeaseReason.FALLBACK)]
    fetches = rig.local.fetches
    await rig.link.async_poll(NODES)
    assert rig.local.fetches == fetches


async def test_listener_can_be_removed() -> None:
    rig = Rig()
    seen: list[LinkState] = []
    remove = rig.link.add_listener(seen.append)
    remove()
    remove()
    await rig.link.async_start()
    await rig.fail_local(LocalProtocolError(), times=1)
    assert seen == []
    assert rig.states == [LinkState.LOCAL_DEGRADED]


async def test_local_only_recovers_once_credentials_arrive() -> None:
    rig = Rig(ConnectionMode.LOCAL_ONLY, has_cloud=False, units=())
    await rig.link.async_start()
    with pytest.raises(CredentialsMissingError):
        await rig.link.async_poll(NODES)
    rig.local.units.add("S1")
    await rig.link.async_on_credentials_changed()
    assert rig.link.state is LinkState.LOCAL_OK
    assert (await rig.link.async_poll(NODES)).source is TransportKind.LOCAL


@pytest.mark.parametrize(
    ("first", "state"),
    [
        (LocalAuthError("no"), LinkState.AUTH_STALE),
        (LocalTimeoutError("no"), LinkState.ADDRESS_LOST),
        (LocalProtocolError("odd"), LinkState.LOCAL_DEGRADED),
    ],
)
async def test_local_only_keeps_the_known_cause_of_an_outage(
    first: Exception, state: LinkState
) -> None:
    rig = Rig(ConnectionMode.LOCAL_ONLY, has_cloud=False)
    await rig.link.async_start()
    for error in (first, first, first, LocalProtocolError("odd")):
        rig.local.fetch_error = error
        with pytest.raises(type(error)):
            await rig.link.async_poll(NODES)
    assert rig.link.state is state
    assert rig.creds.refresh_calls == []  # there is no cloud to ask


async def test_unexpected_refresh_error_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    rig = Rig()
    await rig.link.async_start()

    async def fail(*_args: object, **_kwargs: object) -> FakeRefresh:
        raise RuntimeError("bug")

    rig.creds.async_request_refresh = fail  # type: ignore[method-assign]
    await rig.fail_local(LocalAuthError("no"))
    await rig.settle()
    assert rig.link.state is LinkState.AUTH_STALE
    assert "Background task for …S1 failed" in caplog.text


async def test_failed_profile_request_is_tried_again() -> None:
    rig = Rig(ConnectionMode.CLOUD_ONLY, has_local=False)
    rig.link.need_profile = True
    calls: list[str] = []

    async def fail(serial: str) -> None:
        calls.append(serial)
        raise CloudError("no")

    rig.cloud.async_request_profile = fail  # type: ignore[method-assign]
    await rig.link.async_start()
    for _ in range(6):
        rig.clock.advance(3600)
        await rig.link.async_poll(NODES)
    assert len(calls) > 1
