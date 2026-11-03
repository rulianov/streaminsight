"""Behaviour parity with the REAL legacy handler: the monolith's own ApiHandler + MonitorManager (SQLite store) on the same
directories versus the catalog Service (PostgreSQL store). Every case is run on both sides and must answer alike."""
from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from streamscope import app
from streamscope.monitor import MonitorManager

from .helpers import FakeHttp, PgCase, Service, http_req, make_ts, new_store

STABLE_HEADERS = ("content-type", "content-length", "content-range", "content-disposition", "accept-ranges", "cache-control")
OUTSIDE = "path is outside the configured media directories"


def read_response(sock: socket.socket) -> str:
    """Read one HTTP response (head + Content-Length body) from a raw socket."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    while len(body) < length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        body += chunk
    return (head + b"\r\n\r\n" + body).decode()


def strip_times(status: int, body: bytes) -> bytes:
    """A metadata row carries wall-clock created/updated; equal otherwise."""
    if status == 200:
        try:
            doc = json.loads(body)
            if isinstance(doc, dict) and "created" in doc:
                doc.pop("created"), doc.pop("updated")
                return json.dumps(doc).encode()
        except ValueError:
            pass
    return body


def legacy_for(media: Path, tmp: Path) -> tuple[MonitorManager, ThreadingHTTPServer]:
    config = {"capture_dir": str(media / "captures"), "upload_dir": str(media / "uploads"), "cache_dir": str(tmp / "legacy-cache"),
              "database": str(tmp / "legacy" / "streamscope.db"), "streams": [], "media_dirs": []}
    (tmp / "legacy").mkdir(parents=True, exist_ok=True)
    (tmp / "legacy" / "config.json").write_text(json.dumps(config))
    manager = MonitorManager(tmp / "legacy" / "config.json")
    manager.analyze_async = lambda path: 7                      # the monolith would start a job thread
    handler = type("Legacy", (app.ApiHandler,), {"manager": manager, "proxies": None, "indexes": None})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    return manager, httpd


class ParityBase(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-par-")).resolve()
        self.store = new_store()
        self.analyze = FakeHttp(lambda m, p, b: (202, {"analysis_id": 7}))
        self.svc = Service(self.tmp, self.store, {"CAT_ANALYZE_URL": self.analyze.url + "/api/analyze"})
        self.legacy, self.lhttpd = legacy_for(self.svc.mount, self.tmp)
        self.lport = self.lhttpd.server_address[1]

    def tearDown(self):
        self.svc.stop()
        self.lhttpd.shutdown()
        self.lhttpd.server_close()
        self.analyze.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def both(self, method, path, body=None, raw=None, headers=None):
        return (http_req(self.lport, method, path, body, raw, headers), self.svc.req(method, path, body, raw, headers))

    def same(self, method, path, body=None, raw=None, headers=None, msg=None):
        (ls, lh, lb), (cs, ch, cb) = self.both(method, path, body, raw, headers)
        self.assertEqual((cs, strip_times(cs, cb)), (ls, strip_times(ls, lb)), msg or f"{method} {path}")
        for name in STABLE_HEADERS:
            if name == "content-length" and cb != lb:       # rows with wall-clock timestamps differ in digits
                continue
            self.assertEqual(ch.get(name), lh.get(name), f"{method} {path} header {name}")
        return ls, lb, lh


class ListAndMetaTest(ParityBase):
    def build_tree(self):
        c, u = self.svc.captures, self.svc.uploads
        make_ts(c / "a.ts", 1880)
        make_ts(c / "b.ts", 3760)
        (c / "b.pcap").write_bytes(b"pcap")
        (c / "c.pcapng").write_bytes(b"x")
        make_ts(c / "c.ts")
        make_ts(c / "UP.TS")
        make_ts(c / "m.m2ts")
        make_ts(c / "sub" / "n.ts")
        make_ts(c / "sub" / "deeper" / "d.mpg")
        (c / "notes.txt").write_text("not media")
        (c / "dir.ts").mkdir()
        (c / "link.ts").symlink_to(c / "a.ts")
        (c / "out.ts").symlink_to(self.tmp / "legacy" / "config.json")
        make_ts(u / "u1.ts")
        make_ts(u / "u2.trp")
        for i, f in enumerate(sorted(c.glob("*.ts"))):
            os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))

    def copy_meta_to_catalog(self):
        rows = list(self.legacy.store.capture_meta().values())
        self.store.import_meta(rows)

    def test_list_equals_legacy(self):
        self.build_tree()
        for path, title in ((self.svc.captures / "a.ts", "A title"), (self.svc.uploads / "u1.ts", "Up")):
            self.legacy.set_capture_meta(str(path), {"title": title, "reference": "R1", "description": "line1\nline2"},
                                         source="Uploaded file" if "u1" in str(path) else None)
        self.copy_meta_to_catalog()
        self.assertEqual(self.svc.app.catalog.list_media(), self.legacy.list_media())
        status, body, _ = self.same("GET", "/api/files")
        doc = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(doc["roots"], [str(self.svc.captures), str(self.svc.uploads)])
        names = {f["name"]: f for f in doc["files"]}
        self.assertNotIn("notes.txt", names)
        self.assertNotIn("dir.ts", names)
        self.assertTrue(names["b.ts"]["pcap_available"] and names["c.ts"]["pcap_available"])
        self.assertTrue(names["a.ts"]["deletable"] and not names["n.ts"]["deletable"] and not names["link.ts"]["deletable"])
        self.assertTrue(names["UP.TS"]["deletable"] and not names["u1.ts"]["deletable"])
        self.assertEqual(names["a.ts"]["meta"]["title"], "A title")

    def test_head_equals_get_headers(self):
        self.build_tree()
        (ls, lh, _), (cs, ch, _) = self.both("HEAD", "/api/files")
        self.assertEqual((cs, ch.get("content-type"), ch.get("content-length")), (ls, lh.get("content-type"), lh.get("content-length")))

    def test_2000_entry_cutoff_branch(self):
        c = self.svc.captures
        for i in range(2003):
            (c / f"f{i:04d}.ts").write_bytes(b"x")
        mine, theirs = self.svc.app.catalog.list_media(), self.legacy.list_media()
        self.assertEqual(len(mine), 2000)
        self.assertEqual(len(theirs), 2000)
        self.assertEqual([f["name"] for f in mine], [f["name"] for f in theirs])    # same unsorted walk order

    def test_meta_post_and_errors(self):
        self.build_tree()
        path = str(self.svc.captures / "a.ts")
        (ls, _, lb), (cs, _, cb) = self.both("POST", "/api/capture/meta", {"path": path, "title": "T", "reference": "R", "description": "D\nE"})
        self.assertEqual(cs, ls)
        lrow, crow = json.loads(lb), json.loads(cb)
        self.assertEqual(list(crow), list(lrow))
        for k in ("path", "title", "reference", "description", "source"):
            self.assertEqual(crow[k], lrow[k])
        self.assertIsInstance(crow["created"], float)
        cases = [{"path": path, "title": "x" * 121}, {"path": path, "reference": "y" * 65}, {"path": path, "description": "z" * 2001},
                 {"path": path, "title": 5}, {"title": "no path"}, {"path": str(self.tmp / "legacy" / "config.json"), "title": "t"},
                 {"path": "captures/a.ts"}, {"path": ""}, {"path": str(self.svc.captures / "missing.ts")},
                 {"path": str(self.svc.captures / "out.ts")}, {"path": str(self.svc.captures / ".." / "legacy" / "config.json")}]
        for body in cases:
            self.same("POST", "/api/capture/meta", body)

    def test_meta_sql_semantics_empty_source_keeps_the_old_one(self):
        p = str(self.svc.captures / "a.ts")
        make_ts(self.svc.captures / "a.ts")
        row1 = self.store.set_capture_meta(p, "t1", "r", "d", "Uploaded file")
        row2 = self.store.set_capture_meta(p, "t2", "r", "d", None)
        self.assertEqual((row2["title"], row2["source"]), ("t2", "Uploaded file"))
        self.assertEqual(row2["created"], row1["created"])
        self.assertGreaterEqual(row2["updated"], row1["updated"])
        row3 = self.store.set_capture_meta(p, "t3", "r", "d", "Other")
        self.assertEqual(row3["source"], "Other")
        # the same sequence on the legacy SQLite store gives the same sources
        lp = str(self.svc.captures / "a.ts")
        self.legacy.store.set_capture_meta(lp, "t1", "r", "d", "Uploaded file")
        self.legacy.store.set_capture_meta(lp, "t2", "r", "d", None)
        self.assertEqual(self.legacy.store.capture_meta()[lp]["source"], "Uploaded file")


class TraversalAndDownloadTest(ParityBase):
    def setUp(self):
        super().setUp()
        c = self.svc.captures
        make_ts(c / "a.ts", 1880)
        (c / "a.pcap").write_bytes(b"P" * 100)
        make_ts(c / "b.ts", 1880)
        (c / "notes.txt").write_text("hello")
        (c / "link.ts").symlink_to(c / "a.ts")
        (c / "out.ts").symlink_to(self.tmp / "legacy" / "config.json")
        self.ts = str(c / "a.ts")

    def test_path_validation(self):
        c = self.svc.captures
        cases = [str(c / ".." / "legacy" / "config.json"), str(c) + "/%2e%2e/legacy/config.json", str(self.tmp / "legacy" / "streamscope.db"),
                 str(c / "out.ts"), "captures/a.ts", "", str(c / "nope.ts"), "/etc/hostname", str(c / "notes.txt")]
        for path in cases:
            self.same("GET", "/api/capture/download?path=" + quote(path, safe="/") + "&format=ts")
            self.same("GET", "/api/capture/download?path=" + quote(path, safe="") + "&format=ts")
            self.same("POST", "/api/capture/meta", {"path": path, "title": "t"})
            self.same("GET", "/api/capture/download?path=" + quote(path, safe="") + "&format=pcap")
        status, body, _ = self.same("GET", "/api/capture/download?path=" + quote(str(c / "notes.txt")) + "&format=ts")
        self.assertEqual(json.loads(body)["error"], "select a capture file")
        status, body, _ = self.same("GET", "/api/capture/download?path=" + quote(str(c / "../legacy/config.json")))
        self.assertEqual(json.loads(body)["error"], OUTSIDE)

    def test_download_formats_and_errors(self):
        q = quote(self.ts)
        self.same("GET", f"/api/capture/download?path={q}&format=ts")
        self.same("GET", f"/api/capture/download?path={q}&format=pcap")
        self.same("GET", f"/api/capture/download?path={q}&format=foo")
        self.same("GET", f"/api/capture/download?path={q}")
        status, body, _ = self.same("GET", "/api/capture/download?path=" + quote(str(self.svc.captures / "b.ts")) + "&format=pcap")
        self.assertIn("No original PCAP was recorded", json.loads(body)["error"])
        status, body, headers = self.same("GET", f"/api/capture/download?path={q}&format=pcap")
        self.assertEqual(headers["content-type"], "application/vnd.tcpdump.pcap")
        self.assertEqual(body, b"P" * 100)

    def test_ranges_are_byte_equal(self):
        q = quote(self.ts)
        size = 1880
        for rng in ("bytes=0-99", "bytes=100-", "bytes=-100", f"bytes={size}-", f"bytes={size - 1}-", "bytes=0-0", "bytes=5-2",
                    "bytes=abc", "bytes=0-99999"):
            self.same("GET", f"/api/capture/download?path={q}&format=ts", headers={"Range": rng}, msg=rng)
        (ls, lh, lb), (cs, ch, cb) = self.both("GET", f"/api/capture/download?path={q}&format=ts", headers={"Range": f"bytes={size}-"})
        self.assertEqual((ls, cs), (416, 416))
        self.assertEqual(ch["content-range"], f"bytes */{size}")
        self.same("HEAD", f"/api/capture/download?path={q}&format=ts")
        (_, _, lb), (_, _, cb) = self.both("GET", f"/api/capture/download?path={q}&format=ts", headers={"Range": "bytes=100-199"})
        self.assertEqual(cb, lb)
        self.assertEqual(len(cb), 100)


class UploadParityTest(ParityBase):
    def upload(self, headers, body: bytes):
        return self.both("POST", "/api/upload", raw=body, headers={"Content-Type": "application/octet-stream", **headers})

    def test_upload_success_and_meta(self):
        data = bytes(range(256)) * 40
        headers = {"X-Filename": "clip.ts", "X-Capture-Title": quote("Ünï title"), "X-Capture-Reference": "REF-1",
                   "X-Capture-Description": quote("l1\nl2")}
        (ls, lh, lb), (cs, ch, cb) = self.upload(headers, data)
        self.assertEqual((cs, json.loads(cb)), (ls, json.loads(lb)))
        self.assertEqual(cs, 201)
        self.assertEqual(json.loads(cb)["analysis_id"], 7)
        self.assertEqual((self.svc.uploads / "clip.ts").read_bytes(), data)
        self.assertEqual(self.analyze.requests[-1][2], json.dumps({"path": str(self.svc.uploads / "clip.ts")}).encode())
        row = self.store.get_meta(str(self.svc.uploads / "clip.ts"))
        lrow = self.legacy.store.capture_meta()[str(self.svc.uploads / "clip.ts")]
        for k in ("title", "reference", "description", "source"):
            self.assertEqual(row[k], lrow[k])
        self.assertEqual(row["source"], "Uploaded file")
        self.assertEqual(row["title"], "Ünï title")
        self.assertEqual([p.name for p in self.svc.uploads.iterdir()], ["clip.ts"])      # no .part left

    def test_filename_cases(self):
        body = b"\x47" * 188
        for name, status in (("../../a.ts", 201), (".h.ts", 400), ("a.mp4", 400), (None, 201), ("", 400), ("sp ace.TS", 201), ("x.m2ts", 201)):
            headers = {} if name is None else {"X-Filename": name}
            (ls, _, lb), (cs, _, cb) = self.upload(headers, body)
            self.assertEqual((cs, json.loads(cb)), (ls, json.loads(lb)), name)
            self.assertEqual(cs, status, name)
        self.assertTrue((self.svc.uploads / "a.ts").is_file())
        self.assertTrue((self.svc.uploads / "capture.ts").is_file())
        (_, _, lb), _ = self.upload({"X-Filename": ".h.ts"}, body)
        self.assertEqual(json.loads(lb)["error"], "unsupported capture file name")

    def test_size_and_meta_errors(self):
        (ls, _, lb), (cs, _, cb) = self.both("POST", "/api/upload", raw=b"", headers={"X-Filename": "a.ts"})
        self.assertEqual((cs, json.loads(cb)), (ls, json.loads(lb)))
        self.assertEqual(json.loads(cb)["error"], "invalid upload size")
        for headers in ({"X-Capture-Title": "t" * 121}, {"X-Capture-Reference": "r" * 65}, {"X-Capture-Description": "d" * 2001}):
            (ls, _, lb), (cs, _, cb) = self.upload({"X-Filename": "m.ts", **headers}, b"\x47" * 188)
            self.assertEqual((cs, json.loads(cb)), (ls, json.loads(lb)))
            self.assertEqual(cs, 400)
        self.assertFalse((self.svc.uploads / "m.ts").exists())

    def test_oversize_header_only_request_answers_without_a_body(self):
        """Content-Length above the cap: 400 invalid upload size on both sides, answered before any body byte is sent."""
        for port in (self.lport, self.svc.port):
            s = socket.create_connection(("127.0.0.1", port), timeout=10)
            s.sendall(b"POST /api/upload HTTP/1.1\r\nHost: x\r\nX-Filename: big.ts\r\nContent-Length: 53687091201\r\n\r\n")
            data = read_response(s)
            s.close()
            self.assertTrue(data.startswith("HTTP/1.1 400"), data)
            self.assertIn("invalid upload size", data)
            if port == self.svc.port:
                self.assertIn("Connection: close", data)        # deviation: an unread body must not corrupt a reused connection

    def test_interrupted_upload(self):
        for port in (self.lport, self.svc.port):
            s = socket.create_connection(("127.0.0.1", port), timeout=10)
            s.sendall(b"POST /api/upload HTTP/1.1\r\nHost: x\r\nX-Filename: cut.ts\r\nContent-Length: 1000\r\n\r\n" + b"x" * 10)
            s.shutdown(socket.SHUT_WR)
            data = read_response(s)
            s.close()
            self.assertIn("upload interrupted", data, port)

    def test_expect_100_continue(self):
        s = socket.create_connection(("127.0.0.1", self.svc.port), timeout=10)
        s.sendall(b"POST /api/upload HTTP/1.1\r\nHost: x\r\nX-Filename: e.ts\r\nContent-Length: 188\r\nExpect: 100-continue\r\n\r\n")
        self.assertTrue(s.recv(1024).startswith(b"HTTP/1.1 100"))
        s.sendall(b"\x47" * 188)
        self.assertIn(b"201", s.recv(65536).split(b"\r\n")[0])
        s.close()

    def test_analysis_service_down_after_store(self):
        self.svc.app.catalog.analyzer.url = "http://127.0.0.1:1/api/analyze"
        _, _, body = self.svc.req("POST", "/api/upload", raw=b"\x47" * 188, headers={"X-Filename": "n.ts"})
        self.assertEqual(json.loads(body)["error"], "analysis service unavailable")
        self.assertTrue((self.svc.uploads / "n.ts").is_file())

    def test_listing_shows_the_upload_with_its_source(self):
        self.upload({"X-Filename": "z.ts", "X-Capture-Title": "Zed"}, b"\x47" * 188)
        _, doc, _ = self.svc.j("GET", "/api/files")
        item = next(f for f in doc["files"] if f["name"] == "z.ts")
        self.assertEqual((item["meta"]["title"], item["meta"]["source"], item["deletable"]), ("Zed", "Uploaded file", False))


class RoutingTest(ParityBase):
    def test_unknown_paths_and_shapes(self):
        for method in ("POST", "DELETE", "PUT"):
            status, doc, _ = self.svc.j(method, "/api/capture/stop", {})
            self.assertEqual((status, doc), (404, {"error": "not found"}))
        self.assertEqual(self.svc.req("GET", "/api/nothing")[0], 404)
        self.assertEqual(self.svc.req("GET", "/v1/uploads/..%2fx")[0], 404)
        self.assertEqual(self.svc.req("GET", "/v1/filesX")[0], 404)

    def test_headers_on_every_answer(self):
        for path in ("/api/files", "/healthz", "/api/nothing", "/v1/files"):
            _, headers, _ = self.svc.req("GET", path)
            self.assertEqual(headers["x-served-by"], "media-catalog", path)
            self.assertEqual(headers["x-si-pod"], "pod-a", path)
        _, headers, _ = self.svc.req("GET", "/api/files")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["content-type"], "application/json")

    def test_body_too_large_and_bad_json(self):
        status, doc, _ = self.svc.j("POST", "/api/capture/meta", None)
        self.assertEqual(status, 400)
        for port in (self.lport, self.svc.port):       # answered from the header alone; the body is never read
            s = socket.create_connection(("127.0.0.1", port), timeout=10)
            s.sendall(b"POST /api/capture/meta HTTP/1.1\r\nHost: x\r\nContent-Length: 1048577\r\n\r\n")
            data = read_response(s)
            s.close()
            self.assertTrue(data.startswith("HTTP/1.1 400"), data)
            self.assertIn("request body too large", data)

    def test_readyz_and_healthz(self):
        self.assertEqual(self.svc.j("GET", "/healthz")[:2], (200, {"status": "ok"}))
        self.assertEqual(self.svc.j("GET", "/readyz")[:2], (200, {"status": "ready"}))
        os.chmod(self.svc.mount / ".staging", 0o555)
        try:
            if os.geteuid() != 0:
                self.assertEqual(self.svc.j("GET", "/readyz")[0], 503)
        finally:
            os.chmod(self.svc.mount / ".staging", 0o755)
        self.svc.app.state["draining"] = True
        self.assertEqual(self.svc.j("GET", "/readyz")[0], 503)


if __name__ == "__main__":
    unittest.main()
