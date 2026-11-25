"""Thin adapters that let the UNMODIFIED streamscope code (ApiHandler._psi_export, MonitorManager.resolve_media) run on
PostgreSQL rows. Nothing is copied here except the legacy row shapes (documented in tests/test_handlers_match_legacy.py)."""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from streamscope.monitor import MonitorManager

from .config import DEFAULT_CACHE_DIR, DEFAULT_PQ_DIR

META_TTL_S = 10.0


class MetaCache:
    """`capture` of an analysis = capture_meta().get(path) in legacy. Here: the `meta` of /api/files (owner-agnostic through
    the gateway), keyed by path and cached per replica. Any error gives {} (capture null)."""

    def __init__(self, files_url: str, ttl: float = META_TTL_S, timeout: float = 2.0,
                 fetch: Callable[[], dict[str, Any]] | None = None) -> None:
        self.files_url, self.ttl, self.timeout = files_url, ttl, timeout
        self.fetch = fetch
        self.lock = threading.Lock()
        self.expires, self.meta = 0.0, {}

    def _load(self) -> dict[str, Any]:
        if self.fetch:
            return self.fetch()
        with urllib.request.urlopen(self.files_url, timeout=self.timeout) as resp:
            data = json.loads(resp.read())
        found = {item["path"]: item.get("meta") for item in data.get("files", []) if item.get("meta")}
        # Cycle 29: the monolith keeps the details of PQ files in the same table as capture details, so an analysis of a PQ reference or
        # output carries its title and description. /api/files does not list the pq/ roots; the library does (any error: as before).
        library = self.library_url()
        if library:
            try:
                with urllib.request.urlopen(library, timeout=self.timeout) as resp:
                    for item in json.loads(resp.read()).get("files", []):
                        if item.get("meta") and item.get("path") not in found:
                            found[item["path"]] = item["meta"]
            except Exception:  # noqa: BLE001  old catalog without /api/library, outage: the capture stays null as before
                pass
        return found

    def library_url(self) -> str:
        suffix = "/api/files"
        return self.files_url[: -len(suffix)] + "/api/library?kind=all" if self.files_url.endswith(suffix) else ""

    def get(self) -> dict[str, Any]:
        with self.lock:
            if time.monotonic() >= self.expires:
                try:
                    self.meta = self._load()
                    self.expires = time.monotonic() + self.ttl
                except Exception:
                    self.meta = {}
                    self.expires = time.monotonic() + 2.0
            return self.meta

    def lookup(self, path: str) -> Any:
        return self.get().get(path) if self.files_url or self.fetch else None


class StoreAdapter:
    """What ApiHandler._psi_export and the detail route touch: analysis(id) -> legacy-shaped dict or None."""

    def __init__(self, store: Any, meta: MetaCache) -> None:
        self.store, self.meta = store, meta

    def analysis(self, analysis_id: int) -> dict[str, Any] | None:
        row = self.store.get(analysis_id)
        if row is None:
            return None
        # Key order of SELECT * in legacy: id, ts, path, status, result, error; then capture.
        return {"id": row["id"], "ts": row["ts"], "path": row["path"], "status": row["status"],
                "result": json.loads(row["result"]) if row["result"] else None, "error": row["error"],
                "capture": self.meta.lookup(row["path"])}


class Files:
    """Duck-typed MonitorManager for ApiHandler: resolve_media, store, settings, cache_dir.

    resolve_media reads `media_roots` and, for a path outside them (monolith 0.16, PQ files), `settings["pq_dir"]` and
    `cache_dir`. Without `pq_dir` it falls back to `settings["database"]`, which a service has not got (1.3.0 answered
    {"error": "'database'"} for every path outside the media roots)."""
    resolve_media = MonitorManager.resolve_media

    def __init__(self, roots: list[str] | tuple[str, ...], store: Any, pq_dir: str | Path = DEFAULT_PQ_DIR,
                 cache_dir: str | Path = DEFAULT_CACHE_DIR) -> None:
        self.media_roots = [Path(r).resolve() for r in roots]
        self.store = store
        self.settings = {"access_log": False, "pq_dir": str(pq_dir or DEFAULT_PQ_DIR)}
        self.cache_dir = Path(cache_dir or DEFAULT_CACHE_DIR)


def list_item(row: dict[str, Any], meta: MetaCache) -> dict[str, Any]:
    """Legacy list row shape: id, ts, path, status, error, capture, then progress only while running."""
    item = {"id": row["id"], "ts": row["ts"], "path": row["path"], "status": row["status"], "error": row["error"],
            "capture": meta.lookup(row["path"])}
    if row["status"] == "running":
        item["progress"] = row["progress"] if row["progress"] is not None else 0.0
    return item


def merge_rows(own: list[dict[str, Any]], legacy: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """ts descending (ties: higher id first), then truncate. Each side already returned its own top N."""
    merged = sorted(own + legacy, key=lambda r: (r["ts"], r["id"]), reverse=True)
    return merged if limit < 0 else merged[:limit]
