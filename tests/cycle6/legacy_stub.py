#!/usr/bin/env python3
"""Stub legacy-core for the DELETE /api/database scope=all tests (never the real legacy-core). Runs in a scratch pod (the service image).
STUB_MODE=ok   GET /api/analyses -> two canned legacy rows; DELETE /api/database -> 200 with legacy's body shape and WAL warning
STUB_MODE=fail DELETE /api/database -> 500 {"error":"boom"}
Every request is logged as one JSON line {"m","path","body"} so the test can prove what was (not) forwarded."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODE = os.environ.get("STUB_MODE", "ok")
ROWS = [{"id": 2, "ts": 1700000002.5, "path": "/var/lib/streamscope/uploads/stub-b.ts", "status": "complete", "error": None, "capture": None},
        {"id": 1, "ts": 1700000001.5, "path": "/var/lib/streamscope/uploads/stub-a.ts", "status": "complete", "error": None, "capture": None}]


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, status, obj, extra=None):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(n).decode() if n else ""

    def do_GET(self):
        print(json.dumps({"m": "GET", "path": self.path, "body": ""}), flush=True)
        if self.path.startswith("/api/analyses"):
            self._send(200, ROWS)
        elif self.path.startswith("/api/analysis/"):
            self._send(404, {"error": "not found"})
        else:
            self._send(404, {"error": "not found"})

    do_HEAD = do_GET

    def do_DELETE(self):
        body = self._body()
        print(json.dumps({"m": "DELETE", "path": self.path, "body": body}), flush=True)
        if MODE == "fail":
            self._send(500, {"error": "boom"})
            return
        data = json.loads(body or "{}")
        if data.get("scope") == "all":
            self._send(200, {"deleted": {"analyses": 3, "alarms": 10, "scte35": 2, "metrics": 5, "pid_metrics": 1, "srt_metrics": 0},
                             "warning": "records deleted; WAL truncation deferred because the database is busy"})
        elif data.get("scope") == "analysis":
            self._send(200, {"deleted": {"analyses": 1}})
        else:
            self._send(400, {"error": "unknown input"})


ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
