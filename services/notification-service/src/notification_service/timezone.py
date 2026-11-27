"""Runtime timezone setting. Modes (stored as one string in `runtime_settings.timezone`, default `server`):
  utc            UTC
  server         NT_SERVER_TIMEZONE (default America/New_York): parity with the monolith, which prints the server's local zone
  zone:<IANA>    any IANA zone (validated with zoneinfo; the user's own zone)
The effective IANA name is what the UI and every other service should read (archive/cycles-0-25:docs/cycle10-implementation.md, "Timezone for the UI")."""
from __future__ import annotations

import datetime as dt
import re
import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import tzclock

KEY = "timezone"
DEFAULT_MODE = "server"
NAME = re.compile(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}")


def parse(mode: Any) -> str:
    """Normalise and validate a mode string; ValueError (HTTP 400) when it is not one of the three forms or the zone does not exist."""
    if not isinstance(mode, str):
        raise ValueError("timezone must be a string: utc, server or zone:<IANA name>")
    mode = mode.strip()
    if mode in ("utc", "server"):
        return mode
    if mode.startswith("zone:"):
        name = mode[5:].strip()
        if not NAME.fullmatch(name):
            raise ValueError(f"invalid time zone name {name!r}")
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError(f"unknown time zone {name!r} (use an IANA name such as America/New_York)") from None
        return f"zone:{name}"
    raise ValueError("timezone must be utc, server or zone:<IANA name>")


def resolve(mode: str, server_timezone: str) -> ZoneInfo:
    if mode == "utc":
        return ZoneInfo("UTC")
    if mode == "server":
        return ZoneInfo(server_timezone)
    return ZoneInfo(mode[5:])


def describe(mode: str, server_timezone: str, now: float | None = None) -> dict[str, Any]:
    zone = resolve(mode, server_timezone)
    at = dt.datetime.fromtimestamp(time.time() if now is None else now, zone)
    return {"mode": mode, "effective": zone.key, "abbreviation": at.strftime("%Z"), "utc_offset_s": int(at.utcoffset().total_seconds()),
            "server_timezone": server_timezone, "modes": ["utc", "server", "zone:<IANA name>"]}


def apply(mode: str, server_timezone: str) -> ZoneInfo:
    zone = resolve(mode, server_timezone)
    tzclock.set_zone(zone)
    return zone
