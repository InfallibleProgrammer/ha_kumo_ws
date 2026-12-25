"""Turn a debug log into recordings of Kumo's status messages, without private details.

    uv run python scripts/log_to_recording.py home-assistant.log out/

Each unit's recordings go in a folder named after its model number (`unknown` if the log does
not have it). Only the fields in KEEP are copied. Serial numbers, IDs, dates and the time zone are
left out, and times are seconds since the first message. Read the result before sharing it.
"""

import ast
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

KEEP = (
    "payloadType",
    "connected",
    "power",
    "operationMode",
    "roomTemp",
    "humidity",
    "spCool",
    "spHeat",
    "fanSpeed",
    "airDirection",
    "twoFiguresCode",
    "unusualFigures",
    "statusDisplay",
    "displayConfig",
    "displayConfigFast",
    "realValues",
)
SESSION_GAP_S = 300  # a longer silence starts a new recording
_LINE = re.compile(
    r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+).*Socket device_update: (\{.*\})", re.ASCII
)


def recordings(lines: list[str]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Model number and messages of each session, oldest first per unit."""
    units: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
    for line in lines:
        if match := _LINE.search(line):
            message = ast.literal_eval(match[2])
            time = datetime.fromisoformat(match[1])
            units.setdefault(message["deviceSerial"], []).append((time, message))
    result: list[tuple[str, list[dict[str, Any]]]] = []
    for messages in units.values():
        previous = start = None
        numbers = (message.get("modelNumber") for _, message in messages)
        # Only full messages have the model number. Keep it safe to use as a folder name.
        number = re.sub(r"[^A-Za-z0-9-]", "_", next(filter(None, numbers), "unknown"))
        for time, message in sorted(messages, key=lambda item: item[0]):
            if previous is None or (time - previous).total_seconds() > SESSION_GAP_S:
                start = time
                result.append((number, []))
            assert start is not None
            kept = {key: message[key] for key in KEEP if key in message}
            result[-1][1].append({"t": round((time - start).total_seconds(), 1), **kept})
            previous = time
    return result


def main(log: str, folder: str) -> None:
    out = Path(folder)
    lines = Path(log).read_text(encoding="utf-8", errors="replace").splitlines()
    for count, (number, messages) in enumerate(recordings(lines), 1):
        path = out / number / f"session_{count}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(message) + "\n" for message in messages))
        print(f"{path}: {len(messages)} messages, {messages[-1]['t']:.0f} s")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
