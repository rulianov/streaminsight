"""Job pod: claim one queued job of this worker class, run it with the unmodified streamscope run_job, publish, exit.

A failed job is a SUCCESSFUL pod (the failure is recorded in the database). A crash leaves the row `running` with a
stale heartbeat; the API reaper re-queues it (max attempts, then `failed`).
Publish order: artifacts directory, then <key>.json, then the DB row, so a reader never sees `complete` without a result.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import threading
import time
from pathlib import Path
from typing import Any, Callable

import psutil
from streamscope.worker import run_job

from .cache import job_spec
from .config import Config
from .log import log

MEDIA_TIMEOUT_S = 1800        # media_jobs.py:47-48 (isolate=True: killpg on timeout)
AUDIO_TIMEOUT_S = 3600        # monitor.py:2341-2346 (not isolated)


def kill_descendants() -> int:
    """SIGKILL every descendant of this process (run_job does not expose its Popen; psutil is a baseline dependency)."""
    killed = 0
    for child in psutil.Process().children(recursive=True):
        try:
            child.kill()
            killed += 1
        except psutil.NoSuchProcess:
            pass
    return killed


class State:
    """Shared between the run (progress callback) and the heartbeat thread."""

    def __init__(self) -> None:
        self.progress = 0.0
        self.stopping = threading.Event()      # SIGTERM: give the job back
        self.cancelled = False                 # row no longer ours (reaped)

    def set_progress(self, value: float) -> None:
        self.progress = float(value)


class Heartbeat(threading.Thread):
    """Every `interval` s: refresh heartbeat and progress. 0 rows updated means the job was reaped: kill the
    descendants (and keep killing, which covers a stop that lands before the child exists)."""

    def __init__(self, key: str, pod: str, store: Any, state: State, interval: float, kill: Callable[[], int]) -> None:
        super().__init__(name="heartbeat", daemon=True)
        self.key, self.pod, self.store, self.state, self.interval, self.kill = key, pod, store, state, interval, kill
        self.halt = threading.Event()

    def beat(self) -> None:
        if self.state.cancelled or self.state.stopping.is_set():
            self.kill()
        if self.state.cancelled:
            return                                 # (when stopping, keep heartbeating until the row is released)
        try:
            alive = self.store.heartbeat(self.key, self.pod, self.state.progress)
        except Exception as exc:   # DB hiccup: keep running; the reaper only acts after MB_STALE_S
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


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp"
    tmp.write_text(text)
    tmp.replace(path)


def publish_artifacts(work: Path, cache: Path, key: str, result: Any) -> None:
    """Copy only the files named in result["artifacts"] to cache/media-jobs/artifacts/<key>/ (tmp dir + rename)."""
    names = [item["file"] for item in (result.get("artifacts", []) if isinstance(result, dict) else [])]
    if not names:
        return
    base = cache / "media-jobs" / "artifacts"
    base.mkdir(parents=True, exist_ok=True)
    tmp, final = base / f".{key}.tmp", base / key
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    for name in names:
        if name != Path(name).name:
            raise ValueError(f"unexpected artifact name {name!r}")
        shutil.copyfile(work / name, tmp / name)
    shutil.rmtree(final, ignore_errors=True)
    tmp.rename(final)


def run_worker(cfg: Config, store: Any, install_signals: bool = True, runner: Callable[..., Any] = run_job,
               kill: Callable[[], int] = kill_descendants, on_started: Callable[[State], None] | None = None) -> int:
    job = store.claim(cfg.pod_name, cfg.tasks)
    if job is None:
        log("worker.idle", msg="nothing queued", worker_class=cfg.worker_class)
        return 0
    key, task, params = job["key"], job["task"], job["params"]
    log("job.claimed", key=key, task=task, pod=cfg.pod_name)
    state = State()
    cache = cfg.cache_path
    work = Path(cfg.work_dir) / "artifacts" / key

    def on_term(signum: int, _frame: Any) -> None:
        log("worker.sigterm", key=key)
        state.stopping.set()
        kill()

    if install_signals:
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
    if on_started:
        on_started(state)
    beat = Heartbeat(key, cfg.pod_name, store, state, cfg.heartbeat_s, kill)
    beat.start()
    started = time.time()
    status, error = "failed", None
    try:
        # A fresh output directory per attempt: legacy zips every file in output_dir (captions.py:299-303).
        shutil.rmtree(work, ignore_errors=True)
        work.parent.mkdir(parents=True, exist_ok=True)
        if task == "audio":
            result = runner("audio_levels", {"path": params["path"]}, state.set_progress, timeout=AUDIO_TIMEOUT_S)
        else:
            spec = job_spec(task, key)        # cycle 24: leases on the indexes/signatures the job reads
            result = runner(task, {**params, "output_dir": str(work), **({"cache_job": spec} if spec else {})},
                            state.set_progress, timeout=MEDIA_TIMEOUT_S, isolate=True)
        if state.stopping.is_set() or state.cancelled:
            raise InterruptedError("stopped")
        if task == "audio":
            _atomic_write(cache / "audio" / f"{key}.json", json.dumps(result))
        else:
            publish_artifacts(work, cache, key, result)
            _atomic_write(cache / "media-jobs" / f"{key}.json", json.dumps(result))
        status = "complete"
    except Exception as exc:
        if not (state.stopping.is_set() or state.cancelled):
            error = str(exc)
        elif not isinstance(exc, InterruptedError):
            log("job.interrupted", key=key, error=str(exc)[:200])
    finally:
        beat.halt.set()
        beat.join(timeout=5)
        shutil.rmtree(work, ignore_errors=True)
    if state.stopping.is_set():
        # SIGTERM / drain: give the job back (not an attempt); a re-run overwrites any published files.
        if _retry(lambda: store.release(key, cfg.pod_name), "release"):
            log("job.released", key=key)
    elif state.cancelled:
        log("job.abandoned", key=key, msg="row was taken over by the reaper")
    elif status == "complete":
        stored = _retry(lambda: store.complete(key, cfg.pod_name), "complete")
        log("job.saved", key=key, status="complete", stored=stored)
    else:
        stored = _retry(lambda: store.fail(key, cfg.pod_name, error or "media job failed"), "fail")
        log("job.saved", key=key, status="failed", stored=stored, error=error)
    log("job.finished", key=key, task=task, status=status, seconds=round(time.time() - started, 1))
    return 0
