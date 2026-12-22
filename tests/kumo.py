"""A fake Kumo Cloud for tests that run inside Home Assistant."""

import base64
import json
import time
from typing import Any

import httpx

USER, PASSWORD = "user@example.com", "pw"
SITE = "site-1234"
OFFICE, BEDROOM = "SERIAL-OFFICE", "SERIAL-BEDROOM"
# Made-up but well-formed local credentials.
LOCAL_PASSWORD, CRYPTO = "c2VjcmV0LWE=", "00112233445566778899"


def jwt(lifetime: float = 86400) -> str:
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
        self.issued: list[str] = []  # refresh tokens, oldest first
        self.commands: list[dict[str, Any]] = []
        self.down = False
        self.command_status = 200

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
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
            zones = [
                {"name": name, "adapter": {"deviceSerial": serial, **self.adapter}}
                for serial, name in self.units.items()
            ]
            return httpx.Response(200, json=zones)
        if path == "/v3/devices/send-command":
            self.commands.append(json.loads(request.content))
            return httpx.Response(self.command_status, json={})
        return httpx.Response(200, json={})

    def _tokens(self) -> dict[str, str]:
        self.issued.append(jwt())
        return {"access": jwt(1200), "refresh": self.issued[-1]}
