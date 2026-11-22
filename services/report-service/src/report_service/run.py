"""Process wiring of a replica: HTTP API (always), the export worker (always), and the leader loop.

Leader loop (design 6): every replica tries the PostgreSQL lease every `leader_renew_s`; the holder runs the scheduler tick
(`streamscope.reporting.schedule.due_runs` through the monolith's `Scheduler.tick`, every `scheduler_interval_s`), the source-history sync
(`sources_interval_s`) and the hourly housekeeping. A run is claimed in PostgreSQL before any work (`runs_schedule_claim`), so a leader
change (or two holders for a moment after a stall) can never send a period twice. Losing the lease stops new ticks at once; a run in
progress finishes (it is already claimed).
"""
from __future__ import annotations

import signal
import threading
import time
from typing import Any, Callable

from streamscope.reporting.schedule import Scheduler

from .api import make_handler, serve_http
from .log import log
from .metrics import Metrics
from .upstream import Missing


class LeaderLoop(threading.Thread):
    def __init__(self, svc: Any, store: Any, cfg: Any, metrics: Metrics, clock: Callable[[], float] = time.time) -> None:
        super().__init__(name="leader", daemon=True)
        self.svc, self.store, self.cfg, self.metrics, self.clock = svc, store, cfg, metrics, clock
        self.scheduler = Scheduler(svc, cfg.scheduler_interval_s, clock)
        self.stop_event = threading.Event()
        self.leader = False
        self.epoch = 0
        self.last = {"lease": 0.0, "tick": 0.0, "sources": 0.0, "housekeeping": 0.0}
        self.last_error = ""
        self.beat = time.monotonic()

    def info(self) -> dict[str, Any]:
        return {"me": self.cfg.pod_name, "leader": self.leader, "epoch": self.epoch, "last_tick": self.scheduler.last_tick or None,
                "last_error": self.last_error or self.scheduler.last_error}

    def step(self, now: float | None = None) -> None:
        """One pass (tests call it directly)."""
        now = self.clock() if now is None else now
        self.beat = time.monotonic()
        if now - self.last["lease"] >= self.cfg.leader_renew_s or not self.leader:
            was = self.leader
            self.leader, self.epoch = self.store.try_lead(self.cfg.pod_name, self.cfg.leader_ttl_s)
            self.last["lease"] = now
            if self.leader != was:
                log("leader.changed", leader=self.leader, epoch=self.epoch)
            self.metrics.set("leader", 1 if self.leader else 0)
        if not self.leader:
            return
        if now - self.last["sources"] >= self.cfg.sources_interval_s:
            self.last["sources"] = now
            try:
                n = self.svc.sync_sources(now)
                if n:
                    log("sources.history", appended=n)
            except Missing as exc:
                log("sources.unavailable", level="warning", error=str(exc)[:200])
        if now - self.last["tick"] >= self.cfg.scheduler_interval_s:
            self.last["tick"] = now
            n = self.scheduler.tick(now)
            if n:
                self.metrics.inc("scheduled_runs_total", n)
        if now - self.last["housekeeping"] >= self.cfg.housekeeping_interval_s:
            self.last["housekeeping"] = now
            log("housekeeping.done", **self.svc.housekeeping(now))

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.step()
                self.last_error = ""
            except Exception as exc:                       # noqa: BLE001 - keep leading/scheduling whatever one pass does
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                log("leader.step_failed", level="error", error=self.last_error)
            self.stop_event.wait(min(5.0, self.cfg.leader_renew_s))
        if self.leader:
            try:
                self.store.release_lead(self.cfg.pod_name)
            except Exception:                              # noqa: BLE001
                pass

    def stop(self) -> None:
        self.stop_event.set()
        self.scheduler.stop()


def run_api(cfg: Any, store: Any) -> int:
    from .service import ClusterReportService
    metrics = Metrics("report_")
    svc = ClusterReportService(cfg, store)
    loop = LeaderLoop(svc, store, cfg, metrics)

    def health() -> list[str]:
        stalled = time.monotonic() - loop.beat > max(120.0, 6 * cfg.leader_renew_s)
        return (["leader loop stalled"] if stalled else []) + ([] if svc.worker.is_alive() else ["export worker stopped"])

    httpd = serve_http(cfg.http_port, make_handler(svc, store, metrics, health, loop.info))
    svc.start()
    loop.start()

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping")
        loop.stop()
        svc.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("api.listening", port=cfg.http_port, pod=cfg.pod_name)
    httpd.serve_forever()
    loop.join(timeout=10)
    return 0
