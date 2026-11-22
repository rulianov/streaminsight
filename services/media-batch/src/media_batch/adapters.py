"""Thin adapters that let the UNMODIFIED streamscope media code run on PostgreSQL + a shared cache volume.

Reused as-is (called unbound, never copied): MediaJobs.status, MediaJobs.artifact, MonitorManager.resolve_media,
worker.run_job (in worker.py), the analysers behind it. They only touch plain attributes (`root`, `jobs`,
`media_roots`), which Jobs, DbJobs and Files supply.

Copied verbatim because the originals start an in-process thread (about 30 lines in total):
  media_key()  <- MediaJobs.request lines 26-38 (identity "version" is 2 here, legacy 1)
  audio_key()  <- MonitorManager.audio_levels (sha1 of path|size|mtime_ns|audio-v1, unchanged)
tests/test_identity.py pins both copies to the originals (behaviour and source digests).
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterator

from streamscope import media
from streamscope.media_jobs import MediaJobs
from streamscope.monitor import MonitorManager

from .config import DEFAULT_PQ_DIR

KEY_VERSION = 2                      # legacy MediaJobs.request uses 1; the bump keeps a later shared cache unmixed
QUEUE_FULL = "Media analysis queue is full; wait for an existing job"


# ---------------------------------------------------------------------------------------------------- identity
def media_key(task: str, params: dict[str, Any]) -> str:
    """VERBATIM copy of MediaJobs.request (key derivation), with KEY_VERSION instead of the literal 1."""
    if task not in {"align", "captions"}:
        raise ValueError("unsupported media task")
    identity = {**params, "task": task, "version": KEY_VERSION}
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
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def audio_key(file_path: Path) -> str:
    """VERBATIM copy of the key derivation in MonitorManager.audio_levels."""
    stat = file_path.stat()
    return hashlib.sha1(
        f"{file_path}|{stat.st_size}|{stat.st_mtime_ns}|audio-v1".encode()
    ).hexdigest()


# ---------------------------------------------------------------------------------------------------- duck types
class Files:
    """Duck-typed MonitorManager for resolve_media. It reads `media_roots`, and since cycle 21 `settings["pq_dir"]` and
    `cache_dir` too (PQ references/outputs with a video extension are readable media, the cache never is)."""
    resolve_media = MonitorManager.resolve_media

    def __init__(self, roots: list[str] | tuple[str, ...], pq_dir: str | Path = DEFAULT_PQ_DIR,
                 cache_dir: str | Path | None = None) -> None:
        self.media_roots = [Path(r).resolve() for r in roots]
        self.settings = {"pq_dir": str(pq_dir or DEFAULT_PQ_DIR)}
        self.cache_dir = Path(cache_dir) if cache_dir else Path(pq_dir or DEFAULT_PQ_DIR) / ".no-cache"


class DbJobs(Mapping):
    """Stands in for MediaJobs.jobs (key -> job dict). A complete row gets `result` from <key>.json, like the
    in-memory legacy job; a complete row whose file is gone does not exist (status then says "not found")."""

    def __init__(self, store: Any, root: Path) -> None:
        self.store, self.root = store, root

    def __getitem__(self, key: str) -> dict[str, Any]:
        doc = self.store.get_doc(key)
        if doc is None:
            raise KeyError(key)
        doc = dict(doc)
        if doc.get("status") == "complete":
            try:
                doc["result"] = json.loads((self.root / (key + ".json")).read_text())
            except FileNotFoundError:
                raise KeyError(key) from None
        return doc

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


class Jobs:
    """Duck-typed MediaJobs for the unbound status() and artifact()."""
    status = MediaJobs.status
    artifact = MediaJobs.artifact

    def __init__(self, cache_dir: Path, store: Any) -> None:
        self.root = Path(cache_dir) / "media-jobs"
        self.jobs = DbJobs(store, self.root)


# ---------------------------------------------------------------------------------------------------- service
class Service:
    """API side: validation (as app.py), job keys, enqueue. Workers run the jobs."""

    def __init__(self, media_roots: list[str] | tuple[str, ...], cache_dir: str | Path, store: Any,
                 queue_limit: int = 4, pq_dir: str | Path = DEFAULT_PQ_DIR) -> None:
        self.cache_dir = Path(cache_dir)
        self.files = Files(media_roots, pq_dir, self.cache_dir)
        self.store = store
        self.jobs = Jobs(self.cache_dir, store)
        self.queue_limit = queue_limit

    def media(self, value: str | None) -> Path:
        # ApiHandler._media
        if not value:
            raise ValueError("path is required")
        return self.files.resolve_media(value)

    # ---- POST /api/media/align, /api/media/captions (app.py do_POST, the "/api/media/align" branch; cycle 21 W1 fields)
    def align(self, data: dict[str, Any]) -> dict[str, Any]:
        search = float(data.get("search_s", 60))
        if not math.isfinite(search) or not 1 <= search <= 120:
            raise ValueError("Alignment search must be between 1 and 120 seconds")
        convert = data.get("allow_rate_conversion", False)
        if type(convert) is not bool:
            raise ValueError("allow_rate_conversion must be true or false")
        anchors = data.get("anchors") or []
        if not isinstance(anchors, list) or len(anchors) > 50 or not all(
                isinstance(item, dict) and all(type(item.get(key)) is int and item[key] >= 0
                                               for key in ("a_frame", "b_frame")) for item in anchors):
            raise ValueError("anchors must be a list of up to 50 {a_frame, b_frame} picture numbers")
        # "method" keys the job cache, so results of the old constant-offset matcher are not reused (as the monolith).
        return self.request_media("align", {"a": str(self.media(data.get("a"))), "b": str(self.media(data.get("b"))),
                                            "as": int(data.get("as", 0)), "bs": int(data.get("bs", 0)),
                                            "search_s": search, "allow_rate_conversion": convert,
                                            "anchors": [{"a_frame": a["a_frame"], "b_frame": a["b_frame"]} for a in anchors],
                                            "method": "framealign-v2", "cache_dir": str(self.cache_dir)})

    def captions(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.request_media("captions", {"path": str(self.media(data.get("path"))),
                                               "cache_dir": str(self.cache_dir)})

    def request_media(self, task: str, params: dict[str, Any]) -> dict[str, Any]:
        """MediaJobs.request, with the in-process thread replaced by a queued row (steps 2-7 of the design)."""
        key = media_key(task, params)
        cached = self.jobs.root / (key + ".json")
        if cached.is_file():
            return {"key": key, "status": "complete", "progress": 1, "result": json.loads(cached.read_text())}
        with self.store.locked("media-batch:media") as tx:
            row = tx.row(key)
            if row and row["status"] in ("queued", "running"):
                return dict(row["doc"])
            if tx.active_media() >= self.queue_limit:
                raise ValueError(QUEUE_FULL)
            tx.upsert(key, task, params, {"key": key, "task": task, "status": "queued", "progress": 0})
        return self.jobs.status(key)

    # ---- GET/POST /api/audio (MonitorManager.audio_levels)
    def audio_levels(self, path: str, start: bool = False, force: bool = False) -> dict[str, Any]:
        file_path = self.files.resolve_media(path)
        key = audio_key(file_path)
        cache = self.cache_dir / "audio" / f"{key}.json"
        with self.store.locked(f"media-batch:audio:{key}") as tx:
            row = tx.row(key)
            job = row["doc"] if row else None
            if row and row["status"] in ("queued", "running"):
                return dict(job)
            if force:
                cache.unlink(missing_ok=True)
            if cache.is_file():
                return {"status": "complete", "key": key, "result": json.loads(cache.read_text())}
            if not start:
                return dict(job) if job else {"status": "missing", "key": key}
            job = {"status": "running", "progress": 0.0, "key": key}
            tx.upsert(key, "audio", {"path": str(file_path)}, job)
            return dict(job)
