"""Secret redaction for logs and diagnostics."""

import re
from collections.abc import Mapping
from typing import Any

REDACTED = "**REDACTED**"

SECRET_SUBSTRINGS = (
    "password",
    "token",
    "crypto",
    "secret",
    "cookie",
    "authorization",
    "api-key",
    "apikey",
    "api_key",
)
SECRET_EXACT = frozenset(
    {"m", "access", "refresh", "error", "errors", "message", "detail", "description"}
)

# Parts of keys whose values identify a unit, a home or a person.
IDENTIFYING_KEY_PARTS = (
    "addr",
    "dns",
    "email",
    "gateway",
    "host",
    "latitude",
    "longitude",
    "mac",
    "name",
    "serial",
    "site",
    "ssid",
    "userid",
    "uuid",
)

_M_PARAM = re.compile(r"([?&]m=)[^&#]*")
_ID_IN_PATH = re.compile(r"(/(?:devices|sites)/)(?!send-command)([^/?#]+)")


def _is_secret(key: object) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    return lowered in SECRET_EXACT or any(part in lowered for part in SECRET_SUBSTRINGS)


def redact(obj: Any) -> Any:
    """Return a deep copy of obj with secret values replaced."""
    if isinstance(obj, Mapping):
        return {k: REDACTED if _is_secret(k) else redact(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [redact(v) for v in obj]
    return obj


def redact_url(url: str) -> str:
    """Mask the m= signature query parameter."""
    return _M_PARAM.sub(rf"\g<1>{REDACTED}", url)


def identifies(key: object) -> bool:
    """True if a value under key can identify a unit, a home or a person."""
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    return any(part in lowered for part in IDENTIFYING_KEY_PARTS)


def redact_ids(obj: Any) -> Any:
    """Like redact, and also hide identifying values; units keep the end of their serial."""
    if isinstance(obj, Mapping):
        return {k: _redact_id(k, v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [redact_ids(v) for v in obj]
    return obj


def _redact_id(key: object, value: Any) -> Any:
    if key == "deviceSerial" and isinstance(value, str):
        return short_serial(value)
    if _is_secret(key) or (value and identifies(key)):
        return REDACTED
    return redact_ids(value)


def short_path(path: str) -> str:
    """An API path with only the end of the serial number or site ID in it."""
    return _ID_IN_PATH.sub(lambda match: match[1] + short_serial(match[2]), path)


def short_serial(serial: str) -> str:
    """The end of a serial number: enough to tell units apart in a log."""
    return f"…{serial[-4:]}"
