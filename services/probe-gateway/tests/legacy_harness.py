"""A real legacy-core stand-in: the UNMODIFIED baseline ApiHandler + MonitorManager over a temp config.json, on a local port.

Used as (a) the reference ("L") of the parity matrix and (b) the forward target of the registry in mirror mode, whose follower reads the
very same config.json. Inputs are disabled unless a test needs a live worker.
"""
from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import tempfile

from streamscope.app import ApiHandler
from streamscope.monitor import MonitorManager



def write_config(path, streams, extra=None):
    payload = {"capture_dir": "/tmp/c", "database": "/tmp/t.db", **(extra or {}), "streams": streams}
    path.write_text(json.dumps(payload, indent=2) + "\n")


class Legacy:
    def __init__(self, streams: list[dict[str, Any]]) -> None:
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.path = root / "config.json"
        write_config(self.path, streams, {"capture_dir": str(root / "c"), "database": str(root / "t.db")})
        self.manager = MonitorManager(self.path)

        class Handler(ApiHandler):
            pass

        Handler.manager = self.manager
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def streams(self) -> list[dict[str, Any]]:
        return json.loads(self.path.read_text())["streams"]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.manager.stop()
        self.manager.store.db.close()
        self.dir.cleanup()


def call(port: int, method: str, path: str, body: bytes | str | dict | None = None, headers: dict[str, str] | None = None,
         advertise_length: int | None = None) -> tuple[int, dict[str, str], bytes]:
    """One request on a fresh connection. `advertise_length` sends a Content-Length without the body (the 2 MiB / 1 MiB limits)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        if isinstance(body, dict):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        hdrs = dict(headers or {})
        if advertise_length is not None:
            conn.putrequest(method, path)
            for k, v in hdrs.items():
                conn.putheader(k, v)
            conn.putheader("Content-Length", str(advertise_length))
            conn.endheaders()
        else:
            if body is not None and "Content-Type" not in hdrs:
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.title(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()
