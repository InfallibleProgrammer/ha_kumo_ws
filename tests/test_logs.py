"""Logs are shared in bug reports, so they must not contain full serial numbers."""

import logging

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.ha_kumo_ws.pykumo2.errors import LocalTimeoutError

from .conftest import Setup, pass_time
from .kumo import BEDROOM, OFFICE, SITE, USER, FakeAdapter, FakeKumo


async def _heat_both_to(hass: HomeAssistant, temperature: float) -> None:
    for name in ("office", "bedroom"):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": f"climate.{name}", "temperature": temperature},
            blocking=True,
        )


async def test_debug_log_has_no_full_serial_numbers(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    kumo: FakeKumo,
    adapters: dict[str, FakeAdapter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One local and one cloud unit, working and then failing."""
    caplog.set_level(logging.DEBUG, "custom_components.ha_kumo_ws")
    entry = await setup(OFFICE)
    await _heat_both_to(hass, 23)
    kumo.push(BEDROOM, spHeat=23)
    adapters[OFFICE].error = LocalTimeoutError("no answer")
    await _heat_both_to(hass, 22)
    for _ in range(4):
        await pass_time(hass, freezer, 61)
    kumo.down = True
    kumo.command_status = 503
    with pytest.raises(HomeAssistantError):
        await _heat_both_to(hass, 21)
    for _ in range(4):
        await pass_time(hass, freezer, 301)
    await hass.config_entries.async_unload(entry.entry_id)

    ours = [r for r in caplog.records if r.name.startswith("custom_components.ha_kumo_ws")]
    log = "\n".join(logging.Formatter().format(record) for record in ours)
    for private in (OFFICE, BEDROOM, SITE, USER):
        assert private not in log
    for expected in ("…FICE", "…ROOM", "Local command failed", "HTTP 503", "Finished fetching"):
        assert expected in log
