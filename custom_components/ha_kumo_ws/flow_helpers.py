"""Form parts and texts used by both the setup and the options screens."""

import ipaddress
from collections.abc import Iterable, Mapping
from typing import Any

import probatio
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
)

from .const import (
    CN105_CODES,
    CONF_CN105_CODES,
    CONF_CN105_ENABLED,
    CONF_FP_ENABLED,
    CONF_FP_SMART_FAN,
    DEFAULT_CN105_CODES,
)
from .pykumo2.credentials.models import UnitCredentials

CONF_BACKUP = "backup"
MAX_SCAN_ADDRESSES = 1024
MAX_SUMMARY_ITEMS = 10
MULTILINE = TextSelector(TextSelectorConfig(multiline=True))
CIDR_LIST = TextSelector(TextSelectorConfig(multiple=True))


def valid_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def valid_cidr(text: str) -> bool:
    try:
        network = ipaddress.ip_network(text, strict=False)
    except ValueError:
        return False
    return network.num_addresses <= MAX_SCAN_ADDRESSES


def unit_label(serial: str, name: str | None) -> str:
    name = name or serial
    return serial if name == serial else f"{name} ({serial})"


def summarize(items: Iterable[str]) -> str:
    """Comma list of the first items; error strings carry serials and reasons only."""
    items = list(items)
    if not items:
        return "-"
    text = ", ".join(items[:MAX_SUMMARY_ITEMS])
    if len(items) > MAX_SUMMARY_ITEMS:
        text += f" (+{len(items) - MAX_SUMMARY_ITEMS})"
    return text


def _cell(text: str) -> str:
    return text.replace("|", "/").replace("\n", " ") or "-"


def unit_rows(units: Mapping[str, UnitCredentials], found: Mapping[str, str] | None) -> str:
    """Markdown rows: serial, label, address, verified. Never secrets."""
    rows = []
    for serial, unit in sorted(units.items()):
        address = (found or {}).get(serial) or unit.address
        if unit.address_pinned:
            address += " (pinned)"
        verified = serial in found if found is not None else unit.verified_at is not None
        rows.append(
            f"| {_cell(serial)} | {_cell(unit.label)} | {_cell(address)} | "
            f"{'yes' if verified else 'no'} |"
        )
    return "\n".join(rows) or "| - | - | - | - |"


def cn105_schema() -> probatio.Schema:
    return probatio.Schema(
        {
            probatio.Required(CONF_CN105_ENABLED, default=False): BooleanSelector(),
            probatio.Optional(
                CONF_CN105_CODES, default=[str(code) for code in DEFAULT_CN105_CODES]
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[str(code) for code in CN105_CODES],
                    multiple=True,
                    translation_key="cn105_codes",
                )
            ),
        }
    )


def control_defaults_schema() -> probatio.Schema:
    return probatio.Schema(
        {
            probatio.Required(CONF_FP_SMART_FAN, default=False): BooleanSelector(),
            probatio.Required(CONF_FP_ENABLED, default=False): BooleanSelector(),
        }
    )


def control_defaults(user_input: Mapping[str, Any]) -> dict[str, bool]:
    return {key: bool(user_input.get(key)) for key in (CONF_FP_SMART_FAN, CONF_FP_ENABLED)}


def cn105_options(user_input: Mapping[str, Any]) -> dict[str, Any]:
    codes = {int(code) for code in user_input.get(CONF_CN105_CODES) or []}
    return {
        CONF_CN105_ENABLED: bool(user_input[CONF_CN105_ENABLED]),
        CONF_CN105_CODES: [code for code in CN105_CODES if code in codes],
    }
