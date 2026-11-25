"""Job pod: claim one queued comparison, run it with the unmodified PqJobs run loop, exit.

A failed comparison is a SUCCESSFUL pod (the failure is recorded in the database). A crash leaves the row
`running` with a stale heartbeat; the API reaper re-queues it (max attempts, then `failed`).
"""
from __future__ import annotations

import signal
import threading
import time
from typing import Any

from .adapters import RunAdapter
from .config import Config
from .log import log


class Heartbeat(threading.Thread):
    """Every `interval` s: refresh heartbeat + progress. 0 rows updated means the row was deleted (cancel) or
    taken over by the reaper: kill the comparison. After that it keeps killing until stopped, which covers a
    cancel that lands before the child process exists."""

    def __init__(self, adapter: RunAdapter, job: dict[str, Any], store: Any, pod: str, interval: float) -> None:
        super().__init__(name="heartbeat", daemon=True)
        self.adapter, self.job, self.store, self.pod, self.interval = adapter, job, store, pod, interval
        self.halt = threading.Event()
        self.cancelled = False

    def live(self) -> dict[str, Any]:
        """Cycle 28: stage/stage_started/frames_* of the monolith worker's `PROGRESS p stage done total` line, as
        PqJobs._run stored them on the job. Missing or malformed values are left out (old monolith: progress only)."""
        job, out = self.job, {}
        stage = job.get("stage")
        if isinstance(stage, str) and stage:
            out["stage"] = stage
        for key in ("stage_started", "frames_done", "frames_total"):
            value = job.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and value >= 0:
                out[key] = float(value) if key == "stage_started" else int(value)
        return out

    def beat(self) -> None:
        if self.cancelled:
            self.adapter._kill()
            return
        if self.job.get("status") != "running":      # finished: the run loop is saving the final state
            return
        try:
            alive = self.store.heartbeat(self.job["id"], self.pod, float(self.job.get("progress") or 0.0), self.live())
        except Exception as exc:  # DB hiccup: keep running; the reaper only acts after PQ_STALE_S
            log("heartbeat.error", level="warning", id=self.job["id"], error=str(exc))
            return
        if not alive:
            self.cancelled = True
            log("job.cancel", id=self.job["id"], reason="row deleted or no longer owned")
            self.adapter.cancel()

    def run(self) -> None:
        while not self.halt.wait(self.interval):
            self.beat()


def run_worker(cfg: Config, store: Any, install_signals: bool = True, on_adapter: Any = None) -> int:
    job = store.claim(cfg.pod_name)
    if job is None:
        log("worker.idle", msg="nothing queued")
        return 0
    log("job.claimed", id=job["id"], pod=cfg.pod_name, output=job["output"]["name"], reference=job["reference"]["name"])
    adapter = RunAdapter(job, cfg.work_dir, cfg.threads, store, cfg.results_dir, cfg.pod_name, cfg.sig_cache_dir)
    adapter.cache_pin_days = cfg.cache_pin_days      # cycle 24: signatures of the finished comparison stay pinned
    from .cache import worker_env
    worker_env(cfg)                                  # cycle 24: where the job's signature leases go

    def on_term(signum: int, _frame: Any) -> None:
        log("worker.sigterm", id=job["id"])
        adapter.stopping.set()
        adapter._kill()

    if install_signals:
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
    if on_adapter:
        on_adapter(adapter)
    beat = Heartbeat(adapter, job, store, cfg.pod_name, cfg.heartbeat_s)
    beat.start()
    started = time.time()
    try:
        adapter._run(job)
    finally:
        beat.halt.set()
    if adapter.stopping.is_set() and job["status"] == "running":
        # SIGTERM arrived before the child started: _run returned without saving. Give the job back.
        store.release(job["id"], cfg.pod_name)
        log("job.released", id=job["id"])
    log("job.finished", id=job["id"], status=job["status"], seconds=round(time.time() - started, 1),
        cancelled=beat.cancelled)
    return 0
