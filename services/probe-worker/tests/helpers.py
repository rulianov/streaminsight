"""Shared helpers for the probe-worker unit tests."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from probe_worker import log as pw_log
from probe_worker.bus import Bus
from probe_worker.store import Identity, ProbeStore

pw_log.QUIET = True


def wait_until(predicate: Callable[[], bool], timeout: float = 10.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"{what} did not become true within {timeout}s")


def datagram(sequence: int, pid: int) -> bytes:
    """One RTP datagram with 7 TS packets (the baseline tests' generator)."""
    header = (b"\x80\x21" + (sequence & 65535).to_bytes(2, "big") + ((sequence * 90) & 0xFFFFFFFF).to_bytes(4, "big")
              + pid.to_bytes(4, "big"))
    return header + b"".join(bytes([0x47, pid >> 8, pid & 255, 0x10 | ((sequence * 7 + index) & 15)]) + bytes(184) for index in range(7))


def ident(**kw: Any) -> Identity:
    values = dict(source_id="la", cr_name="ls-la-0123456789", pod="probe-ls-la", node="tsanalyzer", pod_uid="uid-1", version="1.0.0")
    values.update(kw)
    return Identity(**values)


class HttpStub:
    """ts-analysis and media-catalog in one tiny server: records every request, answers 202 {"id": n} / 200 {}."""

    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        outer = self
        self.requests: list[tuple[str, str, dict]] = []
        self.fail = False
        self.next_id = 77

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _go(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.requests.append((self.command, self.path, body))
                if outer.fail:
                    self.send_response(503)
                    answer = b'{"error":"down"}'
                elif self.path == "/v1/analyses":
                    self.send_response(202)
                    answer = json.dumps({"id": outer.next_id}).encode()
                    outer.next_id += 1
                else:
                    self.send_response(200)
                    answer = b"{}"
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            do_POST = do_PUT = _go

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Rig:
    """Bus + ProbeStore against a FakeNats."""

    def __init__(self, server: Any, **kw: Any) -> None:
        self.server = server
        bus_kw = {k: kw.pop(k) for k in list(kw) if k in ("queue_fast", "queue_events", "retry_until_s", "ack_timeout_s", "in_flight")}
        self.ident = ident(**kw)
        self.bus = Bus(server.url, name="test", **bus_kw)
        self.store = ProbeStore(self.bus, self.ident, None)
        self.bus.start()

    def close(self) -> None:
        self.bus.stop(drain_s=1.0)
