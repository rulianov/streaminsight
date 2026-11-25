"""Fake backend for looking at the cycle 32 upload UI in a real browser (no StreamInsight needed).

    python3 tests/cycle32/ui/fake_backend.py [--old-server] [--port 18032] [--rate 20]

Serves src/streamscope/static plus a stateful tus 1.0.0 server on /v1/uploads (the contract of docs/cycle32-upload-ux.md
section 5): OPTIONS (Tus-Version, Tus-Max-Size, X-SI-Targets, and X-SI-Content-Check unless --old-server), POST create (name
rules as the old servers: a TS target accepts the six TS extensions, a PQ target the 22 video extensions; with the content
check any name is accepted unless it is non-media), HEAD, PATCH (throttled to --rate MiB/s; a name containing "full" gets one
507 at 60 %; with the content check a first PATCH whose first 2 KB are not TS gets 415 for the uploads target), DELETE.
Also: /api/upload-servers (SFTP enabled), /api/library, /api/files, /api/analyses, /api/inputs/import (a fixed preview),
PUT /api/library/meta. Everything else answers 404 {"error": "Not Found"}. State is in memory; requests are printed.
"""
from __future__ import annotations

import base64
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC = Path(__file__).resolve().parents[3] / "src/streamscope/static"
OLD = "--old-server" in sys.argv
PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 18032
RATE = float(sys.argv[sys.argv.index("--rate") + 1]) if "--rate" in sys.argv else 20.0
TS_NAMES = {".ts", ".mpg", ".mpeg", ".m2ts", ".mts", ".trp"}
VIDEO_NAMES = TS_NAMES | {".mov", ".mxf", ".mp4", ".m4v", ".mkv", ".avi", ".y4m", ".webm", ".264", ".h264", ".265", ".hevc", ".266", ".vvc", ".ivf", ".obu"}
NON_MEDIA = {".txt", ".json", ".log", ".csv", ".xlsx", ".xls", ".pdf", ".zip"}
LIMITS = {"uploads": 50 * 2 ** 30, "pq-references": 2 * 2 ** 40, "pq-outputs": 2 * 2 ** 40, "pq-inbox": 2 * 2 ** 40}
UPLOADS: dict[str, dict] = {}
LOG: list[str] = []
FILES: list[dict] = []


def sniff(data: bytes) -> bool:
    for step in (188, 192):
        for s in range(0, len(data) - 3 * step):
            if all(data[s + k * step] == 0x47 for k in range(4)):
                return True
    return False


def ext(name: str) -> str:
    i = name.rfind(".")
    return name[i:].lower() if i >= 0 else ""


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, obj=None, ctype="application/json", raw=None, headers=None):
        body = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Tus-Resumable", "1.0.0")
        for k, v in (headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(body)

    def json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def note(self):
        LOG.append(f"{self.command} {self.path}")
        print(self.command, self.path, flush=True)

    def do_OPTIONS(self):
        if self.path.split("?")[0] != "/v1/uploads":
            return self.send(404, {"error": "Not Found"})
        h = {"Tus-Version": "1.0.0", "Tus-Extension": "creation,expiration,termination", "Tus-Max-Size": 2 * 2 ** 40,
             "X-SI-Targets": ",".join(f"{k}={v}" for k, v in LIMITS.items())}
        if not OLD:
            h["X-SI-Content-Check"] = "ts-head"
        self.send(204, headers=h)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/status":
            return self.send(200, {"streams": [], "server_time": time.time()})
        if p == "/api/upload-servers":
            return self.send(200, {"servers": {"sftp": {"enabled": True, "endpoint": {"url": "sftp://lab.example:22/inbox"}},
                                               "ftp": {"enabled": False, "endpoint": {"url": "ftps://lab.example:21/"}},
                                               "smb": {"enabled": False}, "nfs": {"enabled": False}}, "accounts": [], "inbox": {}, "helper": {"installed": True, "compatible": True}})
        if p in ("/api/library", "/api/files"):
            return self.send(200, {"files": FILES})
        if p == "/api/analyses":
            return self.send(200, [])
        if p.startswith("/v1/uploads/"):
            u = UPLOADS.get(p.rsplit("/", 1)[1])
            if not u or not u.get("done"):
                return self.send(404, {"error": "Not Found"})
            return self.send(200, {"path": u["path"], "analysis_id": u.get("analysis_id")})
        name = "index.html" if p == "/" else p.lstrip("/")
        f = STATIC / name
        if f.is_file():
            ctype = {"js": "application/javascript", "css": "text/css", "html": "text/html", "svg": "image/svg+xml"}.get(f.suffix[1:], "application/octet-stream")
            return self.send(200, raw=f.read_bytes(), ctype=ctype)
        self.send(404, {"error": "Not Found"})

    def do_PUT(self):
        self.note()
        self.json_body()
        self.send(200, {})

    def do_POST(self):
        self.note()
        p = self.path.split("?")[0]
        if p == "/api/inputs/import":
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            return self.send(200, {"changes": [{"row": 2, "action": "add", "config": {"id": "n1", "name": "News 1", "url": "udp://239.1.1.1:5000", "interface": "", "enabled": True, "srt_latency_ms": 120}}],
                                   "errors": [], "rows": [{}], "revision": "r1"})
        if p != "/v1/uploads":
            self.json_body()
            return self.send(404, {"error": "Not Found"})
        md = {}
        for part in (self.headers.get("Upload-Metadata") or "").split(","):
            k, _, v = part.strip().partition(" ")
            md[k] = base64.b64decode(v).decode() if v else ""
        name, target, length = md.get("filename", ""), md.get("target", "uploads"), int(self.headers.get("Upload-Length") or 0)
        e = ext(name)
        if e in NON_MEDIA:
            return self.send(400, {"error": f"“{name}” is not a video file"})
        names = TS_NAMES if target == "uploads" else VIDEO_NAMES
        if OLD and e not in names:
            return self.send(400, {"error": "unsupported capture file name"})
        if length > LIMITS.get(target, 0):
            return self.send(413, {"error": "file too large"})
        uid = f"u{len(UPLOADS) + 1}"
        UPLOADS[uid] = {"name": name, "target": target, "length": length, "offset": 0, "head": b"", "path": f"/data/{target}/{name}", "tripped": False}
        self.send(201, headers={"Location": f"/v1/uploads/{uid}", "Upload-Expires": time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 86400))})

    def do_HEAD(self):
        u = UPLOADS.get(self.path.rsplit("/", 1)[1])
        if not u:
            return self.send(404)
        self.send(200, headers={"Upload-Offset": u["offset"], "Upload-Length": u["length"], "Cache-Control": "no-store",
                                "Upload-Expires": time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 86400))})

    def do_DELETE(self):
        self.note()
        uid = self.path.rsplit("/", 1)[-1]
        if UPLOADS.pop(uid, None) is None:
            self.json_body()
            return self.send(404, {"error": "Not Found"})
        self.send(204)

    def do_PATCH(self):
        u = UPLOADS.get(self.path.rsplit("/", 1)[1])
        n = int(self.headers.get("Content-Length") or 0)
        if not u:
            self.rfile.read(n)
            return self.send(404, {"error": "Not Found"})
        if int(self.headers.get("Upload-Offset", -1)) != u["offset"]:
            self.rfile.read(n)
            return self.send(409, {"error": "offset mismatch"}, headers={"Upload-Offset": u["offset"]})
        if "full" in u["name"] and not u["tripped"] and u["offset"] >= 0.6 * u["length"]:
            u["tripped"] = True
            self.rfile.read(n)
            return self.send(507, {"error": "not enough free space"})
        got = 0
        step = 1 << 20
        while got < n:
            block = self.rfile.read(min(step, n - got))
            if not block:
                break
            if len(u["head"]) < 2048:
                u["head"] += block[: 2048 - len(u["head"])]
            got += len(block)
            time.sleep(len(block) / (RATE * 2 ** 20))
        if not OLD and u["target"] == "uploads" and u["offset"] == 0 and len(u["head"]) >= 2048 and not sniff(u["head"]):
            UPLOADS.pop(self.path.rsplit("/", 1)[1], None)
            return self.send(415, {"error": "TS Analyzer needs an MPEG transport stream; this file is not one"}, headers={"Connection": "close"})
        u["offset"] += got
        headers = {"Upload-Offset": u["offset"]}
        if u["offset"] >= u["length"]:
            u["done"] = True
            u["analysis_id"] = 100 + len(UPLOADS) if u["target"] == "uploads" else None
            headers["X-SI-Path"] = u["path"]
            if u["analysis_id"]:
                headers["X-SI-Analysis-Id"] = u["analysis_id"]
            FILES.append({"path": u["path"], "name": u["name"], "size": u["length"], "root": u["target"], "root_label": u["target"], "kinds": {"ts": True}, "meta": {}})
        self.send(204, headers=headers)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            pass


if __name__ == "__main__":
    print(f"http://127.0.0.1:{PORT}/ ({'old server: names only' if OLD else 'content check on'}, {RATE} MiB/s)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
