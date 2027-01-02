"""In-memory fakes for the router's ports: no network, no Home Assistant."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from custom_components.kumo_comfort.pykumo2.domain.commands import Command
from custom_components.kumo_comfort.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.kumo_comfort.pykumo2.transport import LeaseReason, Node, TransportKind


class FakeClock:
    """Manual clock; now() and monotonic() move together."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeLocal:
    """Local transport: fetch/execute/probe succeed unless an error is queued."""

    kind = TransportKind.LOCAL

    def __init__(self, clock: FakeClock, units: Sequence[str] = ("S1",)) -> None:
        self.clock = clock
        self.units = set(units)
        self.fetch_error: Exception | None = None
        self.execute_error: Exception | None = None
        self.probe_result: bool | Exception = True
        self.fetches = 0
        self.executed: list[Command] = []
        self.probes = 0
        self.addresses: dict[str, str] = {}

    def supports(self, command: Command) -> bool:
        return True

    async def async_fetch(self, serial: str, nodes: frozenset[Node]) -> StatePatch:
        self.fetches += 1
        if self.fetch_error is not None:
            raise self.fetch_error
        return StatePatch(TransportKind.LOCAL, {"power": True}, self.clock.now())

    async def async_execute(self, serial: str, command: Command, state: DeviceState) -> None:
        if self.execute_error is not None:
            raise self.execute_error
        self.executed.append(command)

    async def async_probe(self, serial: str) -> bool:
        self.probes += 1
        if isinstance(self.probe_result, Exception):
            raise self.probe_result
        return self.probe_result

    def update_address(self, serial: str, address: str) -> None:
        self.addresses[serial] = address

    def has_unit(self, serial: str) -> bool:
        return serial in self.units

    async def async_close(self) -> None:
        return None


class FakeCloud:
    """Cloud transport recording fetches, commands and lease calls."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.fetch_error: Exception | None = None
        self.acquire_error: Exception | None = None
        self.release_error: Exception | None = None
        self.supported = True
        self.fetches = 0
        self.executed: list[Command] = []
        self.acquired: list[tuple[str, LeaseReason, bool]] = []
        self.released: list[tuple[str, LeaseReason]] = []
        self.profile_requests = 0
        self.status_requests: list[str] = []

    def supports(self, command: Command) -> bool:
        return self.supported

    async def async_fetch(self, serial: str, nodes: frozenset[Node]) -> StatePatch:
        self.fetches += 1
        if self.fetch_error is not None:
            raise self.fetch_error
        return StatePatch(TransportKind.CLOUD, {"power": False}, self.clock.now())

    async def async_execute(self, serial: str, command: Command, state: DeviceState) -> None:
        self.executed.append(command)

    async def async_acquire(
        self, serial: str, reason: LeaseReason, *, want_profile: bool = False
    ) -> None:
        if self.acquire_error is not None:
            raise self.acquire_error
        self.acquired.append((serial, reason, want_profile))

    async def async_release(self, serial: str, reason: LeaseReason) -> None:
        self.released.append((serial, reason))
        if self.release_error is not None:
            raise self.release_error

    async def async_request_profile(self, serial: str) -> None:
        self.profile_requests += 1

    async def async_request_status(self, serial: str) -> None:
        self.status_requests.append(serial)


@dataclass
class FakeUnit:
    address: str = "192.0.2.10"
    address_pinned: bool = False


@dataclass
class FakeRefresh:
    refreshed: Sequence[str] = ()
    error: str | None = None


@dataclass
class FakeCreds:
    """Credential store with a scripted refresh result."""

    units: dict[str, FakeUnit] = field(default_factory=lambda: {"S1": FakeUnit()})
    result: FakeRefresh = field(default_factory=FakeRefresh)
    refresh_calls: list[tuple[tuple[str, ...], str]] = field(default_factory=list)
    set_addresses: list[tuple[str, str]] = field(default_factory=list)

    def get(self, serial: str) -> FakeUnit | None:
        return self.units.get(serial)

    async def async_request_refresh(
        self, serials: Sequence[str], *, reason: str, force: bool = False
    ) -> FakeRefresh:
        self.refresh_calls.append((tuple(serials), reason))
        return self.result

    async def async_set_address(self, serial: str, address: str, *, pinned: bool = False) -> None:
        self.set_addresses.append((serial, address))
        self.units.setdefault(serial, FakeUnit()).address = address


class FakeScanner:
    """Subnet scan returning fixed IPs and serial matches."""

    def __init__(self, matches: dict[str, str] | None = None) -> None:
        self.matches = matches or {}
        self.error: Exception | None = None
        self.scans = 0

    async def scan(self, cidrs: Sequence[str]) -> list[str]:
        self.scans += 1
        if self.error is not None:
            raise self.error
        return sorted(set(self.matches.values())) or ["192.0.2.99"]

    async def match(self, ips: Sequence[str], serials: Sequence[str]) -> dict[str, str]:
        return {s: ip for s, ip in self.matches.items() if s in serials and ip in ips}


async def no_sleep(_seconds: float) -> None:
    """Cooldown timer that fires on the next loop turn."""
