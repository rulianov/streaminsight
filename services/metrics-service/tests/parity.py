"""Reference R and subject P over HTTP: R is the baseline ApiHandler + the baseline MonitorManager.bitrate_history/srt_report + Store on SQLite;
P is the metrics-service handler on PostgreSQL. Same canned live workers on both sides. `get(path)` returns (status, content type, body bytes)."""
from __future__ import annotations

import copy
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from streamscope.app import ApiHandler
from streamscope.monitor import MonitorManager
from streamscope.store import Store

from metrics_service.api import make_context, make_handler
from metrics_service.config import Config


class FakeWorker:
    """Canned live answers; every call returns a fresh deep copy because the manager mutates what it receives."""

    def __init__(self, live: dict[str, Any], names: dict[int, str], srt: dict[str, Any] | Exception | None = None) -> None:
        self.live, self.names, self.srt = live, names, srt

    def bitrate_history(self, seconds: int) -> dict[str, Any]:
        return copy.deepcopy(self.live)

    def pid_names(self) -> dict[int, str]:
        return dict(self.names)

    def srt_report(self) -> dict[str, Any]:
        if isinstance(self.srt, Exception):
            raise self.srt
        return copy.deepcopy(self.srt)


class Workers:
    def __init__(self) -> None:
        self.items: dict[str, FakeWorker] = {}

    def get(self, stream_id: str) -> FakeWorker | None:
        return self.items.get(stream_id)


class RefManager:
    """The baseline methods bound to a minimal manager: this IS the legacy code path."""
    bitrate_history = MonitorManager.bitrate_history
    _worker = MonitorManager._worker
    srt_report = MonitorManager.srt_report

    def __init__(self, store: Store, workers: Workers) -> None:
        self.store, self.workers = store, workers
        self.settings = {"access_log": False}


def _serve(handler: type) -> tuple[ThreadingHTTPServer, str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def get(base: str, path: str, method: str = "GET") -> tuple[int, str, bytes]:
    req = urllib.request.Request(base + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get("Content-Type", ""), err.read()


class Pair:
    def __init__(self, sqlite_path: Path, pg_store: Any, workers: Workers | None = None, cfg: Config | None = None) -> None:
        self.workers = workers or Workers()
        self.ref_store = Store(sqlite_path)
        ref_handler = type("RefHandler", (ApiHandler,), {"manager": RefManager(self.ref_store, self.workers),
                                                         "static_root": Path("/nonexistent-static-root"),
                                                         "log_message": lambda self, fmt, *a: None})
        self.ref_httpd, self.ref = _serve(ref_handler)
        self.cfg = cfg or Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": ""})
        self.ctx = make_context(self.cfg, pg_store, live=self.workers)
        self.p_httpd, self.p = _serve(make_handler(self.ctx))

    def compare(self, path: str, method: str = "GET") -> tuple[tuple[int, str, bytes], tuple[int, str, bytes]]:
        return get(self.ref, path, method), get(self.p, path, method)

    def close(self) -> None:
        for h in (self.ref_httpd, self.p_httpd):
            h.shutdown()
            h.server_close()
        self.ref_store.db.close()
