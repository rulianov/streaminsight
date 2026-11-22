"""Thin adapters that let the UNMODIFIED streamscope inspector code run on a shared cache volume and PostgreSQL.

Reused as-is (called unbound, never copied): MonitorManager.resolve_media, ProxyManager.status / path_for / _build (in
worker.py), media.probe / frame_index / extract_frame / compare_metrics (through ApiHandler._frame and friends). They
only touch plain attributes (`media_roots`, `cache_dir`, `settings`, `dir`, `jobs`), which Files and Proxies supply.

Copied because the original starts an in-process thread (4 lines):
  proxy_key()  <- ProxyManager.request, validation + key ("proxy-v5"; cycle 21: the index part uses KEY_INDEX_VERSION)
tests/test_identity.py pins the copy to the original (behaviour and source digests).
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterator

from streamscope import media
from streamscope.monitor import MonitorManager

PROXY_WIDTH_ERROR = "Playback width must be 960, 1280 or 0 (original)"


def proxy_key(path: Path, stream: int, deint: Any, parity: Any, width: int) -> tuple[str, str, str]:
    """VERBATIM copy of the validation and key derivation in ProxyManager.request. Returns (key, deint, parity)."""
    if width not in (0, 960, 1280):
        raise ValueError(PROXY_WIDTH_ERROR)
    deint, parity = media.deint_settings(deint, parity)
    key = media._file_key(path, stream, deint, parity, width, media._index_key(path, stream, media.KEY_INDEX_VERSION),
                          "proxy-v5")
    return key, deint, parity


class Files:
    """Duck-typed MonitorManager: what ApiHandler._media/_index/_frame/_metrics/log_message touch."""
    resolve_media = MonitorManager.resolve_media

    def __init__(self, roots: list[str] | tuple[str, ...], cache_dir: str | Path, pq_dir: str | Path | None = None) -> None:
        self.media_roots = [Path(r).resolve() for r in roots]
        self.cache_dir = Path(cache_dir)
        # cycle 21: resolve_media reads settings["pq_dir"] for paths outside media_roots (PQ references/outputs, video
        # extensions only, never the cache). Without one, a non-existent folder keeps the old "outside" answer.
        self.settings: dict[str, Any] = {"access_log": False,
                                         "pq_dir": str(pq_dir) if pq_dir else str(Path(cache_dir) / ".no-pq-dir")}


class PqMoved:
    """Stands in for the monolith's InboxWatcher on `ApiHandler.inbox`: `_media` asks `moved_path` when a path no longer
    resolves (a page or link still holding a PQ inbox path of a file that was picked up since; cycle 21 inbox fix).
    In the cluster the old -> new map lives in pq-service (`GET /v1/moved?path=`, filled by media-ingest's moves)."""

    def __init__(self, url: str, timeout_s: float = 2.0) -> None:
        self.url, self.timeout_s = url.rstrip("/"), timeout_s

    def moved_path(self, value: Any) -> Path | None:
        if not self.url or not isinstance(value, str) or not value or "\0" in value:
            return None
        import urllib.parse
        import urllib.request
        try:
            with urllib.request.urlopen(f"{self.url}/v1/moved?" + urllib.parse.urlencode({"path": value}),
                                        timeout=self.timeout_s) as response:
                moved = json.loads(response.read()).get("path")
        except Exception:                     # noqa: BLE001  (pq-service down: the original "outside" error stands)
            return None
        return Path(moved) if isinstance(moved, str) and moved else None


class DbProxyJobs(Mapping):
    """Stands in for ProxyManager.jobs (key -> job dict): the doc of a queued, running or failed row. A complete
    row is absent: ProxyManager.status looks at the MP4 first, and a complete row whose file is gone is `missing`."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def __getitem__(self, key: str) -> dict[str, Any]:
        doc = self.store.get_doc(key)
        if doc is None:
            raise KeyError(key)
        return dict(doc)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


class Proxies:
    """Duck-typed ProxyManager for the unbound status(), path_for() and (cycle 24) open(), with jobs backed by the
    database. open() takes the playback lease in the shared catalog and opens the MP4 once (no 404 mid-playback)."""
    status = media.ProxyManager.status
    path_for = media.ProxyManager.path_for
    open = getattr(media.ProxyManager, "open", None)

    def __init__(self, cache_dir: str | Path, store: Any) -> None:
        self.dir = Path(cache_dir) / "proxy"
        self.jobs = DbProxyJobs(store)


class ProxyService:
    """POST /api/media/proxy: ProxyManager.request with the in-process thread replaced by a queued row."""

    def __init__(self, proxies: Proxies, store: Any) -> None:
        self.proxies, self.store = proxies, store

    def request(self, path: Path, stream: int, deint: Any, parity: Any, width: int) -> dict[str, Any]:
        key, deint, parity = proxy_key(path, stream, deint, parity, width)
        with self.store.locked("media-inspector:proxy:" + key) as tx:
            current = self.proxies.status(key)
            if current["status"] in ("complete", "running"):
                return current
            no_space = getattr(media, "NoSpace", None)
            if no_space is not None:   # cycle 24: the emergency floor of the cache volume refuses new proxies
                from streamscope import cachectl
                ok, why = cachectl.writes_allowed(self.proxies.dir.parent, "proxy", path.stat().st_size)
                if not ok:
                    raise no_space(why.replace("mp4 playback proxies cache", "playback proxy"))
            tx.upsert(key, {"path": str(path), "stream": stream, "deint": deint, "parity": parity, "width": width},
                      {"key": key, "status": "running", "progress": 0.0})
        return {"key": key, "status": "running", "progress": 0.0}


def decoder_revision() -> dict[str, Any]:
    """The tuple that is part of every index/frame/proxy key, as JSON, plus a digest the tester compares across pods."""
    import hashlib
    rev = media._decoder_revision()
    text = json.dumps(rev, default=str)
    return {"decode_threads": rev[0], "tools": [list(t) for t in rev[1]], "index_version": media.INDEX_VERSION,
            "digest": hashlib.sha256(text.encode()).hexdigest()[:16]}
