"""Setup keeps the refresh token from its latest sign-in."""

from unittest.mock import Mock, patch

import httpx

from custom_components.ha_kumo_ws.config_flow import KumoConfigFlow


async def test_setup_keeps_the_newest_refresh_token() -> None:
    issued: list[str] = []

    def kumo(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/login":
            issued.append(f"refresh-{len(issued)}")
            return httpx.Response(200, json={"token": {"access": "a", "refresh": issued[-1]}})
        if request.url.path == "/v3/sites/":
            return httpx.Response(200, json=[{"id": "site1", "name": "Home"}])
        return httpx.Response(200, json=[])

    flow = KumoConfigFlow()
    flow.hass = Mock()
    flow._login = {"username": "user@example.com", "password": "pw"}
    flow._site_ids = ["site1"]
    client = httpx.AsyncClient(transport=httpx.MockTransport(kumo))
    with patch("custom_components.ha_kumo_ws.config_flow.cloud_http_client", return_value=client):
        await flow._async_fetch_sites(flow._login)
        await flow._async_remote_sensor_units()  # signs in again to list the units

    assert len(issued) == 2
    assert flow._refresh_token == issued[-1]
