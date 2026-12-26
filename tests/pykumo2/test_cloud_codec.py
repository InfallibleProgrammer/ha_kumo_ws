"""Tests for the Kumo Cloud codec."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.codec import CloudCodec, CloudRequest
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    InjectRoomTemp,
    RebootAdapter,
    SetFanSpeed,
    SetMode,
    SetPower,
    SetRoomTempOffset,
    SetSetpoints,
    SetTempSource,
    SetVane,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import (
    FanSpeed,
    HvacMode,
    TempSource,
    VaneDirection,
)
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState
from custom_components.ha_kumo_ws.pykumo2.errors import CommandNotSupportedError

CODEC = CloudCodec()
HEATING = DeviceState("S1", power=True, mode=HvacMode.HEAT)


def send(commands: dict) -> CloudRequest:
    return CloudRequest("send", {"deviceSerial": "S1", "commands": commands})


def test_supports_excludes_local_only_commands() -> None:
    assert CODEC.supports(SetMode(HvacMode.COOL))
    assert not CODEC.supports(InjectRoomTemp(20.0))
    assert not CODEC.supports(SetTempSource(TempSource.REMOTE))
    assert not CODEC.supports(RebootAdapter())
    assert not CODEC.supports(Batch((SetMode(HvacMode.COOL), RebootAdapter())))


@pytest.mark.parametrize(
    ("cmd", "state", "commands"),
    [
        (SetPower(False), HEATING, {"power": 0, "operationMode": "off"}),
        (SetMode(HvacMode.OFF), HEATING, {"power": 0, "operationMode": "off"}),
        (SetPower(True), HEATING, {"power": 1, "operationMode": "heat"}),
        (SetPower(True), DeviceState("S1"), {"power": 1}),
        (SetMode(HvacMode.COOL), HEATING, {"power": 1, "operationMode": "cool"}),
        (SetSetpoints(heat=21.0), HEATING, {"operationMode": "heat", "spHeat": 21.0}),
        (SetFanSpeed(FanSpeed.SUPER_QUIET), HEATING, {"fanSpeed": "superQuiet"}),
        (SetVane(VaneDirection.SWING), HEATING, {"airDirection": "swing"}),
    ],
)
def test_encode_simple(cmd: object, state: DeviceState, commands: dict) -> None:
    assert CODEC.encode(cmd, state) == [send(commands)]  # type: ignore[arg-type]


def test_encode_setpoint_while_off_keeps_unit_off() -> None:
    off = DeviceState("S1", power=False, mode=HvacMode.HEAT)
    assert CODEC.encode(SetSetpoints(heat=20.0), off) == [
        send({"operationMode": "off", "spHeat": 20.0})
    ]


def test_encode_offset_is_a_relay() -> None:
    assert CODEC.encode(SetRoomTempOffset(1.5), HEATING) == [
        CloudRequest("relay", {"serial": "S1", "adapter": {"status": {"roomTempOffset": 1.5}}})
    ]


def test_encode_batch_merges_sends_and_tracks_mode() -> None:
    off = DeviceState("S1", power=False, mode=HvacMode.HEAT)
    cmd = Batch((SetMode(HvacMode.COOL), SetSetpoints(cool=24.0), SetFanSpeed(FanSpeed.LOW)))
    assert CODEC.encode(cmd, off) == [
        send({"power": 1, "operationMode": "cool", "spCool": 24.0, "fanSpeed": "low"})
    ]


def test_encode_batch_does_not_merge_across_relay() -> None:
    cmd = Batch((SetFanSpeed(FanSpeed.LOW), SetRoomTempOffset(1.0), SetVane(VaneDirection.AUTO)))
    out = CODEC.encode(cmd, HEATING)
    assert [r.kind for r in out] == ["send", "relay", "send"]


def test_encode_local_only_raises() -> None:
    with pytest.raises(CommandNotSupportedError):
        CODEC.encode(InjectRoomTemp(20.0), HEATING)


def test_decode_device_full_payload() -> None:
    values = CODEC.decode_device(
        {
            "operationMode": "autoCool",
            "power": 1,
            "spHeat": 20,
            "spCool": 24.5,
            "roomTemp": 22.5,
            "humidity": 45,
            "rssi": -60,
            "fanSpeed": "superPowerful",
            "airDirection": "midpoint",
            "tempSource": "remote",
            "connected": True,
            "twoFiguresCode": "E6",
            "displayConfig": {"filter": True, "defrost": 0, "standby": "yes"},
        }
    )
    assert values == {
        "power": True,
        "mode": HvacMode.AUTO,
        "auto_active": HvacMode.COOL,
        "sp_heat": 20.0,
        "sp_cool": 24.5,
        "room_temp": 22.5,
        "humidity": 45.0,
        "wifi_rssi": -60,
        "fan_speed": FanSpeed.SUPER_POWERFUL,
        "vane": VaneDirection.MIDPOINT,
        "temp_source": TempSource.REMOTE,
        "connected": True,
        "error_code": "E6",
        "filter_dirty": True,
        "defrost": False,
    }


def test_decode_device_fast_display_updates_only_hot_adjust() -> None:
    values = CODEC.decode_device(
        {
            "displayConfigFast": {
                "filter": True,
                "defrost": True,
                "hotAdjust": True,
                "standby": True,
            }
        }
    )
    assert values == {"hot_adjust": True}


def test_decode_device_power_off_overrides_mode() -> None:
    values = CODEC.decode_device({"operationMode": "heat", "power": 0})
    assert values["power"] is False
    assert values["mode"] is HvacMode.HEAT


def test_decode_device_drops_garbage() -> None:
    assert CODEC.decode_device({"spHeat": "hot", "fanSpeed": "turbo", "rssi": 1.5}) == {}


@pytest.mark.parametrize("key", ["roomTemp", "humidity"])
def test_only_a_full_message_clears_a_reading(key: str) -> None:
    field = {"roomTemp": "room_temp", "humidity": "humidity"}[key]
    assert CODEC.decode_device({"payloadType": "full", key: None}) == {field: None}
    assert CODEC.decode_device({"payloadType": "full"}) == {}
    assert CODEC.decode_device({"payloadType": "full", key: "n/a"}) == {}
    assert CODEC.decode_device({"payloadType": "fast", key: None}) == {}
    assert CODEC.decode_device({key: None}) == {}


def test_a_full_message_does_not_clear_settings() -> None:
    empty = dict.fromkeys(("spHeat", "spCool", "rssi", "fanSpeed", "power", "operationMode"))
    assert CODEC.decode_device({"payloadType": "full", **empty}) == {}


def test_decode_event_routing() -> None:
    assert CODEC.decode_event("device_update", {"power": 1}) is None
    assert CODEC.decode_event("profile_update", {"deviceSerial": "S1"}) is None
    assert CODEC.decode_event("unknown_event", {"deviceSerial": "S1"}) is None
    assert CODEC.decode_event(
        "device_status_v2", {"deviceSerial": "S1", "status": "connected"}
    ) == (
        "S1",
        {"connected": True},
    )
    assert CODEC.decode_event("device_status_v2", {"deviceSerial": "S1", "status": "offline"}) == (
        "S1",
        {"connected": False},
    )
    assert CODEC.decode_event("device_status_v2", {"deviceSerial": "S1"}) == ("S1", {})


def test_decode_device_status_v2_fault_flag() -> None:
    payload = {
        "deviceSerial": "S1",
        "status": "connected",
        "hasIduCommunicationError": "true",
        "lastIduCommunicationError": "2026-10-11T23:46:17.577Z",
        "lastDisconnectedReason": "WEBSOCKET_CLOSED",
    }
    assert CODEC.decode_event("device_status_v2", payload) == (
        "S1",
        {"connected": True, "idu_comm_error": True},
    )
    for cleared in ("false", False, 0):
        event = {"deviceSerial": "S1", "hasIduCommunicationError": cleared}
        assert CODEC.decode_event("device_status_v2", event) == ("S1", {"idu_comm_error": False})
    odd = {"deviceSerial": "S1", "hasIduCommunicationError": "maybe"}
    assert CODEC.decode_event("device_status_v2", odd) == ("S1", {})
    assert CODEC.decode_event("device_update", {"deviceSerial": "S1", "spCool": 23}) == (
        "S1",
        {"sp_cool": 23.0},
    )


def test_decode_adapter_returns_overlay_and_drops_secrets() -> None:
    values, overlay = CODEC.decode_adapter(
        {
            "zoneName": "Bedroom",
            "routerRssi": -55,
            "modeDry": False,
            "maxSetpoint": 28,
            "password": "secret",
            "cryptoSerial": "abcd",
        }
    )
    assert values == {"wifi_rssi": -55, "name": "Bedroom"}
    assert overlay == {"modeDry": False, "maxSetpoint": 28}


def test_decode_profile() -> None:
    caps = CODEC.decode_profile([{"hasModeHeat": True}])
    assert caps is not None
    assert HvacMode.HEAT in caps.hvac_modes
    assert CODEC.decode_profile([]) is None
    assert CODEC.decode_profile({}) is None


def test_decode_zone() -> None:
    zone = {"name": "Office", "adapter": {"deviceSerial": "S9", "spCool": 25}}
    assert CODEC.decode_zone(zone) == ("S9", {"sp_cool": 25.0, "name": "Office"})
    assert CODEC.decode_zone({"name": "x"}) is None
    assert CODEC.decode_zone({"adapter": {"spCool": 25}}) is None
