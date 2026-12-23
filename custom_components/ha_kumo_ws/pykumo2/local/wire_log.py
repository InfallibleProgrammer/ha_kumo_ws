"""Make adapter requests and replies safe to write to the debug log.

What an adapter sends isn't fully known, so text is hidden unless it is known to be harmless.
"""

import json
from collections.abc import Mapping
from typing import Any

from ..util.redact import REDACTED, redact

# Text here describes how the unit runs: modes, fan speeds, vane positions, CN105 frames.
_OPERATING_NODE = "indoorUnit"
_SAFE_TEXT_KEYS = frozenset({"_api_error", "firmwareVersion", "runState"})
# Error values such as "__no_memory".
_ADAPTER_ERROR_PREFIX = "__"
_IDENTIFYING_KEY_PARTS = (
    "addr",
    "dns",
    "gateway",
    "host",
    "latitude",
    "longitude",
    "mac",
    "name",
    "serial",
    "ssid",
    "uuid",
)


def loggable(raw: bytes) -> str:
    """The JSON in raw without secrets or identifying values; only the size if it isn't JSON."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return f"<{len(raw)} bytes, not JSON>"
    return json.dumps(_mask(redact(payload), text_ok=False), separators=(",", ":"))


def _mask(value: Any, *, text_ok: bool) -> Any:
    if isinstance(value, Mapping):
        return {k: _mask_item(k, v, text_ok=text_ok) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask(item, text_ok=text_ok) for item in value]
    if isinstance(value, str) and value and not text_ok:
        return value if value.startswith(_ADAPTER_ERROR_PREFIX) else REDACTED
    return value


def _mask_item(key: str, value: Any, *, text_ok: bool) -> Any:
    lowered = key.lower()
    if value and any(part in lowered for part in _IDENTIFYING_KEY_PARTS):
        return REDACTED
    return _mask(value, text_ok=text_ok or key == _OPERATING_NODE or key in _SAFE_TEXT_KEYS)
