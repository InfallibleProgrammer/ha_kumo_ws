"""A fake Wi-Fi adapter that answers real HTTP requests.

It is written from this integration's code and pykumo, not from recorded traffic (see #26).
"""

import asyncio
import json
from collections.abc import Iterable
from typing import Any

from aiohttp import web

from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.local.signing import compute_token

SERIAL = "1234P567890ABCD"
CREDS = UnitCredentials(SERIAL, Secret("cGFzc3dvcmQ="), Secret("0123456789abcdef01"))
OTHER_CREDS = UnitCredentials("OTHER", Secret("b3RoZXI="), Secret("ffffffffffffffffff"))

BUSY = {"_api_error": "serializer_error"}
REJECTED = {"_api_error": "device_authentication_error"}
DROP = "drop"  # closes the connection without a reply
HANG = "hang"  # replies too late for a client with SHORT timeouts
SHORT = (1.0, 0.05)

type Reply = dict[str, Any] | bytes | str | int


class HttpAdapter:
    """Gives the queued replies first, then answers every signed request with ``nodes``."""

    def __init__(
        self,
        replies: Iterable[Reply] = (),
        *,
        nodes: dict[str, Any] | None = None,
        creds: UnitCredentials = CREDS,
    ) -> None:
        self.host = ""
        self.port = 0
        self.replies = list(replies)
        self.nodes = nodes or {}
        self.creds = creds
        self.requests: list[Any] = []
        self.connections: list[Any] = []  # the connection each request came in on

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    async def answer(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.requests.append(json.loads(body)["c"])
        self.connections.append(request.transport)
        reply: Reply = self.replies.pop(0) if self.replies else self._signed(request, body)
        if reply == DROP:
            assert request.transport is not None
            request.transport.close()
        if reply == HANG:
            await asyncio.sleep(SHORT[1] * 4)
        if isinstance(reply, int):
            return web.Response(status=reply, body=b'{"r":{}}')
        raw = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        return web.Response(body=raw)

    def _signed(self, request: web.Request, body: bytes) -> dict[str, Any]:
        token = compute_token(self.creds.password_bytes(), self.creds.crypto_bytes(), body)
        return {"r": self.nodes} if request.query["m"] == token else REJECTED
