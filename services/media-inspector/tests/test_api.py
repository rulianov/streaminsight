"""HTTP layer: shapes, status codes and error texts of app.py's media routes, compared with the REAL legacy ApiHandler
(run on the same duck-typed manager) for every error case, plus the proxy queue flow and Range serving."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from streamscope import app, media

from media_inspector import __version__
from media_inspector.adapters import Files

from .helpers import HAVE_FFMPEG, Replica, make_store, make_video, store_kinds
from .test_identity import NoThread

OUTSIDE = "path is outside the configured media directories"


class LegacyServer:
    """The monolith's own ApiHandler on the same media roots and cache, with its in-memory ProxyManager."""

    def __init__(self, roots, cache: Path) -> None:
        handler = type("Legacy", (app.ApiHandler,), {
            "manager": Files(roots, cache), "proxies": media.ProxyManager(cache), "indexes": app.IndexCache()})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.port = self.httpd.server_address[1]

    def req(self, method, path, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        conn.request(method, path, body=data, headers=headers or {})
        resp = conn.getresponse()
        payload = resp.read()
        out = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, out, payload

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class ApiBase:
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-api-")).resolve()
        for d in ("media", "elsewhere"):
            (self.tmp / d).mkdir()
        self.store = make_store(self.kind)
        self.r = Replica(self.tmp, self.store, "pod-a")
        self.legacy = LegacyServer([str(self.tmp / "media")], self.tmp / "legacy-cache")
        self.media = self.tmp / "media"
        (self.tmp / "elsewhere" / "secret.ts").write_bytes(b"s")
        self.junk = self.media / "junk.ts"
        self.junk.write_bytes(b"x" * 600)

    def tearDown(self):
        self.r.stop()
        self.legacy.stop()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def both(self, method, path, body=None, raw=None, headers=None):
        mine = self.r.req(method, path, body, raw, headers)
        theirs = self.legacy.req(method, path, body, raw, headers)
        return mine, theirs

    def assert_same(self, method, path, body=None, raw=None, headers=None, compare_headers=()):
        (ms, mh, mb), (ls, lh, lb) = self.both(method, path, body, raw, headers)
        self.assertEqual((ms, mb), (ls, lb), (method, path, body))
        for h in compare_headers:
            self.assertEqual(mh.get(h), lh.get(h), (path, h))
        return ms, mh, mb

    # ------------------------------------------------------------------ headers, health, routing
    def test_headers_and_compact_json(self):
        status, headers, raw = self.r.req("GET", "/api/media/proxy/" + "0" * 40)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"key": "0" * 40, "status": "missing"})
        self.assertEqual(headers["x-served-by"], "media-inspector")
        self.assertEqual(headers["x-si-pod"], "pod-a")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertNotIn(b", ", raw)
        for path in ("/healthz", "/readyz", "/internal/status", "/api/media/nope"):
            self.assertEqual(self.r.req("GET", path)[1]["x-served-by"], "media-inspector", path)

    def test_health_ready_and_status(self):
        self.assertEqual(self.r.req("GET", "/healthz")[0], 200)
        self.assertEqual(self.r.req("GET", "/readyz")[0], 200)
        with mock.patch.object(self.store, "ping", side_effect=OSError("db down")):          # readiness ignores the DB
            self.assertEqual(self.r.req("GET", "/readyz")[0], 200)
        with mock.patch("os.access", return_value=False):
            self.assertEqual(self.r.req("GET", "/readyz")[0], 503)
        doc = self.r.j("GET", "/internal/status")[1]
        self.assertEqual((doc["service"], doc["pod"], doc["version"]), ("media-inspector", "pod-a", __version__))
        self.assertRegex(doc["decoder_revision"]["digest"], r"^[0-9a-f]{16}$")
        # cycle 24: the thread count in cache keys is fixed (KEY_THREADS), not the CPU-derived DECODE_THREADS
        self.assertEqual(doc["decoder_revision"]["decode_threads"], getattr(media, "KEY_THREADS", media.DECODE_THREADS))

    def test_readyz_needs_readable_roots_and_writable_frames(self):
        r2 = Replica(self.tmp, self.store, "pod-b", roots=[str(self.tmp / "nonexistent")], cache=self.tmp / "c2")
        try:
            self.assertEqual(r2.req("GET", "/readyz")[0], 503)
        finally:
            r2.stop()

    def test_unknown_paths_match_legacy(self):
        for path in ("/api/media/nope", "/api/media/proxy", "/media/proxy/abc", "/media/proxy/abc.txt"):
            self.assertEqual(self.r.req("GET", path)[0], 404, path)
            self.assertEqual(self.legacy.req("GET", path)[0], 404, path)
        self.assert_same("POST", "/api/media/info", {})
        self.assert_same("POST", "/api/nope", {})
        self.assertEqual(self.r.req("HEAD", "/api/media/nope")[0], 404)

    # ------------------------------------------------------------------ errors: identical to the monolith
    def test_get_error_parity(self):
        p, out, gone, d = str(self.junk), str(self.tmp / "elsewhere" / "secret.ts"), str(self.media / "gone.ts"), str(self.media)
        paths = ["/api/media/info", "/api/media/info?path=", f"/api/media/info?path={out}", f"/api/media/info?path={gone}",
                 f"/api/media/info?path={d}", "/api/media/index", f"/api/media/index?path={out}",
                 f"/api/media/index?path={p}&stream=x", "/api/media/frame", f"/api/media/frame?path={gone}",
                 f"/api/media/frame?path={p}&stream=x&n=0", "/api/media/metrics", f"/api/media/metrics?a={p}",
                 f"/api/media/metrics?a={p}&b={out}", "/api/media/proxy/xyz", "/api/media/proxy/" + "0" * 40,
                 "/api/media/proxy/" + "G" * 40, "/media/proxy/" + "0" * 40 + ".mp4", "/media/proxy/xyz.mp4"]
        for path in paths:
            self.assert_same("GET", path)

    def test_info_error_on_non_media_file_matches_legacy(self):
        ms, _, body = self.assert_same("GET", f"/api/media/info?path={self.junk}")
        self.assertEqual(ms, 400)

    def test_post_error_parity(self):
        p, out = str(self.junk), str(self.tmp / "elsewhere" / "secret.ts")
        bodies = [{}, {"path": ""}, {"path": out}, {"path": p, "width": 720}, {"path": p, "width": "x"},
                  {"path": p, "width": None}, {"path": p, "stream": "x"}, {"path": p, "deint": "foo"},
                  {"path": p, "deinterlace": "foo"}, {"path": p, "parity": "foo"}, {"path": p, "width": 1280, "stream": None}]
        with mock.patch.object(media, "threading", NoThread):
            for body in bodies:
                self.assert_same("POST", "/api/media/proxy", body)
        self.assert_same("POST", "/api/media/proxy", raw="{nope")

    def test_oversized_body(self):
        for server in (self.r, self.legacy):
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
            conn.putrequest("POST", "/api/media/proxy")
            conn.putheader("Content-Length", str((1 << 20) + 1))
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual((resp.status, json.loads(resp.read())), (400, {"error": "request body too large"}))
            conn.close()

    def test_expect_100_continue_with_an_oversized_body(self):
        """curl sends `Expect: 100-continue` for bodies > 1 MiB; http.server then calls end_headers() before send_response()
        (cycle 4 tester finding: AttributeError `_sent`, connection dropped). Legacy answers 100 then the 400."""
        import socket
        for server in (self.r, self.legacy):
            with socket.create_connection(("127.0.0.1", server.port), timeout=10) as s:
                s.sendall(b"POST /api/media/proxy HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\n"
                          b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % ((1 << 20) + 1))
                s.settimeout(10)
                data = b""
                while b"request body too large" not in data:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            self.assertTrue(data.startswith(b"HTTP/1.1 100"), data[:60])
            self.assertIn(b"HTTP/1.1 400", data)
            self.assertIn(b'{"error":"request body too large"}', data)

    def test_post_body_that_is_not_an_object_is_400(self):
        self.assertEqual(self.r.j("POST", "/api/media/proxy", [1, 2])[0], 400)

    # ------------------------------------------------------------------ proxy queue flow
    def test_proxy_queue_then_complete(self):
        media_file = self.media / "m.ts"
        media_file.write_bytes(b"m" * 900)
        status, doc, _ = self.r.j("POST", "/api/media/proxy", {"path": str(media_file), "width": 960, "deint": "bwdif"})
        key = doc["key"]
        self.assertEqual((status, doc), (202, {"key": key, "status": "running", "progress": 0.0}))
        self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(media_file), "width": 960, "deint": "bwdif"})[1], doc)
        self.assertEqual(self.r.j("GET", f"/api/media/proxy/{key}")[1], doc)                    # queued shows as running 0.0
        job = self.store.claim("worker-1")
        self.assertEqual(job["params"], {"path": str(media_file), "stream": 0, "deint": "bwdif", "parity": "auto", "width": 960})
        self.store.heartbeat(key, "worker-1", 0.4)
        self.assertEqual(self.r.j("GET", f"/api/media/proxy/{key}")[1], {"key": key, "status": "running", "progress": 0.4})
        self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(media_file), "width": 960, "deint": "bwdif"})[1]["progress"], 0.4)
        # the worker publishes: meta, then the MP4, then the row
        proxy = self.r.cache / "proxy"
        meta = {"source_first_frame": 0.5, "source_picture_count": 50, "proxy_video_start": 0.0, "copied": False,
                "preview_width": 960, "created": 1.0}
        (proxy / f"{key}.json").write_text(json.dumps(meta))
        (proxy / f"{key}.mp4").write_bytes(bytes(range(256)) * 4)
        self.store.finish(key, "worker-1", "complete", {"key": key, "status": "complete", "progress": 1.0, **meta})
        want = {"key": key, "status": "complete", "progress": 1.0, **meta}
        self.assertEqual(self.r.j("GET", f"/api/media/proxy/{key}")[1], want)
        self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(media_file), "width": 960, "deint": "bwdif"})[:2], (202, want))
        self.assertIsNone(self.store.claim("worker-2"))                                         # complete: no new job
        # the file is purged: the complete row is `missing`, a new POST queues again
        (proxy / f"{key}.mp4").unlink()
        self.assertEqual(self.r.j("GET", f"/api/media/proxy/{key}")[1], {"key": key, "status": "missing"})
        self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(media_file), "width": 960, "deint": "bwdif"})[1]["status"], "running")
        self.assertEqual(self.store.status_of(key), "queued")

    def test_failed_proxy_is_visible_and_can_be_retried(self):
        media_file = self.media / "f.ts"
        media_file.write_bytes(b"f" * 900)
        key = self.r.j("POST", "/api/media/proxy", {"path": str(media_file)})[1]["key"]
        self.store.claim("w")
        self.store.finish(key, "w", "failed", {"key": key, "status": "failed", "progress": 0.1, "error": "boom"})
        self.assertEqual(self.r.j("GET", f"/api/media/proxy/{key}")[1], {"key": key, "status": "failed", "progress": 0.1, "error": "boom"})
        self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(media_file)})[1],
                         {"key": key, "status": "running", "progress": 0.0})
        self.assertEqual(self.store.status_of(key), "queued")

    def test_db_error_is_503_only_on_the_proxy_calls(self):
        import psycopg
        media_file = self.media / "d.ts"
        media_file.write_bytes(b"d" * 900)
        with mock.patch.object(self.store, "get_doc", side_effect=psycopg.OperationalError("down")):
            self.assertEqual(self.r.j("GET", "/api/media/proxy/" + "1" * 40)[:2], (503, {"error": "database unavailable"}))
            self.assertEqual(self.r.req("GET", "/readyz")[0], 200)
            self.assertEqual(self.r.req("GET", "/healthz")[0], 200)
        with mock.patch.object(self.store, "locked", side_effect=psycopg.OperationalError("down")):
            self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(media_file)})[:2],
                             (503, {"error": "database unavailable"}))

    # ------------------------------------------------------------------ Range serving: the monolith's _serve_file
    def test_range_requests_match_legacy(self):
        key = "a" * 40
        data = bytes(range(256)) * 8
        for cache in (self.r.cache, self.tmp / "legacy-cache"):
            (cache / "proxy").mkdir(parents=True, exist_ok=True)
            (cache / "proxy" / f"{key}.mp4").write_bytes(data)
        size = len(data)
        cases = [None, "bytes=0-99", "bytes=100-", "bytes=-100", f"bytes={size}-", "bytes=5-2", "bytes=0-", "bytes=-0", "junk"]
        for rng in cases:
            h = {"Range": rng} if rng else {}
            (ms, mh, mb), (ls, lh, lb) = self.both("GET", f"/media/proxy/{key}.mp4", headers=h)
            self.assertEqual((ms, mb), (ls, lb), rng)
            for name in ("content-range", "content-length", "accept-ranges", "content-type", "cache-control"):
                self.assertEqual(mh.get(name), lh.get(name), (rng, name))
        ms, mh, mb = self.r.req("GET", f"/media/proxy/{key}.mp4", headers={"Range": "bytes=0-99"})
        self.assertEqual((ms, mh["content-range"], mb), (206, f"bytes 0-99/{size}", data[:100]))
        ms, mh, _ = self.r.req("GET", f"/media/proxy/{key}.mp4", headers={"Range": f"bytes={size}-"})
        self.assertEqual((ms, mh["content-range"]), (416, f"bytes */{size}"))
        ms, mh, mb = self.r.req("HEAD", f"/media/proxy/{key}.mp4")
        self.assertEqual((ms, mh["accept-ranges"], mb), (200, "bytes", b""))
        missing = ({"error": "playback proxy not found; request it again", "missing": True}    # cycle 24 (monolith too)
                   if hasattr(media.ProxyManager, "open") else {"error": "not ready"})
        self.assertEqual(self.r.j("GET", "/media/proxy/" + "b" * 40 + ".mp4")[:2], (404, missing))

    # ------------------------------------------------------------------ real media (ffmpeg)
    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not available")
    def test_info_index_frame_metrics_match_legacy(self):
        video = make_video(self.media / "v.ts")
        p = str(video)
        info = self.assert_same("GET", f"/api/media/info?path={p}")
        self.assertEqual(info[0], 200)
        idx = self.assert_same("GET", f"/api/media/index?path={p}&stream=0")
        index = json.loads(idx[2])
        self.assertEqual(index["count"], 50)
        self.assertNotIn("seek", index)
        for n in (0, 1, 9, 10, 49):
            for fmt in ("png", "jpg"):
                q = f"/api/media/frame?path={p}&stream=0&n={n}&fmt={fmt}&index={index['version']}"
                (ms, mh, mb), (ls, lh, lb) = self.both("GET", q)
                self.assertEqual((ms, mb), (ls, lb), q)                                       # identical bytes
                self.assertEqual(mh["content-type"], "image/jpeg" if fmt == "jpg" else "image/png")
                self.assertEqual(mh["cache-control"], "private, max-age=3600")
                # cached and decode_window (cycle 21: "session" when a sequential decoder session served it) describe how the
                # picture was produced; both sides share the process-wide session pool of streamscope.media, so they may differ.
                volatile = ("cached", "decode_window")
                mine, theirs = json.loads(mh["x-frame-info"]), json.loads(lh["x-frame-info"])
                self.assertEqual({k: v for k, v in mine.items() if k not in volatile},
                                 {k: v for k, v in theirs.items() if k not in volatile}, q)
        # second hit is cached (first pass above already filled it for this service)
        q = f"/api/media/frame?path={p}&stream=0&n=5&fmt=png"
        self.assertTrue(json.loads(self.r.req("GET", q)[1]["x-frame-info"])["cached"])
        for q in (f"/api/media/frame?path={p}&stream=0&n=50", f"/api/media/frame?path={p}&stream=0&n=-1",
                  f"/api/media/frame?path={p}&stream=0&n=3&index=999", f"/api/media/frame?path={p}&stream=0&n=3&deint=foo",
                  f"/api/media/frame?path={p}&stream=0&n=3&parity=foo", f"/api/media/frame?path={p}&stream=1&n=0",
                  f"/api/media/index?path={p}&stream=1", f"/api/media/frame?path={p}&stream=0"):
            self.assert_same("GET", q)
        m = self.assert_same("GET", f"/api/media/metrics?a={p}&as=0&an=3&b={p}&bs=0&bn=6")
        self.assertEqual(m[0], 200)
        self.assertEqual(set(json.loads(m[2])), {"psnr", "ssim"})
        counters = self.r.j("GET", "/internal/status")[1]["affinity"]
        self.assertGreater(counters["frame_local_hit"], 0)
        self.assertGreater(counters["frame_local_miss"], 0)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not available")
    def test_head_on_a_frame(self):
        p = str(make_video(self.media / "h.ts", seconds=1, audio=False))
        status, headers, body = self.r.req("HEAD", f"/api/media/frame?path={p}&stream=0&n=2")
        self.assertEqual((status, body), (200, b""))
        self.assertGreater(int(headers["content-length"]), 0)


for _kind in store_kinds():
    globals()[f"Api_{_kind}"] = type(f"Api_{_kind}", (ApiBase, unittest.TestCase), {"kind": _kind})
