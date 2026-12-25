"""Extra readings over the adapter's CN105 bus, shown as sensors."""

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.entity import unique_id
from custom_components.ha_kumo_ws.pykumo2.errors import LocalTimeoutError

from .conftest import PACKAGE, Setup, pass_time
from .kumo import OFFICE, FakeAdapter

REPLIES = {
    # 5 °C outside, 21 °C in the room, 256 minutes of compressor time.
    3: bytes([0, 0, 0, 0, 138, 170, 0, 0, 0, 0, 0, 1, 0]),
    6: bytes([0, 0, 42, 1]),  # running at 42 Hz
    9: bytes([0, 0, 0, 3]),  # normal, medium fan
}

pytestmark = pytest.mark.usefixtures("entity_registry_enabled_by_default")


@pytest.fixture(autouse=True)
def _no_waiting() -> Iterator[None]:
    with (
        patch(f"{PACKAGE}.pykumo2.local.cn105.bus.POLL_INTERVAL_SECONDS", 0),
        patch(f"{PACKAGE}.cn105_task._WARNED_COMPRESSOR", set()),
    ):
        yield


def _value(hass: HomeAssistant, key: str, platform: str = "sensor") -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id(OFFICE, key))
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def _asked(adapter: FakeAdapter) -> list[int]:
    """The info codes requested since the last call."""
    codes = [
        int(body.split('"frame":"')[1][10:12], 16)
        for body in adapter.requests
        if '"frame":"' in body
    ]
    adapter.requests.clear()
    return codes


async def test_readings_are_shown(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await setup(OFFICE, cn105_enabled=True, cn105_codes=[3, 6, 9])
    assert "0x06 is enabled" in caplog.text  # it upsets some units
    adapters[OFFICE].cn105 = REPLIES
    await pass_time(hass, freezer, 91)
    assert float(_value(hass, "outdoor_temperature")) == 5
    assert float(_value(hass, "cn105_room_temperature")) == 21
    assert float(_value(hass, "compressor_frequency")) == 42
    assert _value(hass, "compressor_running", "binary_sensor") == "on"
    assert _value(hass, "sub_mode").lower() == "normal"
    assert _value(hass, "fan_stage").lower() == "medium"


@pytest.mark.parametrize("filter_flag", [0x00, 0x01])
@pytest.mark.parametrize(
    ("mode", "flag", "sub_mode", "action"),
    [
        ("heat", 0x00, "normal", "heating"),
        ("cool", 0x00, "normal", "cooling"),
        ("heat", 0x02, "defrost", "defrosting"),
        ("heat", 0x04, "preheat", "preheating"),
        ("heat", 0x08, "standby", "idle"),
    ],
)
async def test_filter_reminder_does_not_change_the_action(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    mode: str,
    flag: int,
    sub_mode: str,
    action: str,
    filter_flag: int,
) -> None:
    with patch.dict(FakeAdapter.DEFAULTS, {"mode": mode}):
        await setup(OFFICE, cn105_enabled=True, cn105_codes=[9])
    adapters[OFFICE].cn105 = {9: bytes([0, 0, flag | filter_flag, 3])}
    await pass_time(hass, freezer, 91)
    assert _value(hass, "sub_mode") == sub_mode
    climate = hass.states.get("climate.office")
    assert climate is not None
    assert climate.attributes["hvac_action"] == action


async def test_silent_bus_shows_nothing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, setup: Setup
) -> None:
    await setup(OFFICE, cn105_enabled=True)
    await pass_time(hass, freezer, 91)
    assert _value(hass, "outdoor_temperature") in ("unknown", "unavailable")


@pytest.mark.parametrize(("codes", "asked"), [([3, 6, 9], [3]), ([6, 9], [])])
async def test_unit_that_is_off_is_asked_less(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
    codes: list[int],
    asked: list[int],
) -> None:
    with patch.dict(FakeAdapter.DEFAULTS, {"mode": "off"}):
        await setup(OFFICE, cn105_enabled=True, cn105_codes=codes)
    office = adapters[OFFICE]
    office.cn105 = REPLIES
    await pass_time(hass, freezer, 91)
    _asked(office)
    await pass_time(hass, freezer, 91)
    assert _asked(office) == asked
    assert _value(hass, "compressor_running", "binary_sensor") == "off"


async def test_change_is_followed_by_an_early_reading(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    await setup(OFFICE, cn105_enabled=True, cn105_interval=600)
    office = adapters[OFFICE]
    office.cn105 = REPLIES
    await pass_time(hass, freezer, 601)
    _asked(office)
    await pass_time(hass, freezer, 31)
    assert _asked(office) == []

    for mode, codes in (("cool", [3, 9]), ("heat", [])):  # at most one early reading per interval
        office.status["mode"] = mode
        await pass_time(hass, freezer, 31)
        await pass_time(hass, freezer, 6)
        assert _asked(office) == codes


async def test_unreachable_adapter_is_not_asked(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup: Setup,
    adapters: dict[str, FakeAdapter],
) -> None:
    await setup(OFFICE, cn105_enabled=True)
    office = adapters[OFFICE]
    office.error = LocalTimeoutError("no answer")
    for _ in range(4):
        await pass_time(hass, freezer, 31)
    _asked(office)
    await pass_time(hass, freezer, 91)
    assert _asked(office) == []
