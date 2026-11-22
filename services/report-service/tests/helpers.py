"""Shared helpers: a scratch PostgreSQL schema (RP_TEST_DB_URL), small JSON stub servers for upstreams, a test Config."""
from __future__ import annotations

import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from report_service import log as rplog
from report_service.config import Config
from report_service.store import PgReportStore

rplog.QUIET = True
PG_URL = os.environ.get("RP_TEST_DB_URL")
ROOT = Path(__file__).resolve().parents[3]


def scratch_store(clock: Any = None, owner: str = "pod-a", schema: str | None = None) -> PgReportStore:
    kw = {"clock": clock} if clock else {}
    store = PgReportStore(PG_URL or "", schema or "rp_test_" + uuid.uuid4().hex[:10], pool_max=4, owner=owner, **kw)
    store.migrate()
    return store


def config(files_dir: str, **urls: str) -> Config:
    env = {"RP_DB_URL": "x", "RP_FILES_DIR": files_dir, "POD_NAME": urls.pop("pod", "pod-a"), "RP_VERSION": "1.0.0-test",
           "RP_SCHEDULER_INTERVAL_S": "0", "RP_SOURCES_INTERVAL_S": "0", "RP_LEADER_RENEW_S": "0", "RP_HOUSEKEEPING_INTERVAL_S": "3600"}
    for key in ("metrics", "alarms", "scte35", "health", "notify", "sources"):
        env[f"RP_{key.upper()}_URL"] = urls.get(key, "")
    return Config.from_env(env)


class Stub:
    """A JSON server: `routes[(method, path)] = fn(query, body) -> (status, doc)`; every request is recorded in `calls`."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Callable[[dict[str, str], Any], tuple[int, Any]]] = {}
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _do(self, method: str) -> None:
                from urllib.parse import parse_qs, urlparse
                u = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(u.query).items()}
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                outer.calls.append((method, u.path, query, body))
                fn = outer.routes.get((method, u.path))
                status, doc = fn(query, body) if fn else (404, {"error": "not found"})
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._do("GET")

            def do_POST(self) -> None:
                self._do("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def serve(handler: type) -> tuple[ThreadingHTTPServer, str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"
