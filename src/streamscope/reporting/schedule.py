"""Scheduled report runs (cycle 22 W2, design 6).

A thread wakes every 30 s and asks which scheduled runs are due: for each enabled schedule, the run instants after the
schedule was enabled (`schedule.since`) up to now, at most the last 7 (missed runs after downtime run once each), minus
the periods already recorded in `rpt_runs` (trigger `schedule`). The run row is inserted before the work starts and the
insert refuses a second row for the same definition and period, so a restart neither loses nor duplicates a run. Runs
execute one at a time in this thread at low priority.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from . import periods
from .rollup import lower_priority

LOG = logging.getLogger("streamscope.reporting")
MISSED_MAX = 7


def due_runs(definitions: list[dict[str, Any]], zone_of: Callable[[dict[str, Any]], str],
             done: Callable[[str, float], set[float]], now: float) -> list[tuple[dict[str, Any], float, dict[str, Any]]]:
    """[(definition, run_at, period)] in time order."""
    out = []
    for d in definitions:
        sch = d.get("schedule") or {}
        if not sch.get("enabled"):
            continue
        try:
            zone = zone_of(d)
            since = float(sch.get("since") or d.get("updated") or now)
            instants = periods.run_instants(sch, zone, since, now, limit=MISSED_MAX)
        except ValueError as exc:
            LOG.warning("report %s: bad schedule: %s", d.get("id"), exc)
            continue
        if not instants:
            continue
        seen = done(d["id"], since - 400 * 86400)
        for t in instants:
            p = periods.scheduled_period(sch, t, zone)
            if p["from"] not in seen:
                out.append((d, t, p))
    return sorted(out, key=lambda x: x[1])


class Scheduler(threading.Thread):
    def __init__(self, service: Any, interval_s: float = 30.0, clock: Callable[[], float] = time.time) -> None:
        super().__init__(name="report-scheduler", daemon=True)
        self.service = service
        self.interval_s = interval_s
        self.clock = clock
        self.stop_event = threading.Event()
        self.last_error = ""
        self.last_tick = 0.0

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        lower_priority()
        self.stop_event.wait(5)  # let the rollup catch its first windows after a start
        while not self.stop_event.is_set():
            try:
                self.tick(self.clock())
            except Exception as exc:  # noqa: BLE001 - keep scheduling whatever one definition does
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.exception("report scheduler failed")
            self.stop_event.wait(self.interval_s)

    def tick(self, now: float) -> int:
        self.last_tick = now
        svc = self.service
        n = 0
        for definition, run_at, period in due_runs(svc.rs.docs("definitions"), svc.zone_of, svc.rs.scheduled_periods, now):
            if self.stop_event.is_set():
                break
            if svc.run_scheduled(definition, period, run_at):
                n += 1
        return n
