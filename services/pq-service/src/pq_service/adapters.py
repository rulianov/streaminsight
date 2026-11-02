"""Thin duck-typed adapters that let the UNMODIFIED streamscope.pq_jobs.PqJobs methods run on PostgreSQL.

PqJobs methods only touch plain attributes (roots, cache_dir, probes, jobs, lock, wake, root, process,
stopping, threads, _save, _side, resolve, probe, get ...). The adapters supply those attributes and call the
original functions unbound, so validation, error texts, ffprobe handling, the run loop (progress parsing,
process group, 12 h timeout, error mapping) and the CSV format stay byte-identical to the monolith.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from streamscope.pq_jobs import JOB_TIMEOUT_S, PqJobs  # noqa: F401  (JOB_TIMEOUT_S re-exported for tests)

from .log import log
from .store import ID_RE, QueueFull  # noqa: F401


def _check_id(job_id: str) -> None:
    # Same test as PqJobs._job
    if not ID_RE.fullmatch(job_id):
        raise ValueError("comparison not found")


class _Submission:
    """Per-request stand-in for `self` in PqJobs.submit (the Catalog itself is shared by all request threads)."""
    resolve = PqJobs.resolve
    probe = PqJobs.probe
    _side = PqJobs._side
    submit = PqJobs.submit

    def __init__(self, catalog: "Catalog", active: dict[str, dict[str, str]]) -> None:
        self.roots, self.cache_dir, self.probes = catalog.roots, catalog.cache_dir, catalog.probes
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.jobs = active            # {id: {"status": ...}} of queued + running jobs (queue cap check)
        self.created: list[dict[str, Any]] = []

    def _save(self, job: dict[str, Any]) -> None:
        self.created.append(dict(job))


class Catalog:
    """API side: file listing, probing, validation, job documents. State is in PostgreSQL."""
    resolve = PqJobs.resolve
    files = PqJobs.files
    probe = PqJobs.probe
    csv = PqJobs.csv

    def __init__(self, roots: list[tuple[str, Path]], cache_exclude: str | Path, store: Any,
                 results_dir: str | Path) -> None:
        self.roots = {label: Path(path).resolve() for label, path in roots}
        self.cache_dir = Path(cache_exclude).resolve()
        self.probes: dict[Any, Any] = {}
        self.store = store
        self.results = Path(results_dir)

    # PqJobs.submit: validates (ffprobe, models, limits) and builds the job docs, then we persist them atomically.
    def submit(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        sub = _Submission(self, self.store.active_statuses())
        PqJobs.submit(sub, data)
        if sub.created:
            self.store.insert_jobs(sub.created)       # re-checks the cap under a table lock
        return sub.created

    def list(self) -> list[dict[str, Any]]:
        return self.store.list_docs()

    def get(self, job_id: str) -> dict[str, Any]:
        _check_id(job_id)
        doc = self.store.get_doc(job_id)
        if doc is None:
            raise ValueError("comparison not found")
        doc = dict(doc)
        path = self.results / f"{job_id}.result.json"
        if doc["status"] == "complete" and path.is_file():
            doc["result"] = json.loads(path.read_text())
        return doc

    def delete(self, job_id: str) -> dict[str, Any]:
        """Remove the row. A running worker notices at its next heartbeat and kills its process group."""
        _check_id(job_id)
        if self.store.delete(job_id) is None:
            raise ValueError("comparison not found")
        (self.results / f"{job_id}.result.json").unlink(missing_ok=True)
        log("job.deleted", id=job_id)
        return {"deleted": job_id}


class RunAdapter:
    """Worker side: the object PqJobs._run / _kill operate on. One per pod, one job."""
    _run = PqJobs._run
    _kill = PqJobs._kill

    def __init__(self, job: dict[str, Any], work_root: str | Path, threads: int | None, store: Any,
                 results_dir: str | Path, worker_id: str) -> None:
        self.root = Path(work_root)                 # _run writes root/<id>.result.json and root/work/ (FIFOs, logs)
        self.threads = threads
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.process = None
        self.jobs = {job["id"]: job}                # _run saves only while its id is still here (cancel pops it)
        self.store, self.results, self.worker_id = store, Path(results_dir), worker_id
        self.saved = False
        self.root.mkdir(parents=True, exist_ok=True)

    def _save(self, job: dict[str, Any]) -> None:
        if job["status"] == "complete":             # publish the file BEFORE the DB says complete
            src = self.root / f"{job['id']}.result.json"
            self.results.mkdir(parents=True, exist_ok=True)
            tmp = self.results / f".{job['id']}.tmp"
            shutil.copyfile(src, tmp)
            os.replace(tmp, self.results / src.name)
        stored = self._store_with_retry(job)
        self.saved = stored
        if not stored and job["status"] == "complete":   # deleted/reaped meanwhile: do not leave an orphan file
            (self.results / f"{job['id']}.result.json").unlink(missing_ok=True)
        log("job.saved", id=job["id"], status=job["status"], stored=stored, error=job.get("error"))

    def _store_with_retry(self, job: dict[str, Any], tries: int = 5, pause: float = 2.0) -> bool:
        for attempt in range(1, tries + 1):
            try:
                return self.store.save_from_worker(job, self.worker_id)
            except Exception as exc:     # DB unreachable: retry, then crash (the reaper re-queues the job)
                log("save.error", level="error", id=job["id"], attempt=attempt, error=str(exc))
                if attempt == tries:
                    raise
                time.sleep(pause)
        return False

    def cancel(self) -> None:
        """Row deleted (or taken over by the reaper): stop the comparison, drop the final save."""
        for job in list(self.jobs.values()):
            job["cancel"] = True
        self.jobs.clear()
        self._kill()
