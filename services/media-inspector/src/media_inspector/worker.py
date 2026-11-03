"""Proxy job pod: claim one queued proxy, build it with the unmodified ProxyManager._build, record the result, exit.

A failed build is a SUCCESSFUL pod (the failure is recorded in the database). A crash leaves the row `running` with a
stale heartbeat; the API reaper re-queues it (max attempts, then `failed`).
_build publishes in the right order itself (meta <key>.json, then <key>.tmp.mp4 -> <key>.mp4), so a reader never sees an
MP4 without its meta. No job timeout (legacy has none); the Job's activeDeadlineSeconds is the backstop.
"""
from __future__ import annotations

import signal
import threading
import time
from pathlib import Path
from typing import Any, Callable

import psutil
from streamscope import media

from .adapters import decoder_revision
from .config import Config
from .log import log


def kill_descendants() -> int:
    """SIGKILL every descendant of this process (_build/run_job do not expose their Popen; psutil is a baseline dependency)."""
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
        self.stopping = threading.Event()      # SIGTERM: give the job back
        self.cancelled = False                 # row no longer ours (reaped)


class Heartbeat(threading.Thread):
    """Every `interval` s: refresh heartbeat and progress (read from the live job dict). 0 rows updated means the job was
    reaped: kill the descendants (and keep killing, which covers a stop that lands before the child exists)."""

    def __init__(self, key: str, pod: str, store: Any, state: State, interval: float, kill: Callable[[], int],
                 progress: Callable[[], float]) -> None:
        super().__init__(name="heartbeat", daemon=True)
        self.key, self.pod, self.store, self.state, self.interval = key, pod, store, state, interval
        self.kill, self.progress = kill, progress
        self.halt = threading.Event()

    def beat(self) -> None:
        if self.state.cancelled or self.state.stopping.is_set():
            self.kill()
        if self.state.cancelled:
            return                                 # (when stopping, keep heartbeating until the row is released)
        try:
            alive = self.store.heartbeat(self.key, self.pod, self.progress())
        except Exception as exc:   # DB hiccup: keep running; the reaper only acts after MI_STALE_S
            log("heartbeat.error", level="warning", key=self.key, error=str(exc)[:200])
            return
        if not alive:
            self.state.cancelled = True
            log("job.cancel", key=self.key, reason="row no longer owned (reaped)")
            self.kill()

    def run(self) -> None:
        while not self.halt.wait(self.interval):
            self.beat()


def _retry(fn: Callable[[], Any], what: str, tries: int = 5, pause: float = 2.0) -> Any:
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as exc:     # DB unreachable: retry, then crash (the reaper re-queues the job)
            log("store.error", level="error", what=what, attempt=attempt, error=str(exc)[:300])
            if attempt == tries:
                raise
            time.sleep(pause)


def run_worker(cfg: Config, store: Any, install_signals: bool = True,
               kill: Callable[[], int] = kill_descendants, on_started: Callable[[State], None] | None = None,
               manager_factory: Callable[[Path], Any] = media.ProxyManager) -> int:
    log("decoder.revision", **decoder_revision())
    job = store.claim(cfg.pod_name)
    if job is None:
        log("worker.idle", msg="nothing queued")
        return 0
    key, params = job["key"], job["params"]
    log("job.claimed", key=key, pod=cfg.pod_name, params=params)
    state = State()
    pm = manager_factory(cfg.cache_path)
    pm.jobs[key] = dict(job["doc"])
    live = pm.jobs[key]

    def on_term(signum: int, _frame: Any) -> None:
        log("worker.sigterm", key=key)
        state.stopping.set()
        kill()

    if install_signals:
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
    if on_started:
        on_started(state)
    beat = Heartbeat(key, cfg.pod_name, store, state, cfg.heartbeat_s, kill, lambda: float(live.get("progress", 0.0)))
    beat.start()
    started = time.time()
    try:
        # _build catches every exception into status=failed + error; it only returns with the job dict updated.
        pm._build(key, Path(params["path"]), int(params["stream"]), params["deint"], params["parity"],
                  int(params["width"]))
    except BaseException as exc:      # defensive: _build should never raise (e.g. KeyboardInterrupt from SIGINT)
        live.update({"status": "failed", "error": str(exc) or exc.__class__.__name__})
    finally:
        beat.halt.set()
        beat.join(timeout=5)
    status = live.get("status")
    if status != "complete":
        (pm.dir / f"{key}.tmp.mp4").unlink(missing_ok=True)       # no partial MP4 left behind
    if state.stopping.is_set() and status != "complete":
        # SIGTERM / drain: give the job back (not an attempt); the next attempt overwrites any leftover (-y).
        if _retry(lambda: store.release(key, cfg.pod_name), "release"):
            log("job.released", key=key)
    elif state.cancelled and status != "complete":
        log("job.abandoned", key=key, msg="row was taken over by the reaper")
    else:
        final = "complete" if status == "complete" else "failed"
        doc = dict(live) if final == "complete" else {"key": key, "status": "failed", "progress": live.get("progress", 0.0),
                                                      "error": live.get("error") or "proxy encode failed"}
        stored = _retry(lambda: store.finish(key, cfg.pod_name, final, doc), "finish")
        log("job.saved", key=key, status=final, stored=stored, error=doc.get("error"))
    log("job.finished", key=key, status=status, seconds=round(time.time() - started, 1))
    return 0
