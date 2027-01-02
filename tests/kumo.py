"""A fake Kumo Cloud for tests that run inside Home Assistant."""

import base64
import json
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, ClassVar

import httpx

from custom_components.kumo_comfort.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.kumo_comfort.pykumo2.local.cn105.frames import build_cn105_frame

from .simulator import SimulatedUnit

USER, PASSWORD = "user@example.com", "pw"
SITE = "site-1234"
OFFICE, BEDROOM = "SERIAL-OFFICE", "SERIAL-BEDROOM"
# Made-up but well-formed local credentials.
LOCAL_PASSWORD, CRYPTO = "c2VjcmV0LWE=", "00112233445566778899"


def jwt(lifetime: float = 365 * 86400) -> str:
    def part(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"exp": time.time() + lifetime, "id": time.monotonic_ns()}
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


class FakeKumo:
    """Kumo Cloud with one site; `units` maps serial to name."""

    def __init__(self) -> None:
        self.units = {OFFICE: "Office", BEDROOM: "Bedroom"}
        self.adapter: dict[str, Any] = {
            "connected": True,
            "power": 1,
            "operationMode": "heat",
            "roomTemp": 20,
            "spHeat": 21,
            "spCool": 25,
            "fanSpeed": "auto",
        }
        self.simulated: dict[str, SimulatedUnit] = {}  # these answer instead of `adapter`
        self.issued: list[str] = []  # refresh tokens, oldest first
        self.commands: list[dict[str, Any]] = []
        self.relayed: list[dict[str, Any]] = []  # commands passed on to the adapter
        self.models: dict[str, str] = {}
        self.crypto: dict[str, str] = {}  # crypto serials, part of the local credentials
        self.gives_refresh_token = True
        self.garbled_refresh = False  # refreshing answers 200 without any tokens
        self.down = False
        self.live = True  # the push socket is connected
        self.headers: dict[str, str] = {}  # sent with the zones
        self.zone_reads = 0
        self.command_status = 200
        self.listener: Callable[[str, dict[str, Any]], None] | None = None

    def push(self, serial: str, event: str = "device_update", **payload: Any) -> None:
        """Deliver an event over the push socket."""
        assert self.listener is not None
        self.listener(event, {"deviceSerial": serial, **payload})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v3/refresh" and self.garbled_refresh:
            return httpx.Response(200, content=b"<html>Maintenance</html>")
        if path == "/v3/refresh":
            return httpx.Response(200, json=self._tokens())
        if self.down:
            return httpx.Response(503)
        if path == "/v3/login":
            if json.loads(request.content)["password"] != PASSWORD:
                return httpx.Response(403)
            return httpx.Response(200, json={"token": self._tokens()})
        if path == "/v3/sites/":
            return httpx.Response(200, json=[{"id": SITE, "name": "Home"}])
        if path == f"/v3/sites/{SITE}/zones":
            self.zone_reads += 1
            zones = [
                {"name": name, "adapter": {"deviceSerial": serial, **self._status(serial)}}
                for serial, name in self.units.items()
            ]
            return httpx.Response(200, json=zones, headers=self.headers)
        if path == "/v3/devices/send-command":
            body = json.loads(request.content)
            self.commands.append(body)
            if self.command_status == 200 and body["deviceSerial"] in self.simulated:
                self.simulated[body["deviceSerial"]].command(body["commands"])
            return httpx.Response(self.command_status, json={})
        if path.endswith("/relay-command"):
            self.relayed.append(json.loads(request.content))
            return httpx.Response(200, json={})
        if path.endswith("/status"):
            serial = path.split("/")[-2]
            crypto = self.crypto.get(serial)
            return httpx.Response(200, json={"cryptoSerial": crypto} if crypto else {})
        model = self.models.get(path.removeprefix("/v3/devices/"))
        return httpx.Response(200, json={"modelNumber": model} if model else {})

    def _status(self, serial: str) -> dict[str, Any]:
        unit = self.simulated.get(serial)
        return self.adapter if unit is None else unit.message()

    def _tokens(self) -> dict[str, str]:
        self.issued.append(jwt())
        tokens = {"access": jwt(1200), "refresh": self.issued[-1]}
        return tokens if self.gives_refresh_token else {"access": tokens["access"]}


def credentials(serial: str, address: str = "192.0.2.10") -> UnitCredentials:
    return UnitCredentials(serial, Secret(LOCAL_PASSWORD), Secret(CRYPTO), address=address)


class FakeAdapter:
    """Stands in for LocalUnitClient: one Wi-Fi adapter that applies what it is sent."""

    DEFAULTS: ClassVar[dict[str, Any]] = {
        "mode": "heat",
        "roomTemp": 20,
        "spHeat": 21,
        "spCool": 25,
        "fanSpeed": "auto",
        "tempSource": "returnair",
    }

    def __init__(self, address: str, creds: UnitCredentials) -> None:
        self.address = address
        self.credentials = creds
        self.sent: list[dict[str, Any]] = []
        self.requests: list[str] = []
        self.status = dict(self.DEFAULTS)
        self.sensors: dict[str, dict[str, Any]] = {}  # paired wireless sensors by slot
        self.cn105: dict[int, bytes] = {}  # reply payload by info code; others are refused
        self.reply = ""
        self.error: Exception | None = None  # raised by every call while set
        self.reads: list[str] = []
        self.closed = False

    def set_address(self, address: str) -> None:
        self.address = address

    def set_credentials(self, creds: UnitCredentials) -> None:
        """Any credentials work."""
        self.credentials = creds

    @asynccontextmanager
    async def cycle(self) -> AsyncIterator[None]:
        yield

    async def request(self, body: bytes) -> dict[str, Any]:
        self.requests.append(body.decode())
        self._check()
        settings = json.loads(body)["c"].get("indoorUnit", {}).get("settings")
        if settings is not None:
            return self._raw_frame(settings["rawITPFrame"])
        return {"r": {"indoorUnit": {"status": dict(self.status)}}}

    async def send(self, body: bytes) -> dict[str, Any]:
        self._check()
        ((node, change),) = json.loads(body)["c"].items()
        self.sent.append(change["status"])
        if node == "indoorUnit":
            self.status.update(change["status"])
        return {"r": {}}

    async def retrieve(self, path: Sequence[str], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        self._check()
        self.reads.append(path[-1])
        nodes = {"status": self.status, "profile": {"hasModeHeat": True, "numberOfFanSpeeds": 5}}
        node: Any = dict(nodes.get(path[-1], {})) if path[0] == "indoorUnit" else {}
        if path[0] == "sensors":
            node = dict(self.sensors.get(path[1], {}))
        for key in reversed(path):
            node = {key: node}
        return {"r": node}

    async def aclose(self) -> None:
        self.closed = True

    def _check(self) -> None:
        if self.error is not None:
            raise self.error

    def _raw_frame(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Take a CN105 request, or hand over the reply to the last one."""
        if not request:
            frame = {"frame": self.reply}
            return {"r": {"indoorUnit": {"settings": {"rawITPFrame": frame}}}}
        code = bytes.fromhex(request["frame"])[5]
        if code not in self.cn105:
            return {}
        self.reply = build_cn105_frame(0x62, bytes([code]) + self.cn105[code]).hex()
        return {"r": {}}
