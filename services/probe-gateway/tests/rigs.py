"""Gateway rigs: informer over a fake API server, a fake NATS bus, optionally a real legacy stand-in behind the gateway."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from streamscope.app import ApiHandler

from probe_gateway import log as pg_log
from probe_gateway.api import Context, make_handler
from probe_gateway.config import Config
from probe_gateway.informer import Informer, SourceCache
from probe_gateway.metrics import Metrics
from probe_gateway.natscmd import Reply

from .fake_kube import FakeKube
from .legacy_harness import Legacy, call

pg_log.QUIET = True
NS = "streaminsight-ingest"


def stream(source_id: str, **extra: Any) -> dict[str, Any]:
    return {"id": source_id, "name": source_id.upper(), "url": "udp://127.0.0.1:47001", "enabled": False, **extra}


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"{what} did not become true within {timeout}s")


class FakeBus:
    """Records requests; `handler(subject, payload, headers, timeout)` returns a Reply or raises NoResponders / BusTimeout / BusUnavailable."""

    def __init__(self, handler: Callable[..., Reply] | None = None) -> None:
        self.handler = handler
        self.requests: list[tuple[str, dict[str, Any], dict[str, str], float]] = []
        self.lock = threading.Lock()

    def request(self, subject: str, payload: bytes, headers: dict[str, str], timeout: float) -> Reply:
        with self.lock:
            self.requests.append((subject, json.loads(payload), headers, timeout))
        if self.handler is None:
            raise AssertionError("unexpected bus request")
        return self.handler(subject, payload, headers, timeout)


def json_reply(result: Any = None, ok: bool = True, status: int = 400, error: str = "") -> Reply:
    doc = {"ok": True, "result": result} if ok else {"ok": False, "status": status, "error": error}
    return Reply({}, json.dumps(doc).encode())


class GatewayRig:
    def __init__(self, streams: list[dict[str, Any]] | None = None, bus: FakeBus | None = None, with_legacy: bool = True,
                 legacy_url: str | None = None, **cfg_kw: Any) -> None:
        self.legacy = Legacy(streams or []) if with_legacy else None
        self.direct = Legacy(streams or []) if with_legacy else None
        self.kube = FakeKube()
        self.bus = bus
        url = legacy_url if legacy_url is not None else (self.legacy.url if self.legacy else "http://127.0.0.1:9")
        self.cfg = replace(Config(), namespace=NS, legacy_url=url, pod_name="test-pod", version="test", **cfg_kw)
        self.cache = SourceCache()
        self.informer = Informer(self.kube, NS, self.cache, backoff_s=0.01, watch_timeout_s=30)
        self.informer.start()
        assert self.informer.wait_synced(5)
        self.metrics = Metrics()
        self.ctx = Context(cfg=self.cfg, cache=self.cache, bus=bus, metrics=self.metrics, informer=self.informer)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.ctx))
        self.server.daemon_threads = True
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def probe_source(self, source_id: str, enabled: bool = True, engine: str | None = "probe") -> None:
        from probe_gateway.crmap import engine_of
        self.kube.put(source_id, engine=engine, enabled=enabled)

        def seen() -> bool:
            obj = self.cache.by_source_id(source_id)
            return obj is not None and engine_of(obj) == (engine or "legacy") and obj["spec"]["enabled"] == enabled

        wait_until(seen, what="informer")

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.informer.stop()
        if self.legacy:
            self.legacy.close()
            self.direct.close()


class Baseline:
    """The UNMODIFIED streamscope ApiHandler over a stub manager: the reference answers for engine=probe parity."""

    def __init__(self, manager: Any) -> None:
        class Handler(ApiHandler):
            def log_message(self, fmt, *args):
                pass

        Handler.manager = manager
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Stub(ThreadingHTTPServer):
    """A tiny HTTP upstream that records requests and answers with a canned response."""

    def __init__(self, status: int = 200, body: bytes = b'{"ok":true}', headers: dict[str, str] | None = None) -> None:
        self.seen: list[tuple[str, str, bytes, dict[str, str]]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _go(self):
                length = int(self.headers.get("Content-Length", 0))
                data = self.rfile.read(length) if length else b""
                outer.seen.append((self.command, self.path, data, dict(self.headers)))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_POST = do_DELETE = do_PUT = do_HEAD = _go

            def log_message(self, *a):
                pass

        super().__init__(("127.0.0.1", 0), H)
        self.daemon_threads = True
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def close(self) -> None:
        self.shutdown()
        self.server_close()
