"""One JSON object per line on stdout. Callers pass CR names, pod uids, actions and reasons; never a spec dump (design 9)."""
from __future__ import annotations

import json
import sys
import time
from typing import Any

QUIET = False        # tests switch logging off


def log(event: str, level: str = "info", **fields: Any) -> None:
    if QUIET:
        return
    record = {"ts": round(time.time(), 3), "level": level, "event": event, **fields}
    try:
        sys.stdout.write(json.dumps(record, default=str) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass
