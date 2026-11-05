"""Job pod: claim one queued row, run the unmodified streamscope run_job("analyze"), store report + outbox rows, exit.

The analysis must go through run_job (a child process): the child's json.dumps(default=str) + json.loads changes the report
(int dict keys become strings, non-JSON values become str), and the report must be exactly what legacy stores.
A failed analysis is a SUCCESSFUL pod (the failure is in the row). A crash leaves the row `running` with a stale heartbeat;
the API reaper re-queues it (max attempts, then `failed`).
"""
from __future__ import annotations

import json
import signal
import threading
import time
from typing import Any, Callable

import psutil
from streamscope.worker import run_job

from . import events
from .config import Config
from .log import log


def kill_descendants() -> int:
    killed = 0
    for child in psutil.Process().children(recursive=True):
        try:
            child.kill()
            killed += 1
        except psutil.NoSuchProcess:
            pass
    return killed


class State:
    def __init__(self) -> None:
        self.progress = 0.0
        self.stopping = threading.Event()      # SIGTERM: give the row back
        self.cancelled = False                 # row no longer ours (reaped or deleted)

    def set_progress(self, value: float) -> None:
        self.progress = float(value)


class Heartbeat(threading.Thread):
    def __init__(self, analysis_id: int, pod: str, store: Any, state: State, interval: float, kill: Callable[[], int]) -> None:
        super().__init__(name="heartbeat", daemon=True)
        self.id, self.pod, self.store, self.state, self.interval, self.kill = analysis_id, pod, store, state, interval, kill
        self.halt = threading.Event()

    def beat(self) -> None:
        if self.state.cancelled or self.state.stopping.is_set():
            self.kill()
        if self.state.cancelled:
            return
        try:
            alive = self.store.heartbeat(self.id, self.pod, self.state.progress)
        except Exception as exc:     # DB hiccup: keep running; the reaper only acts after TA_STALE_S
            log("heartbeat.error", level="warning", id=self.id, error=str(exc)[:200])
            return
        if not alive:
            self.state.cancelled = True
            log("job.cancel", id=self.id, reason="row no longer owned (reaped or deleted)")
            self.kill()

    def run(self) -> None:
        while not self.halt.wait(self.interval):
            self.beat()


def _retry(fn: Callable[[], Any], what: str, tries: int = 5, pause: float = 2.0) -> Any:
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as exc:
            log("store.error", level="error", what=what, attempt=attempt, error=str(exc)[:300])
            if attempt == tries:
                raise
            time.sleep(pause)


def run_worker(cfg: Config, store: Any, install_signals: bool = True, runner: Callable[..., Any] = run_job,
               kill: Callable[[], int] = kill_descendants, on_started: Callable[[State], None] | None = None) -> int:
    job = store.claim(cfg.pod_name)
    if job is None:
        log("worker.idle", msg="nothing queued")
        return 0
    analysis_id, path, created_ms = job["id"], job["path"], job.get("created_ms")
    producer = f"ts-analysis@{cfg.version}"
    log("job.claimed", id=analysis_id, path=path, pod=cfg.pod_name)
    state = State()

    def on_term(signum: int, _frame: Any) -> None:
        log("worker.sigterm", id=analysis_id)
        state.stopping.set()
        kill()

    if install_signals:
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
    if on_started:
        on_started(state)
    beat = Heartbeat(analysis_id, cfg.pod_name, store, state, cfg.heartbeat_s, kill)
    beat.start()
    started = time.time()
    result_text: str | None = None
    evts: list[tuple[str, str, str]] = []
    error: str | None = None
    try:
        # Unchanged legacy call (monitor.py analyze_async): no timeout, no isolation, path not resolved again.
        result = runner("analyze", {"path": path}, state.set_progress)
        if state.stopping.is_set() or state.cancelled:
            raise InterruptedError("stopped")
        # Legacy order: events first (KeyError 'scte35' fails the analysis), then the report.
        evts = events.success_events(analysis_id, path, result, producer, created_ms=created_ms)
        result_text = json.dumps(result) if result else None
    except Exception as exc:
        if not (state.stopping.is_set() or state.cancelled):
            error = str(exc)
        elif not isinstance(exc, InterruptedError):
            log("job.interrupted", id=analysis_id, error=str(exc)[:200])
    finally:
        beat.halt.set()
        beat.join(timeout=5)
    if state.stopping.is_set():
        if _retry(lambda: store.release(analysis_id, cfg.pod_name), "release"):
            log("job.released", id=analysis_id)
        status = "released"
    elif state.cancelled:
        log("job.abandoned", id=analysis_id, msg="row was taken over by the reaper or deleted")
        status = "abandoned"
    elif error is None:
        stored = _retry(lambda: store.complete(analysis_id, cfg.pod_name, result_text, evts), "complete")
        log("job.saved", id=analysis_id, status="complete", stored=stored, scte35=len(evts) - 1)
        status = "complete"
    else:
        failure = events.failure_events(analysis_id, path, error, producer)
        stored = _retry(lambda: store.fail(analysis_id, cfg.pod_name, error, failure), "fail")
        log("job.saved", id=analysis_id, status="failed", stored=stored, error=error)
        status = "failed"
    log("job.finished", id=analysis_id, status=status, seconds=round(time.time() - started, 1))
    return 0
