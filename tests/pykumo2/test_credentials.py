"""Credential import/export, storage, merge rules, refresh cooldowns and cloud fetch."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.credentials import codec
from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.credentials.provider import (
    CloudCredentialProvider,
    CloudUnitInfo,
    FetchResult,
)
from custom_components.ha_kumo_ws.pykumo2.credentials.repository import (
    InMemoryCredentialRepository,
    StoredCredentials,
    from_json_dict,
    to_json_dict,
)
from custom_components.ha_kumo_ws.pykumo2.credentials.service import CredentialService
from custom_components.ha_kumo_ws.pykumo2.errors import (
    AuthenticationError,
    CloudError,
    LocalConnectionError,
    RateLimitedError,
)

from .fakes import FakeClock

# Made-up but well-formed secrets: base64 password, >= 9-byte hex crypto serial.
PW_A, CRYPTO_A = "c2VjcmV0LWE=", "00112233445566778899"
PW_B, CRYPTO_B = "c2VjcmV0LWI=", "99887766554433221100"


def _unit(serial: str = "S1", pw: str = PW_A, crypto: str = CRYPTO_A, **kw: Any) -> UnitCredentials:
    return UnitCredentials(serial, Secret(pw), Secret(crypto), **kw)


def _zone(
    serial: str, pw: str = PW_A, crypto: str = CRYPTO_A, **extra: object
) -> dict[str, object]:
    return {"serial": serial, "password": pw, "cryptoSerial": crypto, **extra}


# --- models -------------------------------------------------------------------------------


def test_secrets_hide_in_repr_but_stay_usable() -> None:
    unit = UnitCredentials("S1", PW_A, CRYPTO_A)  # type: ignore[arg-type]
    assert isinstance(unit.password_b64, Secret)
    assert PW_A not in repr(unit)
    assert unit.password_bytes() == b"secret-a"
    assert len(unit.crypto_bytes()) == 10
    assert unit.has_secrets
    unit.validate()
    assert not _unit(pw="").has_secrets


@pytest.mark.parametrize(
    ("pw", "crypto", "error"),
    [
        ("not base64!", CRYPTO_A, "invalid_password"),
        (PW_A, "zz", "invalid_crypto_serial"),
        (PW_A, "0011", "crypto_serial_too_short"),
    ],
)
def test_bad_secrets_are_rejected(pw: str, crypto: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        _unit(pw=pw, crypto=crypto).validate()


# --- import formats -----------------------------------------------------------------------


def test_kumo_cache_v2_from_hass_kumo() -> None:
    """pykumo's kumo_cache.json: [account, token, {children: [{zoneTable}, {children: [...]}]}]."""
    document = [
        {"username": "someone"},
        {"token": "x"},
        {
            "children": [
                {"zoneTable": {"S1": _zone("S1", label="Bedroom", address="192.0.2.5")}},
                {
                    "children": [
                        {"zoneTable": {"S2": _zone("S2", PW_B, CRYPTO_B, unitType="mvz")}},
                        "junk",
                    ]
                },
                "junk",
                {"zoneTable": {"S3": {"serial": "S3", "password": PW_A}}},
                {"children": "junk"},
            ]
        },
    ]
    result = codec.decode(json.dumps(document))
    units = {u.serial: u for u in result.units}
    assert sorted(units) == ["S1", "S2"]
    assert units["S1"].label == "Bedroom"
    assert units["S1"].address == "192.0.2.5"
    assert units["S1"].source == "import"
    assert units["S2"].unit_type == "mvz"
    # Container nodes without a zone table are reported but don't stop the import.
    assert result.errors == [
        "index 1: missing_zone_table",
        "index 1.1: not_an_object",
        "index 2: not_an_object",
        "S3: missing_crypto_serial",
        "index 4: missing_zone_table",
        "index 4: invalid_children",
    ]


def test_kumo_cfg_from_pykumo_keeps_the_account_name() -> None:
    document = {
        "someone@example.com": {
            "S1": _zone("S1"),
            "S2": {"password": PW_B, "cryptoSerial": CRYPTO_B},
        }
    }
    result = codec.decode(json.dumps(document))
    assert sorted(u.serial for u in result.units) == ["S1", "S2"]  # S2 serial from the key
    assert result.account_username == "someone@example.com"


def test_bare_zone_table() -> None:
    result = codec.decode(json.dumps({"S1": _zone("S1"), "S2": _zone("S2", pw="bad!")}))
    assert [u.serial for u in result.units] == ["S1"]
    assert result.errors == ["S2: invalid_credentials"]


@pytest.mark.parametrize(
    ("document", "error"),
    [
        (42, "unrecognized_format"),
        ([{}, {}], "invalid_kumo_cache"),
        ([{}, {}, {"children": "x"}], "invalid_kumo_cache"),
        ({"format": "ha_kumo_ws.credentials", "version": 9}, "unsupported_version"),
        ({"format": "ha_kumo_ws.credentials", "version": 1}, "missing_units"),
    ],
)
def test_unusable_documents(document: object, error: str) -> None:
    result = codec.decode_data(document)
    assert result.units == []
    assert result.errors == [error]


def test_invalid_json() -> None:
    with pytest.raises(ValueError, match="invalid_backup"):
        codec.decode("{not json")


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ("junk", "index 0: not_an_object"),
        ({"password": PW_A, "cryptoSerial": CRYPTO_A}, "index 0: missing_serial"),
        ({"serial": "S1", "cryptoSerial": CRYPTO_A}, "S1: missing_password"),
    ],
)
def test_backup_unit_errors_name_only_the_serial(raw: object, error: str) -> None:
    result = codec.decode_data({"format": "ha_kumo_ws.credentials", "version": 1, "units": [raw]})
    assert result.errors == [error]
    assert PW_A not in error
    assert CRYPTO_A not in error


def test_backup_round_trip_keeps_pin_and_verification() -> None:
    units = [
        _unit("S2", PW_B, CRYPTO_B, address="192.0.2.6", address_pinned=True, verified_at=5.0),
        _unit("S1", label="Bedroom", mac="aa:bb"),
    ]
    text = codec.encode_backup(units)
    assert text.index('"S1"') < text.index('"S2"')  # sorted
    back = {u.serial: u for u in codec.decode(text).units}
    assert back["S2"].address_pinned
    assert back["S2"].verified_at == 5.0
    assert back["S1"].label == "Bedroom"
    assert back["S1"].verified_at is None
    assert back["S1"].password_b64.reveal() == PW_A


def test_kumo_cache_export_imports_again() -> None:
    text = codec.encode_kumo_cache([_unit("S1", address="192.0.2.5"), _unit("S2", PW_B, CRYPTO_B)])
    zone_table = json.loads(text)[2]["children"][0]["zoneTable"]
    assert zone_table["S1"]["reachable"] is True
    assert zone_table["S2"]["reachable"] is False
    assert sorted(u.serial for u in codec.decode(text).units) == ["S1", "S2"]


# --- storage ------------------------------------------------------------------------------


def test_storage_round_trip() -> None:
    data = StoredCredentials(
        units={"S1": _unit(address="192.0.2.5", source="local", verified_at=3.0)},
        meta={"S1": {"site": "x"}},
    )
    back = from_json_dict(to_json_dict(data))
    assert back.units == data.units
    assert back.meta == {"S1": {"site": "x"}}


def test_storage_rejects_other_versions_and_normalizes_source() -> None:
    with pytest.raises(ValueError, match="unsupported_version"):
        from_json_dict({"version": 2})
    raw = to_json_dict(StoredCredentials(units={"S1": _unit()}))
    raw["units"]["S1"]["source"] = "weird"
    assert from_json_dict(raw).units["S1"].source == "cloud"


# --- merge rules --------------------------------------------------------------------------


class Prober:
    def __init__(self, working: set[str]) -> None:
        self.working = working  # password values that sign correctly
        self.calls = 0

    async def probe(self, creds: UnitCredentials) -> bool:
        self.calls += 1
        if creds.password_b64.reveal() == "boom":
            raise OSError("probe crashed")
        if creds.password_b64.reveal() == "gone":
            raise LocalConnectionError("no answer")
        return creds.password_b64.reveal() in self.working


async def _service(
    *units: UnitCredentials, prober: Prober | None = None, provider: object = None
) -> tuple[FakeClock, InMemoryCredentialRepository, CredentialService]:
    clock = FakeClock()
    repo = InMemoryCredentialRepository(StoredCredentials(units={u.serial: u for u in units}))
    service = CredentialService(repo, provider=provider, prober=prober, clock=clock)  # type: ignore[arg-type]
    await service.async_load()
    return clock, repo, service


async def test_new_units_are_added_and_saved() -> None:
    _clock, repo, service = await _service()
    changed: list[set[str]] = []
    service.add_listener(changed.append)
    report = await service.async_merge([_unit("S1"), _unit("S2", pw="")])
    assert report.added == ["S1"]
    assert report.rejected == {"S2": "missing_secrets"}
    assert repo.saves == 1
    assert changed == [{"S1"}]
    again = await service.async_merge([_unit("S1")])
    assert again.unchanged == ["S1"]
    assert repo.saves == 1


async def test_details_merge_without_secrets() -> None:
    _clock, _repo, service = await _service(_unit(label="Old", unit_type="mvz"))
    report = await service.async_merge([_unit(pw="", crypto="", label="New", mac="aa")])
    assert report.updated == ["S1"]
    unit = service.get("S1")
    assert unit is not None
    assert (unit.label, unit.mac, unit.unit_type) == ("New", "aa", "mvz")
    assert unit.password_b64.reveal() == PW_A


async def test_invalid_secrets_are_rejected() -> None:
    _clock, _repo, service = await _service()
    report = await service.async_merge([_unit(pw="bad!")])
    assert report.rejected == {"S1": "invalid_credentials"}


async def test_unverified_new_pair_cannot_replace_a_verified_one() -> None:
    _clock, _repo, service = await _service(_unit(verified_at=1.0))
    report = await service.async_merge([_unit(pw=PW_B, crypto=CRYPTO_B)])
    assert report.rejected == {"S1": "unverified_candidate"}
    verified = await service.async_merge([_unit(pw=PW_B, crypto=CRYPTO_B)], verified=True)
    assert verified.updated == ["S1"]
    unit = service.get("S1")
    assert unit is not None
    assert unit.password_b64.reveal() == PW_B
    assert unit.verified_at


async def test_unverified_pair_replaces_an_unverified_one() -> None:
    _clock, _repo, service = await _service(_unit())
    report = await service.async_merge([_unit(pw=PW_B, crypto=CRYPTO_B)])
    assert report.updated == ["S1"]


async def test_probing_decides_which_pair_to_keep() -> None:
    base = _unit(address="192.0.2.5", verified_at=1.0)
    _clock, _repo, service = await _service(base, prober=Prober({PW_B}))
    report = await service.async_merge([_unit(pw=PW_B, crypto=CRYPTO_B)])
    assert report.updated == ["S1"]  # the new pair signs: take it

    _clock, _repo, service = await _service(base, prober=Prober({PW_A}))
    report = await service.async_merge([_unit(pw=PW_B, crypto=CRYPTO_B, label="New")])
    assert report.kept_old_pair == ["S1"]  # only the old pair signs: keep it
    unit = service.get("S1")
    assert unit is not None
    assert unit.password_b64.reveal() == PW_A
    assert unit.label == "New"

    _clock, _repo, service = await _service(base, prober=Prober(set()))
    report = await service.async_merge([_unit(pw="boom", crypto=CRYPTO_B)])
    assert report.rejected == {"S1": "unverified_candidate"}


@pytest.mark.parametrize(("password", "logged"), [("gone", False), ("boom", True)])
async def test_only_an_unexpected_probe_error_is_logged(
    caplog: pytest.LogCaptureFixture, password: str, logged: bool
) -> None:
    base = _unit(address="192.0.2.5", verified_at=1.0)
    _clock, _repo, service = await _service(base, prober=Prober(set()))
    report = await service.async_merge([_unit(pw=password, crypto=CRYPTO_B)])
    assert report.rejected == {"S1": "unverified_candidate"}
    assert ("Unexpected error checking the credentials of …S1" in caplog.text) is logged


async def test_pinned_address_wins() -> None:
    _clock, _repo, service = await _service(_unit(address="192.0.2.5", address_pinned=True))
    await service.async_merge([_unit(address="192.0.2.9")])
    await service.async_set_address("S1", "192.0.2.10")
    unit = service.get("S1")
    assert unit is not None
    assert unit.address == "192.0.2.5"
    await service.async_set_address("S1", "192.0.2.11", pinned=True)
    await service.async_clear_pin("S1")
    await service.async_set_address("S1", "")
    await service.async_set_address("S9", "192.0.2.12")
    unit = service.get("S1")
    assert unit is not None
    assert (unit.address, unit.address_pinned) == ("192.0.2.11", False)


async def test_verified_address_is_not_replaced_by_an_unverified_import() -> None:
    _clock, _repo, service = await _service(_unit(address="192.0.2.5", verified_at=1.0))
    await service.async_merge([_unit(address="192.0.2.9")])
    unit = service.get("S1")
    assert unit is not None
    assert unit.address == "192.0.2.5"


async def test_listener_errors_are_contained_and_listeners_removable() -> None:
    clock, _repo, service = await _service(_unit())
    seen: list[set[str]] = []

    def broken(_serials: set[str]) -> None:
        raise RuntimeError("listener bug")

    service.add_listener(broken)
    remove = service.add_listener(seen.append)
    await service.async_mark_verified("S1")
    remove()
    remove()
    clock.advance(1)
    await service.async_mark_verified("S1")
    assert seen == [{"S1"}]


async def test_meta_and_exports() -> None:
    _clock, _repo, service = await _service(_unit())
    await service.async_set_meta("S1", site_id="site1")
    await service.async_set_meta("S9", name="Spare")
    assert service.meta("S1") == {"site_id": "site1"}
    assert sorted(service.meta_serials()) == ["S1", "S9"]
    assert [u.serial for u in codec.decode(service.export_backup()).units] == ["S1"]
    assert [u.serial for u in codec.decode(service.export_kumo_cache()).units] == ["S1"]
    assert list(service.all()) == ["S1"]


async def test_remove_forgets_one_unit() -> None:
    _clock, repo, service = await _service(_unit("S1"), _unit("S2"))
    await service.async_set_meta("S1", name="Office")
    await service.async_remove("S1")
    await service.async_remove("S9")  # unknown serials are ignored
    assert list(service.all()) == ["S2"]
    stored = await repo.async_load()
    assert list(stored.units) == ["S2"]
    assert "S1" not in stored.meta


async def test_import_reports_per_unit_errors() -> None:
    _clock, _repo, service = await _service()
    bad = await service.async_import("{oops")
    assert bad.rejected == {"import": "invalid_backup"}
    report = await service.async_import(json.dumps({"S1": _zone("S1"), "S2": _zone("S2", pw="x!")}))
    assert report.added == ["S1"]
    assert report.rejected == {"S2": "invalid_credentials"}
    report = await service.async_import("42")
    assert report.rejected == {"import": "unrecognized_format"}


# --- cloud refresh ------------------------------------------------------------------------


class FakeProvider:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.error: Exception | None = None

    async def fetch(
        self,
        serials: Sequence[str] | None = None,
        timeout: float = 60.0,  # noqa: ASYNC109 (matches the protocol)
    ) -> FetchResult:
        self.calls.append(list(serials or []))
        if self.error is not None:
            raise self.error
        return FetchResult(
            units=[_unit(s, PW_B, CRYPTO_B) for s in serials or [] if s != "S2"],
            missing={"S2": "no_password"} if "S2" in (serials or []) else {},
        )


async def test_refresh_without_a_cloud_login() -> None:
    _clock, _repo, service = await _service()
    result = await service.async_request_refresh(["S1"], reason="user")
    assert result.error == "no_cloud_login"


async def test_refresh_merges_and_honours_cooldowns() -> None:
    provider = FakeProvider()
    clock, _repo, service = await _service(provider=provider)
    result = await service.async_request_refresh(["S1", "S2"], reason="auth_stale")
    assert result.refreshed == ["S1"]
    assert result.missing == {"S2": "no_password"}
    assert service.get("S1") is not None

    # Within 30 min nothing is asked of the cloud; forcing bypasses that.
    again = await service.async_request_refresh(["S1"], reason="auth_stale")
    assert again.skipped_cooldown == ["S1"]
    assert len(provider.calls) == 1
    await service.async_request_refresh(["S1"], reason="user", force=True)
    assert len(provider.calls) == 2

    # After 30 min the global cooldown is over but S1's 6 h one is not.
    clock.advance(1800)
    result = await service.async_request_refresh(["S1", "S3"], reason="auth_stale")
    assert result.skipped_cooldown == ["S1"]
    assert provider.calls[-1] == ["S3"]
    clock.advance(1800)
    nothing = await service.async_request_refresh(["S1"], reason="auth_stale")
    assert nothing.skipped_cooldown == ["S1"]
    assert nothing.refreshed == []


@pytest.mark.parametrize(
    ("error", "code"),
    [(AuthenticationError("no"), "auth_failed"), (CloudError("x"), "cloud_error")],
)
async def test_refresh_errors(error: Exception, code: str) -> None:
    provider = FakeProvider()
    provider.error = error
    _clock, _repo, service = await _service(provider=provider)
    assert (await service.async_request_refresh(["S1"], reason="user")).error == code


class Inventory:
    async def async_list_units(self) -> list[CloudUnitInfo]:
        return [
            CloudUnitInfo("S1", label="Bedroom", mac="aa", unit_type="mvz"),
            CloudUnitInfo("S2"),
            CloudUnitInfo("S3"),
            CloudUnitInfo("S4"),
        ]


class Crypto:
    def __init__(self) -> None:
        self.error: Exception | None = None

    async def async_crypto_serial(self, serial: str) -> str | None:
        if self.error is not None:
            raise self.error
        if serial == "S4":
            raise CloudError("status unavailable")
        return {"S1": CRYPTO_A, "S2": CRYPTO_B}.get(serial)


class Passwords:
    async def async_passwords(self, serials: Sequence[str], timeout: float) -> Mapping[str, str]:  # noqa: ASYNC109 (matches the protocol)
        return {"S1": PW_A}


async def test_cloud_fetch_assembles_units_and_explains_the_rest() -> None:
    clock = FakeClock()
    provider = CloudCredentialProvider(Inventory(), Crypto(), Passwords(), clock)
    result = await provider.fetch(["S1", "S2", "S3", "S4", "S9"])
    assert [u.serial for u in result.units] == ["S1"]
    unit = result.units[0]
    assert (unit.label, unit.mac, unit.unit_type, unit.source) == ("Bedroom", "aa", "mvz", "cloud")
    assert result.missing == {
        "S2": "no_password",
        "S3": "no_crypto_serial",
        "S4": "crypto_error",
        "S9": "not_in_account",
    }


@pytest.mark.parametrize("error", [AuthenticationError("no"), RateLimitedError()])
async def test_cloud_fetch_stops_on_auth_and_rate_limits(error: Exception) -> None:
    crypto = Crypto()
    crypto.error = error
    provider = CloudCredentialProvider(Inventory(), crypto, Passwords(), FakeClock())
    with pytest.raises(type(error)):
        await provider.fetch()


async def test_cloud_fetch_with_nothing_to_ask_for() -> None:
    provider = CloudCredentialProvider(Inventory(), Crypto(), Passwords(), FakeClock())
    result = await provider.fetch(["S9"])
    assert result.units == []
    assert result.missing == {"S9": "not_in_account"}


def test_replace_keeps_secrets_wrapped() -> None:
    unit = replace(_unit(), password_b64=PW_B)  # type: ignore[arg-type]
    assert isinstance(unit.password_b64, Secret)
