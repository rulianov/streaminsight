"""The time hook behind the vendored rule code. The monolith's `_counter` calls `time.time()` at sample time; in the service the clock is the SAMPLE's
timestamp (`at`), set by the engine before every `_detect` call (single threaded under the engine lock). The vendored module imports this module AS
`time`, so the vendored bodies stay identical to the monolith's apart from the documented `self` -> `st` port (tools/vendor_health.py)."""
from __future__ import annotations

_now: float = 0.0


def set_time(value: float) -> None:
    global _now
    _now = float(value)


def time() -> float:
    return _now
