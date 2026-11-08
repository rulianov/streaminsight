"""The time hook behind the vendored `_when` / `render` and the engine (user decision, cycle 10 follow-up): notification text can follow a RUNTIME-selectable zone.

`notify_vendored.py` and `engine.py` import this module AS `time`; the vendored function bodies stay byte-identical to the monolith's. With no zone set (`None`) every call
falls through to the real `time` module (process zone), which is what the replay-parity tests compare against the monolith. The service sets the zone from the persisted
setting (`timezone.py`): `localtime(ts)` then returns a datetime-backed object and `strftime` formats it with the zone's abbreviation (`%Z`: EST/EDT, UTC, CET ...)."""
from __future__ import annotations

import datetime as _dt
import time as _time
from zoneinfo import ZoneInfo

_zone: ZoneInfo | None = None


def set_zone(zone: ZoneInfo | None) -> None:
    global _zone
    _zone = zone


def get_zone() -> ZoneInfo | None:
    return _zone


class _Local:
    __slots__ = ("dt",)

    def __init__(self, dt: _dt.datetime) -> None:
        self.dt = dt


def localtime(ts: float | None = None):
    zone = _zone
    if zone is None:
        return _time.localtime(ts)
    return _Local(_dt.datetime.fromtimestamp(_time.time() if ts is None else ts, zone))


def strftime(fmt: str, t=None) -> str:
    if isinstance(t, _Local):
        return t.dt.strftime(fmt)
    return _time.strftime(fmt) if t is None else _time.strftime(fmt, t)


def __getattr__(name: str):
    return getattr(_time, name)
