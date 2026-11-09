"""One JSON object per line on stdout. Callers pass ids, counts and reasons; never a webhook URL, token or settings dump."""
from __future__ import annotations

import json
import sys
import time
from typing import Any

QUIET = False        # tests switch logging off
_REDACT: list[str] = []


def redact(*secrets: str) -> None:
    """Register strings that must never reach stdout (webhook URLs, bot tokens). Applied to every log line."""
    for secret in secrets:
        if secret and len(secret) >= 8 and secret not in _REDACT:
            _REDACT.append(secret)


def clean(text: str) -> str:
    for secret in _REDACT:
        text = text.replace(secret, "<redacted>")
    return text


def log(event: str, level: str = "info", **fields: Any) -> None:
    if QUIET:
        return
    record = {"ts": round(time.time(), 3), "level": level, "event": event, **fields}
    try:
        sys.stdout.write(clean(json.dumps(record, default=str)) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass
