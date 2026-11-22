from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
from pathlib import Path
from typing import Any

from .worker import run_job
from . import media


class MediaJobs:
    def __init__(self, cache_dir: Path):
        self.root = cache_dir / "media-jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.slot = threading.Semaphore(1)

    def request(self, task: str, params: dict[str, Any]) -> dict[str, Any]:
        if task not in {"align", "captions"}:
            raise ValueError("unsupported media task")
        identity = {**params, "task": task, "version": 1}
        if task == "align":
            identity.update(index_version=media.INDEX_VERSION, decoder_revision=media._decoder_revision())
        if task == "captions":
            for name in ("ffmpeg", "ccextractor", "tesseract"):
                tool = shutil.which(name)
                stat = Path(tool).stat() if tool else None
                identity[name] = [tool, stat.st_mtime_ns, stat.st_size] if stat else None
        for field in ("path", "a", "b"):
            if field in params:
                stat = Path(params[field]).stat()
                identity[field + "_revision"] = [stat.st_size, stat.st_mtime_ns]
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        with self.lock:
            cached = self.root / (key + ".json")
            try:
                return {"key": key, "status": "complete", "progress": 1, "result": json.loads(cached.read_text())}
            except (OSError, ValueError):
                pass
            if key in self.jobs and self.jobs[key]["status"] != "failed":
                return dict(self.jobs[key])
            if sum(job["status"] in {"queued", "running"} for job in self.jobs.values()) >= 4:
                raise ValueError("Media analysis queue is full; wait for an existing job")
            self.jobs[key] = {"key": key, "task": task, "status": "queued", "progress": 0}

        def execute():
            with self.slot:
                job = self.jobs[key]
                job["status"] = "running"
                try:
                    result = run_job(task, {**params, "output_dir": str(self.root / "artifacts" / key),
                                            "cache_job": {"holder": f"{task}:{key[:8]}", "pin_days": 0}},
                                     lambda value: job.update(progress=value), timeout=1800, isolate=True)
                    temporary = self.root / (key + ".tmp")
                    temporary.write_text(json.dumps(result))
                    temporary.replace(cached)
                    job.update(status="complete", progress=1, result=result)
                except Exception as exc:
                    job.update(status="failed", error=str(exc))
        threading.Thread(target=execute, daemon=True, name=f"media-{task}-{key[:8]}").start()
        return self.status(key)

    def status(self, key: str) -> dict[str, Any]:
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise ValueError("invalid media job")
        if key in self.jobs:
            return dict(self.jobs[key])
        try:  # read, not check-then-read (a manual results clean may remove it meanwhile, cycle 24)
            return {"key": key, "status": "complete", "progress": 1,
                    "result": json.loads((self.root / (key + ".json")).read_text())}
        except (OSError, ValueError):
            raise ValueError("media job not found") from None

    def forget(self, key: str) -> bool:
        """Remove a finished job's result and exports (cycle 24 manual results cleaning); False while it runs."""
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise ValueError("invalid media job")
        with self.lock:
            job = self.jobs.get(key)
            if job and job["status"] in ("queued", "running"):
                return False
            self.jobs.pop(key, None)
            (self.root / (key + ".json")).unlink(missing_ok=True)
            shutil.rmtree(self.root / "artifacts" / key, ignore_errors=True)
        return True

    def artifact(self, key: str, name: str) -> Path:
        report = self.status(key).get("result") or {}
        if name != Path(name).name or not any(item["file"] == name for item in report.get("artifacts", [])):
            raise ValueError("caption export not found")
        return self.root / "artifacts" / key / name