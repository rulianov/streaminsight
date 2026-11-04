"""Structured (one JSON object per line) logging to stdout.

Rule (cycle 11 design 3.4, cycle 12 section 2): never log a value of an input field, a URL query value or a passphrase.
Callers pass ids, field NAMES, counts and exception types only; `safe_url` strips the query and any user info from a URL.
"""
from __future__ import annotations

import json
import sys
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

QUIET = False        # tests switch logging off
SOURCE = ""          # CR name, set by the entry point


def log(event: str, level: str = "info", **fields: Any) -> None:
    if QUIET:
        return
    record = {"ts": round(time.time(), 3), "level": level, "source": SOURCE, "event": event, **fields}
    try:
        sys.stdout.write(json.dumps(record, default=str) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def safe_url(url: str) -> str:
    """scheme://host:port/path without user info, query or fragment (SRT/RIST URLs can carry passphrases in the query)."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        netloc = f"{host}:{parts.port}" if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return "<unparsable url>"
