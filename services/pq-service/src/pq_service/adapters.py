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

from streamscope.pq_jobs import IN_USE_REASON, JOB_ID_RE, JOB_TIMEOUT_S, PqJobs, clean_batch_name  # noqa: F401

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
        self.moved = catalog.moved_path          # PqJobs.resolve: a stale inbox selection resolves to the moved file
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.jobs = active            # {id: {"status": ...}} of queued + running jobs (queue cap check)
        self.created: list[dict[str, Any]] = []

        self.store = catalog.store

    def _save(self, job: dict[str, Any]) -> None:
        self.created.append(dict(job))

    def _batch_name(self, batch: str) -> str | None:
        """PqJobs.submit asks this for `batch` (append to a set): the set lives in the jobs table."""
        return self.store.batch_name(batch)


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
        self.moved = self.moved_path             # PqJobs.resolve / probe on this object use it too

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

    # Comparison sets (cycle 20 W4): same shapes and error texts as PqJobs.rename_batch / delete_batch / in_use.
    @staticmethod
    def _check_batch(batch: Any) -> str:
        if not isinstance(batch, str) or not JOB_ID_RE.fullmatch(batch):
            raise ValueError("comparison set not found")
        return batch

    def rename_batch(self, batch: Any, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict) or "name" not in data:
            raise ValueError("name is required")
        name = clean_batch_name(data["name"])
        ids = self.store.rename_batch(self._check_batch(batch), name)
        if not ids:
            raise ValueError("comparison set not found")
        log("batch.renamed", batch=batch, jobs=len(ids))
        return {"batch": batch, "batch_name": name, "jobs": ids}

    def delete_batch(self, batch: Any) -> dict[str, Any]:
        ids = self.store.batch_ids(self._check_batch(batch))
        if not ids:
            raise ValueError("comparison set not found")
        deleted = []
        for job_id in ids:
            try:
                deleted.append(self.delete(job_id)["deleted"])
            except ValueError:     # deleted meanwhile
                pass
        return {"batch": batch, "deleted": deleted}

    def in_use(self, value: Any) -> dict[str, Any]:
        """`GET /v1/in-use?path=` for media-catalog's delete (InUseChecker contract)."""
        if not isinstance(value, str) or not value:
            raise ValueError("path is required")
        ids = self.store.active_using(sorted({value, str(Path(value).expanduser().resolve())}))
        return {"in_use": bool(ids), "reason": IN_USE_REASON if ids else "", "jobs": ids}


    # ---- inbox relocation (cycle 21 fix): media-ingest moves files out of the PQ inbox; the jobs live here.
    # The monolith does both in PqJobs.relocate under its queue lock; here it is check -> move (media-ingest) -> rewrite.
    @staticmethod
    def _path(value: Any, name: str = "path") -> str:
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValueError(f"{name} is required")
        return str(Path(value).expanduser().resolve())

    def relocate_check(self, data: Any) -> dict[str, Any]:
        """`POST /v1/relocate/check {path}` -> {"running": [ids], "reason"}: a running comparison decodes the file."""
        path = self._path((data or {}).get("path") if isinstance(data, dict) else None)
        running = self.store.running_using([path])
        return {"running": running,
                "reason": f"used by the running picture-quality comparison {', '.join(running)}" if running else ""}

    def relocate(self, data: Any) -> dict[str, Any]:
        """`POST /v1/relocate {old, new}` after the move: every job using `old` (docs and result files) gets `new`;
        the old -> new map is recorded. Idempotent (a retry finds nothing left to change)."""
        if not isinstance(data, dict):
            raise ValueError("send a JSON object")
        old, new = self._path(data.get("old"), "old"), self._path(data.get("new"), "new")
        if old == new:
            raise ValueError("old and new are the same path")
        name = Path(new).name
        changed = self.store.relocate_jobs(old, new, name, time.time())
        for job_id, sides in changed.items():
            result_path = self.results / f"{job_id}.result.json"
            try:
                result = json.loads(result_path.read_text())
            except (OSError, ValueError):
                continue
            for side in sides:
                if isinstance(result.get(side), dict) and result[side].get("path") == old:
                    result[side] = {**result[side], "path": new, "name": name}
            temporary = result_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(result))
            temporary.replace(result_path)
        log("inbox.relocated", old=old, new=new, jobs=len(changed))
        return {"old": old, "new": new, "jobs": sorted(changed)}

    def moved_path(self, value: Any) -> Path | None:
        """Current path of a file moved out of the inbox (streamscope.inbox.InboxWatcher.moved_path semantics)."""
        try:
            key = self._path(value)
        except (ValueError, OSError, RuntimeError):
            return None
        new = self.store.moved_to(key)
        return Path(new) if new and Path(new).is_file() else None


class RunAdapter:
    """Worker side: the object PqJobs._run / _kill operate on. One per pod, one job."""
    _run = PqJobs._run
    _kill = PqJobs._kill

    def __init__(self, job: dict[str, Any], work_root: str | Path, threads: int | None, store: Any,
                 results_dir: str | Path, worker_id: str, cache_dir: str | Path | None = None) -> None:
        self.root = Path(work_root)                 # _run writes root/<id>.result.json and root/work/ (FIFOs, logs)
        # _run passes cache_dir to pq.run for the alignment signature cache (cycle 21). A read-only cache only
        # loses the write (framealign ignores OSError); without one, signatures are cached in the pod's work dir.
        self.cache_dir = Path(cache_dir) if cache_dir else self.root / "sig-cache"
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
