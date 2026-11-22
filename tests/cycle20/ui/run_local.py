"""Runs the real monolith for the cycle 20 W2 Picture quality UI checks (tests/cycle20/ui, shots in tests/cycle20/ui/shots).

    PYTHONPATH=src python3 tests/cycle20/ui/run_local.py WORKDIR [--media DIR] [--no-report-stub]

* The monolith listens on http://127.0.0.1:18020/ with an empty database and WORKDIR/{captures,uploads,cache,pq}.
* With --media DIR, files are copied in once: DIR/*.mov -> pq/references, DIR/*.mp4 -> pq/outputs, DIR/*.ts -> uploads
  (make them with tests/cycle20/ui/make_media.sh).
* A small front on http://127.0.0.1:18021/ forwards everything to the monolith and, unless --no-report-stub, answers the
  cycle 20 W6 report API (section 7.3: capabilities, templates, reports, download, preview) from memory, because W6 is a
  parallel work stream that is not merged here. The stub builds tiny reports from the real job data; it only exists so
  the report dialog and the Reports band can be driven end to end. Open :18020 to see the page without a report API
  (buttons hidden by feature detection).

Nothing here touches a real StreamInsight, the cluster or any remote host."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

APP_PORT, FRONT_PORT = 18020, 18021
TEMPLATES: dict[str, dict] = {}
REPORTS: dict[str, dict] = {}


def app_json(path: str):
    conn = http.client.HTTPConnection("127.0.0.1", APP_PORT, timeout=30)
    conn.request("GET", path)
    return json.loads(conn.getresponse().read())


def report_html(report: dict) -> str:
    jobs = {j["id"]: j for j in app_json("/api/pq/jobs")}
    rows = "".join(
        f"<tr><td>{j['output']['name']}</td><td>{(j.get('summary') or {}).get('vmaf')}</td></tr>"
        for j in (jobs.get(i) for i in report["job_ids"]) if j)
    return (f"<!doctype html><meta charset=utf-8><title>{report.get('title') or 'Report'}</title>"
            f"<h1>{report.get('title') or 'Picture-quality report (stub)'}</h1><p>Stub of the W6 report API for UI tests.</p>"
            f"<table border=1><tr><th>Encode</th><th>VMAF</th></tr>{rows}</table>")


class Front(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    stub = True

    def log_message(self, *args):  # quiet
        pass

    def _send(self, status: int, body: bytes, ctype: str = "application/json", extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data).encode())

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _report_api(self) -> bool:
        url = urlsplit(self.path)
        path, query = url.path, parse_qs(url.query)
        if not self.stub or not path.startswith(("/api/pq/report", "/api/pq/reports")):
            return False
        now = time.time()
        for report in REPORTS.values():  # queued -> running -> complete over ~6 s
            age = now - report["created"]
            if report["status"] != "complete":
                report["status"], report["progress"] = ("queued", 0) if age < 1.5 else ("running", min(.99, (age - 1.5) / 4)) \
                    if age < 5.5 else ("complete", 1)
                if report["status"] == "complete":
                    report["size"] = len(report_html(report))
        method = self.command
        if path == "/api/pq/reports/capabilities" and method == "GET":
            return self._json({"formats": ["html", "csv", "xlsx"], "thumbnails": False}) or True
        if path == "/api/pq/report-templates":
            if method == "GET":
                return self._json({"templates": list(TEMPLATES.values())}) or True
            data = json.loads(self._body() or b"{}")
            tid = uuid.uuid4().hex[:8]
            TEMPLATES[tid] = {"id": tid, "builtin": False, "template": data}
            return self._json(TEMPLATES[tid], 201) or True
        if path.startswith("/api/pq/report-templates/") and method == "DELETE":
            TEMPLATES.pop(path.rsplit("/", 1)[-1], None)
            return self._json({"deleted": True}) or True
        if path == "/api/pq/reports/preview" and method == "POST":
            data = json.loads(self._body() or b"{}")
            return self._send(200, report_html(data).encode(), "text/html; charset=utf-8") or True
        if path == "/api/pq/reports":
            if method == "GET":
                return self._json(sorted(REPORTS.values(), key=lambda r: -r["created"])) or True
            data = json.loads(self._body() or b"{}")
            if not data.get("job_ids"):
                return self._json({"error": "choose at least one comparison"}, 400) or True
            rid = uuid.uuid4().hex[:12]
            REPORTS[rid] = {"id": rid, "status": "queued", "progress": 0, "created": now, "job_ids": data["job_ids"],
                            "title": data.get("title") or "", "template": data.get("template") or {},
                            "formats": (data.get("template") or {}).get("formats", ["html"]), "size": 0}
            return self._json(REPORTS[rid], 202) or True
        parts = path.split("/")
        if len(parts) >= 5 and parts[3] == "reports" and parts[4] in REPORTS:
            report = REPORTS[parts[4]]
            if len(parts) == 6 and parts[5] == "download":
                fmt = query.get("format", ["html"])[0]
                body = report_html(report).encode()
                disposition = "inline" if query.get("inline") else f'attachment; filename="report.{fmt}"'
                return self._send(200, body, "text/html; charset=utf-8" if fmt == "html" else "application/octet-stream",
                                  {"Content-Disposition": disposition}) or True
            if method == "DELETE":
                REPORTS.pop(parts[4])
                return self._json({"deleted": True}) or True
            return self._json(report) or True
        return self._json({"error": "not found"}, 404) or True

    def _forward(self):
        if self._report_api():
            return
        body = self._body()
        conn = http.client.HTTPConnection("127.0.0.1", APP_PORT, timeout=600)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
        conn.request(self.command, self.path, body=body or None, headers=headers)
        r = conn.getresponse()
        data = r.read()
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in ("connection", "transfer-encoding", "content-length", "date", "server"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _forward


def main() -> None:
    work = Path(sys.argv[1]).resolve()
    args = sys.argv[2:]
    Front.stub = "--no-report-stub" not in args
    for d in ("captures", "uploads", "cache", "pq/references", "pq/outputs"):
        (work / d).mkdir(parents=True, exist_ok=True)
    if "--media" in args:
        media = Path(args[args.index("--media") + 1])
        for src in media.iterdir():
            dest = {".mov": "pq/references", ".mp4": "pq/outputs", ".ts": "uploads"}.get(src.suffix)
            if dest and not (work / dest / src.name).exists():
                shutil.copy2(src, work / dest / src.name)
    config = {"http_bind": "127.0.0.1", "http_port": APP_PORT, "access_log": False,
              "database": str(work / "streamscope.db"), "capture_dir": str(work / "captures"),
              "upload_dir": str(work / "uploads"), "cache_dir": str(work / "cache"), "media_dirs": [],
              "retention_days": 1, "streams": []}
    (work / "config.json").write_text(json.dumps(config))
    # health.py logs version('streamscope'): give an uninstalled checkout minimal package metadata.
    meta = work / "pkgmeta" / "streamscope-0.0.0.dev0.dist-info"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "METADATA").write_text("Metadata-Version: 2.1\nName: streamscope\nVersion: 0.0.0.dev0\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(__file__).resolve().parents[3] / "src"), str(work / "pkgmeta")])}
    app = subprocess.Popen([sys.executable, "-m", "streamscope.app", "--config", str(work / "config.json")], env=env)
    server = ThreadingHTTPServer(("127.0.0.1", FRONT_PORT), Front)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"monolith http://127.0.0.1:{APP_PORT}/  front (report stub {Front.stub}) http://127.0.0.1:{FRONT_PORT}/  work {work}",
          flush=True)
    try:
        app.wait()
    finally:
        app.terminate()
        server.shutdown()


if __name__ == "__main__":
    main()
