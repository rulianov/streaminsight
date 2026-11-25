"""Fake backend for looking at the cycle 30 UI in a real browser (no StreamInsight needed).

    python3 tests/cycle30/ui/fake_backend.py [--no-groups] [--port 18030]

Serves src/streamscope/static and a small stateful API: /api/status (6 inputs, one recording group once started),
/api/capture/capabilities (404 with --no-groups), /api/capture (POST starts a group or a single recording), /api/capture/stop
(by group_id or stream_id), /api/capture/trigger, /api/library (two files of a finished group), DELETE /api/capture.
Everything else answers 404 {"error": "Not Found"}, which the UI tolerates. Requests are printed so the bodies can be checked.
"""
from __future__ import annotations

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC = Path(__file__).resolve().parents[3] / "src/streamscope/static"
GROUPS = "--no-groups" not in sys.argv
PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 18030
LOG: list[dict] = []
rec: dict[str, dict] = {}
trig: dict[str, dict] = {}
files = [
    {"path": "/c/la-20261125-101500-0500-rec-manual-g7f3a9c.ts", "name": "la-20261125-101500-0500-rec-manual-g7f3a9c.ts", "size": 412000000, "root": "captures", "root_label": "Captures", "deletable": True,
     "kinds": {"ts": True}, "meta": {"title": "NHL feed · Source", "origin": {"kind": "capture", "v": 1, "group": {"id": "g7f3a9c", "name": "NHL feed", "mode": "manual", "index": 0, "label": "Source", "size": 2, "t0": 1795625700,
                                                                          "members": [{"index": 0, "stream_id": "la", "label": "Source", "name": "la-20261125-101500-0500-rec-manual-g7f3a9c.ts"}, {"index": 1, "stream_id": "out", "label": "Output", "name": "out-20261125-101500-0500-rec-manual-g7f3a9c.ts"}]}}}},
    {"path": "/c/out-20261125-101500-0500-rec-manual-g7f3a9c.ts", "name": "out-20261125-101500-0500-rec-manual-g7f3a9c.ts", "size": 228000000, "root": "captures", "root_label": "Captures", "deletable": True,
     "kinds": {"ts": True}, "meta": {"title": "NHL feed · Output", "origin": {"kind": "capture", "v": 1, "group": {"id": "g7f3a9c", "name": "NHL feed", "mode": "manual", "index": 1, "label": "Output", "size": 2, "t0": 1795625700,
                                                                          "members": [{"index": 0, "stream_id": "la", "label": "Source", "name": "la-20261125-101500-0500-rec-manual-g7f3a9c.ts"}, {"index": 1, "stream_id": "out", "label": "Output", "name": "out-20261125-101500-0500-rec-manual-g7f3a9c.ts"}]}}}},
    {"path": "/c/single.ts", "name": "single.ts", "size": 1000, "root": "captures", "root_label": "Captures", "deletable": True, "kinds": {"ts": True}, "meta": {}},
]


def streams():
    out = []
    for sid, name, url, status in (("la", "NEWS1 TS-over-HTTP", "srt://198.51.100.70:34002", "running"), ("out", "LA-SPORTS1-out", "udp://239.1.1.2:5000", "running"),
                                   ("bk", "LA-SPORTS1-backup", "srt://198.51.100.71:1", "error"), ("ny", "NY-1", "udp://239.1.1.9:5000", "running"),
                                   ("sf", "SF-2", "rist://10.0.0.5:3000", "running"), ("off", "Spare", "udp://239.9.9.9:1", "disabled")):
        s = {"id": sid, "name": name, "url": url, "status": status, "capture_seconds": 20 if sid == "sf" else 30, "interface": "", "metrics": {"bitrate_bps": 0 if status != "running" else 10e6 + 1e6 * len(sid)},
             "thumbnail": {"eligible": False, "reason": "MPTS: 3 programs" if sid == "sf" else "off"}, "recording": rec.get(sid), "trigger": trig.get(sid), "last_recording": None}
        out.append(s)
    return out


def group_state(index, label, gid, size, siblings):
    return {"id": gid, "index": index, "size": size, "label": label, "name": "NHL feed after encoder swap", "t0": time.time(), "on_member_stop": "stop_all", "role": "leader" if index == 0 else "follower", "siblings": siblings}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj=None, ctype="application/json", raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(n) or b"{}")
        LOG.append({"method": self.command, "path": self.path, "body": data})
        print(self.command, self.path, json.dumps(data), flush=True)
        return data

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/status":
            return self.send(200, {"streams": streams(), "server_time": time.time()})
        if p == "/api/capture/capabilities":
            return self.send(200, {"groups": True, "version": 1, "max_members": 4, "watch": ["main", "any"], "on_member_stop": ["stop_all", "continue"], "stop_margin_s": 0.5, "ad_hoc_urls": False}) if GROUPS else self.send(404, {"error": "Not Found"})
        if p == "/api/health":
            return self.send(200, {"disks": [{"label": "Captures", "path": "/c", "free_bytes": 41e9 + 2 * 1024 ** 3, "total_bytes": 1e12, "used_percent": 50}]})
        if p in ("/api/library", "/api/files"):
            return self.send(200, {"files": files})
        if p in ("/api/analyses", "/api/alarms/facets"):
            return self.send(200, [] if p == "/api/analyses" else {"codes": []})
        name = "index.html" if p == "/" else p.lstrip("/")
        f = STATIC / name
        if f.is_file():
            ctype = {"js": "application/javascript", "css": "text/css", "html": "text/html"}.get(f.suffix[1:], "application/octet-stream")
            return self.send(200, raw=f.read_bytes(), ctype=ctype)
        self.send(404, {"error": "Not Found"})

    def do_POST(self):
        d, p = self.body(), self.path
        if p == "/api/capture" and d.get("companions"):
            gid = "g7f3a9c"
            ids = [d["stream_id"]] + [c["stream_id"] for c in d["companions"]]
            for i, sid in enumerate(ids):
                label = d.get("label") if i == 0 else d["companions"][i - 1].get("label", "")
                rec[sid] = {"elapsed_s": 252, "duration_s": d.get("duration_s"), "bytes": 412e6 // (i + 1), "kind": "manual", "group": group_state(i, label or "", gid, len(ids), [x for x in ids if x != sid])}
            if d.get("mode") == "buffer":
                rec.clear()
                return self.send(201, {"path": "/c/a", "analysis_id": 1, "group": {"members": [{"path": "/c/a", "analysis_id": 1}, {"path": "/c/b", "analysis_id": 2}]}})
            return self.send(202, {"name": "x.ts", "duration_s": d.get("duration_s"), "group": {"id": gid, "members": [{"stream_id": s} for s in ids]}})
        if p == "/api/capture":
            rec[d["stream_id"]] = {"elapsed_s": 3, "duration_s": d.get("duration_s"), "bytes": 5, "kind": "manual"}
            return self.send(202, {"name": "single.ts", "duration_s": d.get("duration_s")})
        if p == "/api/capture/stop":
            if "group_id" in d:
                rec.clear()
                return self.send(200, {"name": "x", "bytes": 640e6, "group": {"members": [{"name": files[0]["name"], "bytes": 412e6, "analysis_id": 1000123}, {"name": files[1]["name"], "bytes": 228e6, "analysis_id": 1000124}]}})
            rec.pop(d["stream_id"], None)
            return self.send(200, {"name": "single.ts", "bytes": 5})
        if p == "/api/capture/trigger":
            return self.send(201, {"scte35": True, "pre_s": 30, "post_s": 60, "packet_loss": False, "alarm": False, "group": {"members": d.get("companions", [])} if d.get("companions") else None})
        self.send(404, {"error": "Not Found"})

    def do_DELETE(self):
        d = self.body()
        if self.path == "/api/capture":
            if d["path"].startswith("/c/out"):
                return self.send(400, {"error": "wait for the running analysis to finish"})
            return self.send(200, {"bytes": 100})
        self.send(200, {})


if __name__ == "__main__":
    print(f"http://127.0.0.1:{PORT}/ (groups {'on' if GROUPS else 'off'})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
