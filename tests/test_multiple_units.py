"""Several units in one account: each keeps its own state, and they share the cloud call limit."""

import asyncio
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import LoadEntry, pass_time
from .kumo import FakeKumo
from .simulator import PMFY_P06NBMU_ER5, SimulatedUnit

NAMES = ("Office", "Bedroom", "Kitchen", "Den", "Loft")


def _serial(name: str) -> str:
    return f"SERIAL-{name.upper()}"


def _add_units(kumo: FakeKumo, count: int = len(NAMES)) -> dict[str, SimulatedUnit]:
    """Put simulated units in the account, each with its own room temperature and humidity."""
    units = {
        name: SimulatedUnit(PMFY_P06NBMU_ER5, app_open=True, roomTemp=18 + i, humidity=40 + i)
        for i, name in enumerate(NAMES[:count])
    }
    kumo.units = {_serial(name): name for name in units}
    kumo.simulated = {_serial(name): unit for name, unit in units.items()}
    return units


async def _run(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    kumo: FakeKumo,
    units: dict[str, SimulatedUnit],
    seconds: int,
) -> None:
    """Let time pass, with the messages of all units mixed."""
    for _ in range(seconds // 10):
        for name, unit in units.items():
            for message in unit.advance(10):
                kumo.push(_serial(name), **message)
        await pass_time(hass, freezer, 10)


async def _call(hass: HomeAssistant, name: str, service: str, **data: Any) -> None:
    data["entity_id"] = f"climate.{name.lower()}"
    await hass.services.async_call("climate", service, data, blocking=True)


def _shown(hass: HomeAssistant, name: str) -> dict[str, Any]:
    state = hass.states.get(f"climate.{name.lower()}")
    assert state is not None
    keys = ("current_temperature", "current_humidity", "temperature", "fan_mode")
    return {"mode": state.state, **{key: state.attributes.get(key) for key in keys}}


async def test_each_unit_shows_its_own_readings(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, freezer: FrozenDateTimeFactory
) -> None:
    units = _add_units(kumo)
    await load_entry()
    await _run(hass, freezer, kumo, units, 200)
    for i, name in enumerate(units):
        shown = _shown(hass, name)
        assert (shown["current_temperature"], shown["current_humidity"]) == (18 + i, 40 + i)


async def test_commands_at_the_same_moment_reach_only_their_unit(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, freezer: FrozenDateTimeFactory
) -> None:
    units = _add_units(kumo)
    await load_entry()
    modes = {"Office": "heat", "Bedroom": "cool", "Kitchen": "heat", "Den": "cool"}
    await asyncio.gather(
        *(_call(hass, name, "set_hvac_mode", hvac_mode=mode) for name, mode in modes.items())
    )
    targets = [("Office", 19), ("Bedroom", 24), ("Office", 20), ("Kitchen", 26), ("Office", 23)]
    await asyncio.gather(
        *(_call(hass, name, "set_temperature", temperature=target) for name, target in targets),
        _call(hass, "Bedroom", "set_fan_mode", fan_mode="low"),
    )
    await _run(hass, freezer, kumo, units, 120)

    for name, unit in units.items():
        mode = modes.get(name, "off")
        assert (_shown(hass, name)["mode"], unit.actual["operationMode"]) == (mode, mode)
        fan = "low" if name == "Bedroom" else "auto"
        assert (_shown(hass, name)["fan_mode"], unit.actual["fanSpeed"]) == (fan, fan)
    assert units["Office"].actual["spHeat"] == 23  # the last of three
    assert units["Bedroom"].actual["spCool"] == 24
    assert units["Kitchen"].actual["spHeat"] == 26
    assert [_shown(hass, name)["temperature"] for name in ("Office", "Bedroom", "Kitchen")] == [
        23,
        24,
        26,
    ]
    assert {command["deviceSerial"] for command in kumo.commands} == set(map(_serial, modes))


async def test_a_problem_with_one_unit_leaves_the_others_alone(
    hass: HomeAssistant, kumo: FakeKumo, load_entry: LoadEntry, freezer: FrozenDateTimeFactory
) -> None:
    units = _add_units(kumo)
    await load_entry()
    for name in units:
        await _call(hass, name, "set_hvac_mode", hvac_mode="heat")
    await _run(hass, freezer, kumo, units, 60)
    before = {name: _shown(hass, name) for name in units}

    kumo.push(_serial("Den"), connected=False)
    kumo.command_status = 500
    with pytest.raises(HomeAssistantError):
        await _call(hass, "Office", "set_temperature", temperature=17)
    kumo.command_status = 200
    await hass.async_block_till_done()

    assert _shown(hass, "Den")["mode"] == "unavailable"
    for name in ("Office", "Bedroom", "Kitchen", "Loft"):
        assert _shown(hass, name) == before[name]
    await _call(hass, "Kitchen", "set_temperature", temperature=25)
    assert _shown(hass, "Kitchen")["temperature"] == 25


@pytest.mark.parametrize("count", [1, len(NAMES)])
async def test_more_units_hardly_need_more_cloud_calls(
    hass: HomeAssistant,
    kumo: FakeKumo,
    load_entry: LoadEntry,
    freezer: FrozenDateTimeFactory,
    count: int,
) -> None:
    """Kumo limits the calls of the whole account; 50 was seen as the limit."""
    units = _add_units(kumo, count)
    ledger = (await load_entry()).runtime_data.ledger
    assert ledger.total <= 3 + count  # starting up reads the details of each unit

    calls = ledger.total
    await _run(hass, freezer, kumo, units, 1800)
    assert ledger.total == calls  # pushes are enough

    # No pushes for an hour: one read covers all units of a site. Tokens are renewed as well.
    for live, reads in ((True, 12), (False, 60)):
        kumo.live = live
        calls = ledger.total
        for _ in range(60):
            await pass_time(hass, freezer, 60)
        assert reads - 1 <= ledger.total - calls <= reads + 4
