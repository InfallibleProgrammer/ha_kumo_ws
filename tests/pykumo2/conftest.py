"""Fixtures shared by the pykumo2 tests."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from aiohttp import web

from .http_adapter import HttpAdapter

type StartAdapter = Callable[..., Awaitable[HttpAdapter]]


@pytest.fixture
def start_adapter(socket_enabled: None, aiohttp_server: Any) -> StartAdapter:
    """Start a fake adapter on this machine; takes the arguments of HttpAdapter."""

    async def _start(*args: Any, **kwargs: Any) -> HttpAdapter:
        adapter = HttpAdapter(*args, **kwargs)
        app = web.Application()
        app.router.add_put("/api", adapter.answer)
        server = await aiohttp_server(app)
        adapter.host, adapter.port = server.host, server.port
        return adapter

    return _start
