"""CloudLeaseManager cooldown/backoff and AddressResolver rescans."""

import asyncio
import logging

import pytest

from custom_components.ha_kumo_ws.pykumo2.errors import CloudError, LocalTimeoutError
from custom_components.ha_kumo_ws.pykumo2.routing.address import AddressResolver
from custom_components.ha_kumo_ws.pykumo2.routing.session_manager import CloudLeaseManager
from custom_components.ha_kumo_ws.pykumo2.transport import LeaseReason

from .fakes import FakeClock, FakeCloud, FakeCreds, FakeLocal, FakeScanner, FakeUnit

FALLBACK, CLOUD_ONLY = LeaseReason.FALLBACK, LeaseReason.CLOUD_ONLY


class Gate:
    """Cooldown sleep that waits until the test opens it."""

    def __init__(self) -> None:
        self.event = asyncio.Event()

    async def __call__(self, _seconds: float) -> None:
        await self.event.wait()


async def _turns(n: int = 3) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


def _leases(gate: Gate | None = None) -> tuple[FakeClock, FakeCloud, CloudLeaseManager]:
    clock = FakeClock()
    cloud = FakeCloud(clock)
    return clock, cloud, CloudLeaseManager(cloud, clock, cooldown=600, sleep=gate or Gate())


async def test_fallback_lease_is_acquired_once() -> None:
    _clock, cloud, leases = _leases()
    await leases.async_enter_fallback("S1", want_profile=True)
    await leases.async_enter_fallback("S1")
    assert cloud.acquired == [("S1", FALLBACK, True)]
    assert leases.leased == frozenset({"S1"})


async def test_leaving_fallback_releases_after_the_cooldown() -> None:
    gate = Gate()
    clock, cloud, leases = _leases(gate)
    await leases.async_enter_fallback("S1")
    await leases.async_leave_fallback("S1")
    await leases.async_leave_fallback("S1")  # already pending: no second timer
    assert leases.release_pending("S1")
    assert leases.release_at("S1") == clock.t + 600
    assert cloud.released == []
    gate.event.set()
    await _turns()
    assert cloud.released == [("S1", FALLBACK)]
    assert not leases.is_leased("S1")
    assert leases.release_at("S1") is None


async def test_reentering_during_the_cooldown_keeps_the_lease() -> None:
    gate = Gate()
    _clock, cloud, leases = _leases(gate)
    await leases.async_enter_fallback("S1")
    await leases.async_leave_fallback("S1")
    await leases.async_enter_fallback("S1")
    assert not leases.release_pending("S1")
    gate.event.set()
    await _turns()
    assert cloud.released == []
    assert cloud.acquired == [("S1", FALLBACK, False)]


async def test_permanent_lease_replaces_fallback() -> None:
    _clock, cloud, leases = _leases()
    await leases.async_enter_fallback("S1")
    await leases.async_hold_permanent("S1")
    await leases.async_hold_permanent("S1")
    assert cloud.acquired == [("S1", FALLBACK, False), ("S1", CLOUD_ONLY, False)]
    assert cloud.released == [("S1", FALLBACK)]
    await leases.async_leave_fallback("S1")  # not a fallback lease: ignored
    assert not leases.release_pending("S1")


async def test_failed_acquire_backs_off_and_doubles() -> None:
    clock, cloud, leases = _leases()
    cloud.acquire_error = CloudError("socket down")
    with pytest.raises(CloudError):
        await leases.async_enter_fallback("S1")
    assert leases.retry_at("S1") == clock.t + 30

    # Inside the backoff window: no call to the cloud at all.
    cloud.acquire_error = None
    await leases.async_enter_fallback("S1")
    assert cloud.acquired == []
    assert not leases.is_leased("S1")

    clock.advance(30)
    cloud.acquire_error = CloudError("still down")
    with pytest.raises(CloudError):
        await leases.async_enter_fallback("S1")
    assert leases.retry_at("S1") == clock.t + 60

    clock.advance(60)
    cloud.acquire_error = None
    await leases.async_enter_fallback("S1")
    assert leases.is_leased("S1")
    assert leases.retry_at("S1") is None


async def test_release_errors_are_not_raised() -> None:
    _clock, cloud, leases = _leases()
    await leases.async_enter_fallback("S1")
    await leases.async_hold_permanent("S2")
    cloud.release_error = CloudError("gone")
    await leases.async_close()
    assert sorted(cloud.released) == [("S1", FALLBACK), ("S2", CLOUD_ONLY)]
    assert leases.leased == frozenset()


async def test_close_cancels_pending_releases() -> None:
    _clock, cloud, leases = _leases()
    await leases.async_enter_fallback("S1")
    await leases.async_leave_fallback("S1")
    await leases.async_close()
    assert not leases.release_pending("S1")
    assert cloud.released == [("S1", FALLBACK)]


def _resolver(
    matches: dict[str, str] | None = None, cidrs: list[str] | None = None
) -> tuple[FakeClock, FakeLocal, FakeCreds, FakeScanner, AddressResolver]:
    clock = FakeClock()
    local = FakeLocal(clock)
    creds = FakeCreds()
    scanner = FakeScanner(matches)
    resolver = AddressResolver(
        creds,
        local,
        scanner,
        clock,
        cidrs_provider=lambda: ["192.0.2.0/24"] if cidrs is None else cidrs,
    )
    return clock, local, creds, scanner, resolver


async def test_pinned_address_is_never_rescanned() -> None:
    _clock, _local, creds, scanner, resolver = _resolver()
    creds.units["S1"] = FakeUnit("192.0.2.5", address_pinned=True)
    resolver.mark_lost("S1")
    assert await resolver.async_resolve("S1") == "192.0.2.5"
    assert scanner.scans == 0
    assert resolver.lost == frozenset()


async def test_dhcp_hint_is_tried_first() -> None:
    _clock, local, creds, scanner, resolver = _resolver()
    resolver.note_dhcp("S1", "192.0.2.30")
    assert await resolver.async_resolve("S1") == "192.0.2.30"
    assert creds.set_addresses == [("S1", "192.0.2.30")]
    assert local.addresses["S1"] == "192.0.2.30"
    assert scanner.scans == 0


async def test_failed_hint_restores_the_old_address_and_rescans() -> None:
    _clock, local, creds, scanner, resolver = _resolver({"S1": "192.0.2.40"})
    local.probe_result = LocalTimeoutError()
    resolver.note_dhcp("S1", "192.0.2.30")
    resolver.mark_lost("S1")
    assert await resolver.async_resolve("S1") == "192.0.2.40"
    assert scanner.scans == 1
    assert creds.set_addresses == [("S1", "192.0.2.40")]
    assert local.addresses["S1"] == "192.0.2.40"
    assert resolver.lost == frozenset()


async def test_rescan_does_not_log_the_whole_serial(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, "custom_components.ha_kumo_ws")
    serial = "12Z34P567F100123A"
    _clock, _local, _creds, _scanner, resolver = _resolver({serial: "192.0.2.40"})
    resolver.mark_lost(serial)
    await resolver.async_resolve(serial)
    assert "Rescan matched ['…123A']" in caplog.text
    assert serial not in caplog.text


async def test_rescans_are_rate_limited_and_shared() -> None:
    clock, _local, _creds, scanner, resolver = _resolver({"S1": "192.0.2.40", "S2": "192.0.2.41"})
    resolver.mark_lost("S1")
    resolver.mark_lost("S2")
    one, two = await asyncio.gather(resolver.async_resolve("S1"), resolver.async_resolve("S2"))
    assert (one, two) == ("192.0.2.40", "192.0.2.41")
    assert scanner.scans == 1  # both waited on the same scan

    resolver.mark_lost("S1")
    await resolver.async_resolve("S1")
    assert scanner.scans == 1  # inside the 15 min window: cached result

    clock.advance(900)
    await resolver.async_resolve("S1")
    assert scanner.scans == 2


async def test_scan_errors_and_missing_subnets_find_nothing() -> None:
    _clock, _local, creds, scanner, resolver = _resolver({"S1": "192.0.2.40"})
    scanner.error = OSError("no route")
    resolver.mark_lost("S1")
    assert await resolver.async_resolve("S1") is None
    assert creds.set_addresses == []

    *_, empty = _resolver({"S1": "192.0.2.40"}, cidrs=[])
    empty.mark_lost("S1")
    assert await empty.async_resolve("S1") is None
    await empty.async_close()
