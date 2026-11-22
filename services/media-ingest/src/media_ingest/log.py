"""One JSON object per line on stdout. Never pass a secret: callers log ids, counts and exception type names only."""
from __future__ import annotations

import json
import sys
import time
from typing import Any

_ROLE = "api"


def set_role(role: str) -> None:
    global _ROLE
    _ROLE = role


def log(event: str, level: str = "info", **fields: Any) -> None:
    record = {"ts": round(time.time(), 3), "level": level, "service": "media-ingest", "role": _ROLE, "event": event,
              **fields}
    sys.stdout.write(json.dumps(record, default=str) + "\n")
    sys.stdout.flush()
