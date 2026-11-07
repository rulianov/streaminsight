"""In-cluster mock webhook for cycle 10 (Teams / Slack / Telegram look alike). Standard library only.

Records every request that is not a control call (method, path, query, the headers that matter, the RAW body, received_at, a sequence number) to memory and a JSONL file,
and answers with a scripted reply. Control calls (path starts with /_):
  GET  /_requests[?after=<seq>]   all recorded requests after <seq>, as {"items": [...]}
  POST /_reset                    forget requests and the reply script
  POST /_script                   {"replies": [reply, ...], "path_prefix": "/optional"}   reply = {"status": 200, "body": "...", "retry_after": 3} | {"hang": 15} | {"close": true}
                                  replies are consumed in order by the matching requests; afterwards the default reply (200 {"ok":true}) applies
  GET  /_healthz
Nothing here ever leaves the cluster; it is the only destination the scratch release can reach (NetworkPolicy + NT_TEST_REDIRECT)."""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
REQUESTS: list[dict] = []
SCRIPT: list[dict] = []
PREFIX = {"value": ""}
JSONL = os.environ.get("MOCK_JSONL", "")
KEEP = ("content-type", "user-agent", "content-length")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _reply(self, status: int, body: bytes, ctype: str = "application/json", extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(body)

    def _control(self) -> bool:
        path, _, query = self.path.partition("?")
        if not path.startswith("/_"):
            return False
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if path == "/_healthz":
            self._reply(200, b'{"ok":true}')
        elif path == "/_requests" and self.command == "GET":
            after = int(dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("after", 0))
            with LOCK:
                items = [r for r in REQUESTS if r["seq"] > after]
            self._reply(200, json.dumps({"items": items}).encode())
        elif path == "/_reset" and self.command == "POST":
            with LOCK:
                REQUESTS.clear()
                SCRIPT.clear()
                PREFIX["value"] = ""
            if JSONL:
                open(JSONL, "w").close()
            self._reply(200, b'{"ok":true}')
        elif path == "/_script" and self.command == "POST":
            data = json.loads(body or b"{}")
            with LOCK:
                SCRIPT[:] = list(data.get("replies") or [])
                PREFIX["value"] = data.get("path_prefix") or ""
            self._reply(200, b'{"ok":true}')
        else:
            self._reply(404, b'{"error":"unknown control call"}')
        return True

    def _hook(self) -> None:
        if self._control():
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        path, _, query = self.path.partition("?")
        with LOCK:
            seq = (REQUESTS[-1]["seq"] if REQUESTS else 0) + 1
            record = {"seq": seq, "method": self.command, "path": path, "query": query, "received_at": time.time(),
                      "headers": {k: v for k, v in ((k.lower(), v) for k, v in self.headers.items()) if k in KEEP}, "body": raw.decode(errors="replace")}
            REQUESTS.append(record)
            reply = None
            if SCRIPT and path.startswith(PREFIX["value"]):
                reply = SCRIPT.pop(0)
        if JSONL:
            with open(JSONL, "a") as handle:
                handle.write(json.dumps(record) + "\n")
        reply = reply or {}
        if reply.get("hang"):
            time.sleep(float(reply["hang"]))
        if reply.get("close"):
            self.close_connection = True
            self.connection.close()
            return
        extra = {"Retry-After": reply["retry_after"]} if reply.get("retry_after") is not None else {}
        status = int(reply.get("status", 200))
        body = reply.get("body")
        if body is None:
            body = '{"ok":true}' if status == 200 else json.dumps({"ok": False, "error_code": status, "description": f"scripted {status}"})
        self._reply(status, body.encode(), extra=extra)

    do_GET = do_POST = do_PUT = _hook


def main() -> None:
    port = int(os.environ.get("MOCK_PORT", "8080"))
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    httpd.daemon_threads = True
    print(f"mock-webhook listening on {port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
