"""Shared test helpers: PostgreSQL (pgserver or CAT_TEST_DB_URL), fake neighbours (legacy-core, gateway analyze, in-use checker),
and a Service that runs the real Handler on an ephemeral port over temporary media directories."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

_PG: dict[str, Any] = {}


def pg_url() -> str | None:
    """URL of a PostgreSQL for tests: CAT_TEST_DB_URL, else a throwaway server from the optional `pgserver` package."""
    if "url" in _PG:
        return _PG["url"]
    url = os.environ.get("CAT_TEST_DB_URL")
    if not url:
        try:
            import pgserver
            _PG["server"] = pgserver.get_server(tempfile.mkdtemp(prefix="cat-test-pg-"))
            url = _PG["server"].get_uri()
        except Exception:
            url = None
    _PG["url"] = url
    return url


def new_store():
    """PgStore on a throwaway schema; `.drop()` removes it."""
    from media_catalog.store import PgStore
    schema = "test_" + uuid.uuid4().hex[:10]
    store = PgStore(pg_url(), schema)
    store.migrate()

    def drop() -> None:
        store.close()
        conn = store._connect()
        try:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            conn.close()

    def sql(statement: str, params: tuple = ()) -> Any:
        with store._conn() as conn:
            cur = conn.execute(statement, params)
            return cur.fetchall() if cur.description else None

    store.drop, store.sql = drop, sql
    return store


@unittest.skipUnless(pg_url(), "no PostgreSQL (install pgserver or set CAT_TEST_DB_URL)")
class PgCase(unittest.TestCase):
    pass


# ---------------------------------------------------------------------------------------------------- fake neighbours
class FakeHttp:
    """A scripted HTTP server: `handler(method, path, body_bytes) -> (status, body bytes|dict, headers)`; records requests."""

    def __init__(self, handler: Callable[[str, str, bytes], tuple]) -> None:
        self.handler, self.requests = handler, []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: object) -> None:
                pass

            def _do(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                outer.requests.append((self.command, self.path, body))
                status, payload, *rest = outer.handler(self.command, self.path, body)
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (rest[0] if rest else {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_DELETE = do_PUT = _do

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def dead_url() -> str:
    """A URL nobody listens on."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------------------------------- the service
class Service:
    """The real Handler on an ephemeral port; media under `tmp/media/{captures,uploads}`, staging `tmp/media/.staging`."""

    def __init__(self, tmp: Path, store: Any, env: dict[str, str] | None = None, start_threads: bool = False) -> None:
        from http.server import ThreadingHTTPServer as Server
        from media_catalog.api import build, make_handler
        from media_catalog.config import Config
        self.tmp = tmp
        self.mount = tmp / "media"
        for sub in ("captures", "uploads", ".staging"):
            (self.mount / sub).mkdir(parents=True, exist_ok=True)
        base = {"CAT_DB_URL": "x", "CAT_MEDIA_MOUNT": str(self.mount), "CAT_LEGACY_URL": "", "CAT_ANALYZE_URL": "",
                "CAT_IMPORT_INTERVAL_S": "0", "POD_NAME": "pod-a"}
        base.update(env or {})
        self.cfg = Config.from_env(base)
        self.app = build(self.cfg, store)
        self.store = store
        self.httpd = Server(("127.0.0.1", 0), make_handler(self.app))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        if start_threads:
            self.app.writethrough.start()

    @property
    def captures(self) -> Path:
        return self.mount / "captures"

    @property
    def uploads(self) -> Path:
        return self.mount / "uploads"

    def stop(self) -> None:
        self.app.writethrough.halt = True
        self.httpd.shutdown()
        self.httpd.server_close()

    def req(self, method: str, path: str, body: Any = None, raw: bytes | None = None, headers: dict[str, str] | None = None):
        return http_req(self.port, method, path, body, raw, headers)

    def j(self, method: str, path: str, body: Any = None):
        status, headers, payload = self.req(method, path, body)
        return status, json.loads(payload) if payload else None, headers


def http_req(port: int, method: str, path: str, body: Any = None, raw: Any = None, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    data = raw if raw is not None else (json.dumps(body) if body is not None else None)
    h = {"Content-Type": "application/json"} if body is not None else {}
    h.update(headers or {})
    conn.request(method, path, body=data, headers=h)
    resp = conn.getresponse()
    payload = resp.read()
    out = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, out, payload


def make_ts(path: Path, size: int = 1880, fill: bytes = b"\x47") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((fill * 188) * (size // 188))
    return path


def wait_for(cond: Callable[[], bool], timeout: float = 5.0, step: float = 0.02) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()
