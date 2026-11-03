"""Shared test helpers: store factories (memory always, PostgreSQL when available), media-file fixtures."""
from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
from typing import Any

from .memory_store import MemoryStore

_PG: dict[str, Any] = {}


def pg_url() -> str | None:
    """URL of a PostgreSQL for tests: MI_TEST_DB_URL, else a throwaway server from the optional `pgserver` package."""
    if "url" in _PG:
        return _PG["url"]
    url = os.environ.get("MI_TEST_DB_URL")
    if not url:
        try:
            import pgserver
            _PG["server"] = pgserver.get_server(tempfile.mkdtemp(prefix="mi-test-pg-"))
            url = _PG["server"].get_uri()
        except Exception:
            url = None
    _PG["url"] = url
    return url


class PgTestStore:
    """PgStore on a throwaway schema, plus the same test hooks as MemoryStore."""

    def __new__(cls):
        from media_inspector.store import PgStore
        schema = "test_" + uuid.uuid4().hex[:10]
        store = PgStore(pg_url(), schema)
        store.migrate()
        store.age_heartbeat = lambda key, seconds: _exec(
            store, "UPDATE proxy_jobs SET heartbeat_at = heartbeat_at - make_interval(secs => %s) WHERE key=%s", (seconds, key))
        store.attempts = lambda key: _one(store, "SELECT attempts FROM proxy_jobs WHERE key=%s", (key,))
        store.status_of = lambda key: _one(store, "SELECT status FROM proxy_jobs WHERE key=%s", (key,))
        store.drop = lambda: _exec(store, f'DROP SCHEMA "{schema}" CASCADE', ())
        return store


def _exec(store: Any, sql: str, params: tuple) -> None:
    with store._conn() as conn:
        conn.execute(sql, params)


def _one(store: Any, sql: str, params: tuple) -> Any:
    with store._conn() as conn:
        return conn.execute(sql, params).fetchone()[0]


def store_kinds() -> list[str]:
    return ["memory"] + (["pg"] if pg_url() else [])


def make_store(kind: str) -> Any:
    return MemoryStore() if kind == "memory" else PgTestStore()


def fake_key(seed: str, length: int = 40) -> str:
    return (hashlib.sha256(seed.encode()).hexdigest() * 2)[:length]


# ---------------------------------------------------------------------------------------------------- servers / media
import json as _json
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_video(path: Path, seconds: int = 2, fps: int = 25, audio: bool = True) -> Path:
    """Small H.264 (+AAC) transport stream generated with ffmpeg, 64x48, a GOP of 10 frames."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=64x48:rate={fps}:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "10", "-preset", "ultrafast"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "64k"]
    subprocess.run(cmd + [str(path)], check=True)
    return path


class Replica:
    """One API instance (Handler on an ephemeral port) for tests."""

    def __init__(self, tmp: Path, store, name: str, peers=None, enabled: bool = False, cache: Path | None = None,
                 roots=None, hop_timeout: float = 10.0) -> None:
        from media_inspector.affinity import Affinity
        from media_inspector.api import build, make_handler
        from media_inspector.config import Config
        self.cache = cache or tmp / "cache"
        for sub in ("index", "hdr", "proxy", "frames"):
            (self.cache / sub).mkdir(parents=True, exist_ok=True)
        roots = roots or [str(tmp / "media")]
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), type("H", (), {}))     # placeholder to learn the port
        self.port = self.httpd.server_address[1]
        self.httpd.server_close()
        self.addr = f"127.0.0.1:{self.port}"
        self.cfg = Config.from_env({"MI_DB_URL": "x", "MI_CACHE_DIR": str(self.cache), "MI_MEDIA_ROOTS": _json.dumps(roots),
                                    "POD_NAME": name, "POD_IP": self.addr, "MI_AFFINITY": "true" if enabled else "false"})
        files, proxies, pservice, self.affinity = build(self.cfg, store)
        self.affinity.resolver = lambda _name: sorted(peers or [])
        self.affinity.read_s = hop_timeout
        self.affinity.refresh()
        self.store = store
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), make_handler(files, proxies, pservice, store, self.cfg, self.affinity))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def req(self, method, path, body=None, raw=None, headers=None):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        data = raw if raw is not None else (_json.dumps(body) if body is not None else None)
        h = {"Content-Type": "application/json"} if data else {}
        h.update(headers or {})
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        payload = resp.read()
        out = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, out, payload

    def j(self, method, path, body=None):
        status, headers, payload = self.req(method, path, body)
        return status, _json.loads(payload), headers
