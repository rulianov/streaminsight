"""Report periods, time zones and schedule instants (cycle 22 W2, design 2.1 and 6).

All APIs keep UTC epoch seconds; only period boundaries and labels follow the report zone. A day is local midnight to
local midnight (23 h or 25 h on DST days), weeks start on Monday (ISO 8601). A wall time that does not exist (spring
forward) resolves to the first valid instant after it; a repeated wall time (fall back) resolves to its first occurrence.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PRESETS = ("last_1h", "last_24h", "today", "yesterday", "last_7d", "this_week", "last_week", "last_30d", "this_month",
           "last_month", "custom")
PRESET_LABELS = {"last_1h": "Last hour", "last_24h": "Last 24 hours", "today": "Today", "yesterday": "Yesterday",
                 "last_7d": "Last 7 days", "this_week": "This week", "last_week": "Last week", "last_30d": "Last 30 days",
                 "this_month": "This month", "last_month": "Last month", "custom": "Custom"}
FREQ_PRESET = {"daily": "yesterday", "weekly": "last_week", "monthly": "last_month"}
MAX_RANGE_S = 400 * 86400
LOCAL = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?")
ZONE_NAME = re.compile(r"[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+){0,2}")


def zone(name: str) -> ZoneInfo:
    if not name or not ZONE_NAME.fullmatch(name):
        raise ValueError(f"unknown time zone {name!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(f"unknown time zone {name!r}") from None


def server_zone(settings: dict[str, Any] | None = None) -> str:
    """IANA name of the runtime zone: `timezone` in config.json, else $TZ, else the /etc/localtime link, else UTC.
    (The monolith formats in its process zone; on the lab that is America/New_York.)"""
    for candidate in ((settings or {}).get("timezone"), os.environ.get("TZ", "").lstrip(":")):
        if candidate:
            try:
                zone(candidate)
                return candidate
            except ValueError:
                pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            name = target.split("zoneinfo/", 1)[1]
            zone(name)
            return name
    except (OSError, ValueError):
        pass
    try:
        name = Path("/etc/timezone").read_text().strip()
        zone(name)
        return name
    except (OSError, ValueError):
        return "UTC"


def resolve_zone(spec: str | None, settings_zone: str) -> str:
    """Definition zone: `settings` (default) = the runtime zone, `utc`, or `zone:<IANA>`; a bare IANA name is accepted."""
    spec = (spec or "settings").strip()
    if spec == "settings":
        return settings_zone
    if spec.lower() == "utc":
        return "UTC"
    name = spec[5:] if spec.startswith("zone:") else spec
    zone(name)
    return name


def local_instant(y: int, m: int, d: int, hh: int, mm: int, tz: ZoneInfo, ss: int = 0) -> float:
    """Epoch of a local wall time: first occurrence when repeated, first valid instant after it when skipped."""
    naive = datetime(y, m, d, hh, mm, ss)
    first = naive.replace(tzinfo=tz, fold=0)
    ts = first.timestamp()
    back = datetime.fromtimestamp(ts, tz).replace(tzinfo=None)
    if back == naive:
        return ts
    # nonexistent wall time: the transition lies between the fold=1 and fold=0 readings
    lo, hi = sorted((naive.replace(tzinfo=tz, fold=1).timestamp(), ts))
    lo, hi = int(lo), int(hi) + 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if datetime.fromtimestamp(mid, tz).replace(tzinfo=None) >= naive:
            hi = mid
        else:
            lo = mid
    return float(hi)


def midnight(day: date, tz: ZoneInfo) -> float:
    return local_instant(day.year, day.month, day.day, 0, 0, tz)


def local_date(ts: float, tz: ZoneInfo) -> date:
    return datetime.fromtimestamp(ts, tz).date()


def parse_local(value: Any, tz: ZoneInfo) -> float:
    """`YYYY-MM-DDTHH:MM[:SS]` in the report zone, or epoch seconds (number)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    if re.fullmatch(r"\d{9,11}(\.\d+)?", text):
        return float(text)
    m = LOCAL.fullmatch(text)
    if not m:
        raise ValueError("custom range times must look like 2026-11-20T07:00")
    y, mo, d, hh, mi, ss = (int(x) if x else 0 for x in m.groups())
    try:
        return local_instant(y, mo, d, hh, mi, tz, ss)
    except ValueError:
        raise ValueError(f"{text} is not a valid date and time") from None


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def month_start(day: date) -> date:
    return day.replace(day=1)


def add_months(day: date, n: int) -> date:
    y, m = divmod(day.month - 1 + n, 12)
    return date(day.year + y, m + 1, 1)


def period(rng: dict[str, Any] | None, zone_name: str, now: float) -> dict[str, Any]:
    """{from, to, preset, label} of a range definition evaluated at `now` in `zone_name`."""
    rng = rng or {}
    preset = rng.get("preset") or "last_24h"
    if preset not in PRESETS:
        raise ValueError(f"unknown range {preset!r}")
    tz = zone(zone_name)
    today = local_date(now, tz)
    if preset == "last_1h":
        start, end = now - 3600, now
    elif preset == "last_24h":
        start, end = now - 86400, now
    elif preset == "last_7d":
        start, end = now - 7 * 86400, now
    elif preset == "last_30d":
        start, end = now - 30 * 86400, now
    elif preset == "today":
        start, end = midnight(today, tz), now
    elif preset == "yesterday":
        start, end = midnight(today - timedelta(days=1), tz), midnight(today, tz)
    elif preset == "this_week":
        start, end = midnight(week_start(today), tz), now
    elif preset == "last_week":
        start, end = midnight(week_start(today) - timedelta(days=7), tz), midnight(week_start(today), tz)
    elif preset == "this_month":
        start, end = midnight(month_start(today), tz), now
    elif preset == "last_month":
        start, end = midnight(add_months(month_start(today), -1), tz), midnight(month_start(today), tz)
    else:
        start, end = parse_local(rng.get("from"), tz), parse_local(rng.get("to"), tz)
        if end > now:
            end = now
    if end <= start:
        raise ValueError("the end of the range must be after its start")
    if end - start > MAX_RANGE_S:
        raise ValueError("a report covers at most 400 days")
    return {"from": start, "to": end, "preset": preset, "label": label(start, end, preset, tz)}


def label(start: float, end: float, preset: str, tz: ZoneInfo) -> str:
    a, b = datetime.fromtimestamp(start, tz), datetime.fromtimestamp(end, tz)
    day_edges = a.hour == a.minute == 0 and b.hour == b.minute == 0
    if preset in ("yesterday",) or (day_edges and (b.date() - a.date()).days == 1):
        return a.strftime("%Y-%m-%d")
    if preset == "last_month" or (day_edges and a.day == 1 and b.day == 1 and add_months(a.date(), 1) == b.date()):
        return a.strftime("%Y-%m")
    if day_edges:
        return f"{a:%Y-%m-%d} to {(b - timedelta(days=1)):%Y-%m-%d}"
    return f"{a:%Y-%m-%d %H:%M} to {b:%Y-%m-%d %H:%M}"


def offsets(start: float, end: float, zone_name: str) -> list[str]:
    """Distinct UTC offsets used in [start, end] (two on a DST change)."""
    tz = zone(zone_name)
    seen: list[str] = []
    t = start
    while True:
        off = datetime.fromtimestamp(min(t, end), tz).strftime("%z")
        off = f"{off[:3]}:{off[3:]}"
        if off not in seen:
            seen.append(off)
        if t >= end:
            break
        t = min(end, t + 3600 * 6)
    return seen


def day_edges(start: float, end: float, zone_name: str, limit: int = 400) -> list[tuple[str, float, float]]:
    """Local days overlapping [start, end): (YYYY-MM-DD, day start clipped, day end clipped)."""
    tz = zone(zone_name)
    day = local_date(start, tz)
    out = []
    while len(out) < limit:
        a, b = midnight(day, tz), midnight(day + timedelta(days=1), tz)
        if a >= end:
            break
        out.append((day.isoformat(), max(a, start), min(b, end)))
        day += timedelta(days=1)
    return out


# ------------------------------------------------------------------------------------------------ schedule instants
def _hhmm(value: Any) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value or "07:00"))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError("schedule time must be HH:MM")
    return int(m.group(1)), int(m.group(2))


def run_day(freq: str, day: date, weekday: int, monthday: int) -> bool:
    """Whether a scheduled run falls on local `day` (weekday 1 = Monday ... 7; monthday 1..28 or -1 = last day)."""
    if freq == "daily":
        return True
    if freq == "weekly":
        return day.isoweekday() == weekday
    if freq == "monthly":
        if monthday == -1:
            return (day + timedelta(days=1)).day == 1
        return day.day == monthday
    raise ValueError("schedule frequency must be daily, weekly or monthly")


def run_instants(schedule: dict[str, Any], zone_name: str, after: float, until: float, limit: int = 7) -> list[float]:
    """Scheduled run instants in (after, until], newest `limit` (missed runs after downtime are run once, at most 7)."""
    tz = zone(zone_name)
    freq = schedule.get("freq", "daily")
    hh, mm = _hhmm(schedule.get("at"))
    weekday, monthday = int(schedule.get("weekday") or 1), int(schedule.get("monthday") or 1)
    lookback = {"daily": 10, "weekly": 70, "monthly": 300}.get(freq, 10)
    first = max(local_date(after, tz), local_date(until, tz) - timedelta(days=lookback))
    day, out = first, []
    last = local_date(until, tz)
    while day <= last:
        if run_day(freq, day, weekday, monthday):
            t = local_instant(day.year, day.month, day.day, hh, mm, tz)
            if after < t <= until:
                out.append(t)
        day += timedelta(days=1)
    return out[-limit:]


def scheduled_period(schedule: dict[str, Any], run_at: float, zone_name: str) -> dict[str, Any]:
    """The closed period a scheduled run at `run_at` reports: daily -> yesterday, weekly -> last week, monthly -> last month."""
    preset = FREQ_PRESET.get(schedule.get("freq", "daily"), "yesterday")
    return period({"preset": preset}, zone_name, run_at)


def next_run(schedule: dict[str, Any], zone_name: str, now: float) -> float | None:
    tz = zone(zone_name)
    freq = schedule.get("freq", "daily")
    hh, mm = _hhmm(schedule.get("at"))
    weekday, monthday = int(schedule.get("weekday") or 1), int(schedule.get("monthday") or 1)
    day = local_date(now, tz)
    for _ in range(64):
        if run_day(freq, day, weekday, monthday):
            t = local_instant(day.year, day.month, day.day, hh, mm, tz)
            if t > now:
                return t
        day += timedelta(days=1)
    return None


def utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()
