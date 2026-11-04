"""Structured (one JSON object per line) logging to stdout.

Rule (cycle 11 design 3.4): never log a value of an input field. Callers pass ids, field NAMES, counts and exception types only.
"""
from __future__ import annotations

import json
import sys
import time
from typing import Any

_ROLE = "pg"
QUIET = False        # tests switch logging off


def set_role(role: str) -> None:
    global _ROLE
    _ROLE = role


def log(event: str, level: str = "info", **fields: Any) -> None:
    if QUIET:
        return
    record = {"ts": round(time.time(), 3), "level": level, "role": _ROLE, "event": event, **fields}
    try:
        sys.stdout.write(json.dumps(record, default=str) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass
