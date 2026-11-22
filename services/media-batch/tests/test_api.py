"""HTTP layer + Service: shapes, status codes and error texts of app.py's media and audio routes."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from media_batch.adapters import Service, audio_key
from media_batch.api import make_handler
from media_batch.config import Config

from .helpers import make_store, store_kinds

OUTSIDE = "path is outside the configured media directories"
ALIGN_RESULT = {"offset_frames": 25, "offset_seconds": 1.0, "reliable": True}


class ApiBase:
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-api-")).resolve()
        for d in ("captures", "uploads", "cache", "elsewhere"):
            (self.tmp / d).mkdir()
        self.cap, self.up = self.tmp / "captures" / "cap.ts", self.tmp / "uploads" / "up.ts"
        self.cap2 = self.tmp / "captures" / "cap2.ts"
        for f in (self.cap, self.up, self.cap2):
            f.write_bytes(b"x" * 500 + f.name.encode())
        (self.tmp / "elsewhere" / "secret.ts").write_bytes(b"s")
        self.cache = self.tmp / "cache"
        self.store = make_store(self.kind)
        self.cfg = Config.from_env({"MB_DB_URL": "x", "MB_CACHE_DIR": str(self.cache),
                                    "MB_MEDIA_ROOTS": json.dumps([str(self.tmp / "captures"), str(self.tmp / "uploads")])})
        self.service = Service(self.cfg.media_roots, self.cache, self.store, self.cfg.queue_limit)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.service, self.store, self.cfg))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def req(self, method, path, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        h = {"Content-Type": "application/json"} if data else {}
        h.update(headers or {})
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        payload = resp.read()
        out = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, out, payload

    def j(self, method, path, body=None):
        status, headers, payload = self.req(method, path, body)
        return status, json.loads(payload), headers

    def align_body(self, **extra):
        return {"a": str(self.cap), "b": str(self.up), **extra}

    # fake worker -------------------------------------------------------------------------------------------
    def work(self, tasks, result=None, artifacts=()):
        """Claim the oldest queued job of these tasks, publish like the worker does, complete it."""
        job = self.store.claim("pod-x", tasks)
        key = job["key"]
        if job["task"] == "audio":
            d = self.cache / "audio"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{key}.json").write_text(json.dumps(result or {"streams": []}))
        else:
            root = self.cache / "media-jobs"
            root.mkdir(parents=True, exist_ok=True)
            if artifacts:
                (root / "artifacts" / key).mkdir(parents=True)
                for name, data in artifacts:
                    (root / "artifacts" / key / name).write_bytes(data)
            res = result or ALIGN_RESULT
            res = {**res, "artifacts": [{"file": n, "bytes": len(d)} for n, d in artifacts]} if artifacts else res
            (root / f"{key}.json").write_text(json.dumps(res))
        self.assertTrue(self.store.complete(key, "pod-x"))
        return key

    # ------------------------------------------------------------------ headers, health, routing
    def test_headers_and_compact_json(self):
        status, headers, raw = self.req("POST", "/api/media/captions", {"path": str(self.cap)})
        self.assertEqual(status, 202)
        self.assertEqual(headers["x-served-by"], "media-batch")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertNotIn(b", ", raw)
        self.assertNotIn(b'": ', raw)
        for path in ("/healthz", "/api/audio?path=" + str(self.cap), "/api/media/jobs/xyz"):
            self.assertEqual(self.req("GET", path)[1]["x-served-by"], "media-batch", path)

    def test_health_and_ready(self):
        self.assertEqual(self.req("GET", "/healthz")[0], 200)
        self.assertEqual(self.req("GET", "/readyz")[0], 200)
        with mock.patch.object(self.store, "ping", side_effect=OSError("db down")):
            self.assertEqual(self.req("GET", "/readyz")[0], 503)
            self.assertEqual(self.req("GET", "/healthz")[0], 200)       # liveness does not depend on the DB
        with mock.patch("os.access", return_value=False):
            self.assertEqual(self.req("GET", "/readyz")[0], 503)

    def test_unknown_paths(self):
        self.assertEqual(self.j("POST", "/api/nope", {})[:2], (404, {"error": "not found"}))
        self.assertEqual(self.j("POST", "/api/media/jobs/abc", {})[:2], (404, {"error": "not found"}))
        self.assertEqual(self.req("GET", "/api/media/nope")[0], 404)
        self.assertEqual(self.req("GET", "/api/media/captions")[0], 404)
        self.assertEqual(self.req("HEAD", "/api/media/nope")[0], 404)

    def test_db_error_is_503_not_traceback(self):
        import psycopg
        with mock.patch.object(self.store, "get_doc", side_effect=psycopg.OperationalError("down")):
            status, doc, _ = self.j("GET", "/api/media/jobs/" + "a" * 64)
        self.assertEqual((status, doc), (503, {"error": "database unavailable"}))

    # ------------------------------------------------------------------ validation (verbatim texts of app.py)
    def test_align_validation(self):
        big = self.align_body
        cases = [({}, "path is required"),
                 ({"a": str(self.cap)}, "path is required"),
                 ({"a": "/etc/passwd", "b": str(self.up)}, OUTSIDE),
                 ({"a": str(self.tmp / "elsewhere" / "secret.ts"), "b": str(self.up)}, OUTSIDE),
                 ({"a": str(self.tmp / "captures" / "gone.ts"), "b": str(self.up)}, "file does not exist"),
                 ({"a": str(self.tmp / "captures"), "b": str(self.up)}, "file does not exist"),
                 (big(search_s=0), "Alignment search must be between 1 and 120 seconds"),
                 (big(search_s=121), "Alignment search must be between 1 and 120 seconds"),
                 (big(search_s="nan"), "Alignment search must be between 1 and 120 seconds"),
                 (big(search_s="x"), "could not convert string to float: 'x'"),
                 (big(**{"as": "x"}), "invalid literal for int() with base 10: 'x'"),
                 (big(bs=None), "int() argument must be a string, a bytes-like object or a real number, not 'NoneType'")]
        for body, text in cases:
            status, doc, _ = self.j("POST", "/api/media/align", body)
            self.assertEqual(status, 400, body)
            self.assertTrue(doc["error"].startswith(text.split(",")[0]), (body, doc))
        self.assertEqual(self.j("POST", "/api/media/align", {"search_s": 0})[1]["error"],
                         "Alignment search must be between 1 and 120 seconds")     # search is checked before the paths
        self.assertEqual(self.store.get_doc("0" * 64), None)

    def test_captions_validation(self):
        for body, text in (({}, "path is required"), ({"path": ""}, "path is required"),
                           ({"path": "/etc/passwd"}, OUTSIDE), ({"path": str(self.tmp / "captures" / "no.ts")}, "file does not exist")):
            self.assertEqual(self.j("POST", "/api/media/captions", body)[:2], (400, {"error": text}), body)

    def test_malformed_and_oversized_bodies(self):
        self.assertEqual(self.req("POST", "/api/media/captions", raw="{nope")[0], 400)
        self.assertEqual(self.j("POST", "/api/media/captions", [1, 2])[0], 400)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/media/align")
        conn.putheader("Content-Length", str((1 << 20) + 1))
        conn.endheaders()
        resp = conn.getresponse()
        self.assertEqual((resp.status, json.loads(resp.read())), (400, {"error": "request body too large"}))

    # ------------------------------------------------------------------ align / captions flow
    def test_align_queue_then_complete_then_cache_hit(self):
        status, doc, _ = self.j("POST", "/api/media/align", self.align_body())
        key = doc["key"]
        self.assertEqual((status, doc), (202, {"key": key, "task": "align", "status": "queued", "progress": 0}))
        self.assertRegex(key, r"^[a-f0-9]{64}$")
        self.assertEqual(self.j("POST", "/api/media/align", self.align_body())[1], doc)       # in flight: same doc
        self.assertEqual(self.j("GET", f"/api/media/jobs/{key}")[1], doc)
        claimed = self.store.claim("pod-x", ("align", "captions"))
        self.assertEqual(claimed["params"], {"a": str(self.cap), "b": str(self.up), "as": 0, "bs": 0, "search_s": 60.0,
                                             "allow_rate_conversion": False, "anchors": [], "method": "framealign-v2",
                                             "cache_dir": str(self.cache)})
        self.store.heartbeat(key, "pod-x", 0.5)
        self.assertEqual(self.j("GET", f"/api/media/jobs/{key}")[1], {**doc, "status": "running", "progress": 0.5})
        self.assertEqual(self.j("POST", "/api/media/align", self.align_body())[1]["status"], "running")
        # worker publishes the result file, then the row
        (self.cache / "media-jobs").mkdir(parents=True, exist_ok=True)
        (self.cache / "media-jobs" / f"{key}.json").write_text(json.dumps(ALIGN_RESULT))
        self.store.complete(key, "pod-x")
        want = {"key": key, "task": "align", "status": "complete", "progress": 1, "result": ALIGN_RESULT}
        self.assertEqual(self.j("GET", f"/api/media/jobs/{key}")[1], want)
        self.assertEqual(self.j("POST", "/api/media/align", self.align_body())[:2],
                         (202, {"key": key, "status": "complete", "progress": 1, "result": ALIGN_RESULT}))   # cache hit

    def test_complete_row_without_its_file_is_not_found_and_reruns(self):
        key = self.j("POST", "/api/media/captions", {"path": str(self.cap)})[1]["key"]
        self.store.claim("p", ("captions",))
        self.store.complete(key, "p")                                   # file never written
        self.assertEqual(self.j("GET", f"/api/media/jobs/{key}")[:2], (400, {"error": "media job not found"}))
        self.assertEqual(self.j("POST", "/api/media/captions", {"path": str(self.cap)})[1]["status"], "queued")

    def test_cache_file_alone_serves_status(self):
        key = "ab" * 32
        (self.cache / "media-jobs").mkdir(parents=True)
        (self.cache / "media-jobs" / f"{key}.json").write_text('{"x":1}')
        self.assertEqual(self.j("GET", f"/api/media/jobs/{key}")[1],
                         {"key": key, "status": "complete", "progress": 1, "result": {"x": 1}})

    def test_failed_job_reports_error_and_can_be_requeued(self):
        key = self.j("POST", "/api/media/captions", {"path": str(self.cap)})[1]["key"]
        self.store.claim("p", ("captions",))
        self.store.fail(key, "p", "ccextractor exploded")
        status, doc, _ = self.j("GET", f"/api/media/jobs/{key}")
        self.assertEqual((status, doc["status"], doc["error"]), (200, "failed", "ccextractor exploded"))
        self.assertEqual(self.j("POST", "/api/media/captions", {"path": str(self.cap)})[1]["status"], "queued")
        self.assertNotIn("error", self.j("GET", f"/api/media/jobs/{key}")[1])

    def test_queue_full_counts_queued_and_running_media_jobs(self):
        docs = [self.j("POST", "/api/media/align", self.align_body(search_s=30 + i / 10))[1] for i in range(4)]
        self.assertEqual({d["status"] for d in docs}, {"queued"})
        status, doc, _ = self.j("POST", "/api/media/align", self.align_body(search_s=30.4))
        self.assertEqual((status, doc), (400, {"error": "Media analysis queue is full; wait for an existing job"}))
        self.assertEqual(self.j("POST", "/api/media/align", self.align_body(search_s=30.0))[1], docs[0])   # active: its doc
        self.assertEqual(self.j("POST", "/api/media/captions", {"path": str(self.cap)})[0], 400)         # captions share the limit
        self.store.claim("p", ("align",))
        self.assertEqual(self.j("POST", "/api/media/align", self.align_body(search_s=30.4))[0], 400)     # running still counts
        self.store.complete(docs[0]["key"], "p")
        self.assertEqual(self.j("POST", "/api/media/align", self.align_body(search_s=30.4))[0], 202)

    def test_audio_jobs_do_not_count_against_the_media_limit(self):
        for i in range(4):
            self.j("POST", "/api/audio", {"path": str(self.cap)})
            (self.tmp / "captures" / "cap.ts").write_bytes(b"y" * (i + 600))      # new revision => new audio key
        self.assertEqual(self.j("POST", "/api/media/captions", {"path": str(self.up)})[0], 202)

    def test_job_status_errors(self):
        for path, text in (("/api/media/jobs/xyz", "invalid media job"), ("/api/media/jobs/" + "0" * 64, "media job not found"),
                           ("/api/media/jobs/" + "A" * 64, "invalid media job"), ("/api/media/jobs/" + "0" * 40, "invalid media job"),
                           ("/api/media/jobs/", "invalid media job")):
            self.assertEqual(self.j("GET", path)[:2], (400, {"error": text}), path)

    # ------------------------------------------------------------------ caption exports
    def test_caption_artifacts(self):
        key = self.j("POST", "/api/media/captions", {"path": str(self.cap)})[1]["key"]
        files = [("captions.zip", bytes(range(256)) * 4), ("report.json", b'{"a":1}')]
        self.work(("captions",), {"warnings": []}, files)
        status, headers, body = self.req("GET", f"/api/media/captions/{key}/captions.zip")
        self.assertEqual((status, body), (200, files[0][1]))
        self.assertEqual(headers["content-type"], "application/octet-stream")
        self.assertEqual(headers["content-disposition"], "attachment; filename*=UTF-8''captions.zip")
        self.assertEqual(headers["cache-control"], "private, max-age=3600")
        self.assertEqual(headers["accept-ranges"], "bytes")
        self.assertEqual(headers["x-served-by"], "media-batch")
        status, headers, body = self.req("GET", f"/api/media/captions/{key}/captions.zip", headers={"Range": "bytes=0-9"})
        self.assertEqual((status, body, headers["content-range"]), (206, files[0][1][:10], "bytes 0-9/1024"))
        status, _, body = self.req("GET", f"/api/media/captions/{key}/captions.zip", headers={"Range": "bytes=-5"})
        self.assertEqual((status, body), (206, files[0][1][-5:]))
        self.assertEqual(self.req("GET", f"/api/media/captions/{key}/captions.zip", headers={"Range": "bytes=5000-"})[0], 416)
        status, headers, body = self.req("HEAD", f"/api/media/captions/{key}/report.json")
        self.assertEqual((status, body, headers["content-length"]), (200, b"", "7"))

    def test_caption_artifact_errors(self):
        key = self.j("POST", "/api/media/captions", {"path": str(self.cap)})[1]["key"]
        self.work(("captions",), {"warnings": []}, [("report.json", b"{}"), ("gone.txt", b"x")])
        (self.cache / "media-jobs" / "artifacts" / key / "gone.txt").unlink()
        g = lambda p: self.j("GET", p)[:2]
        self.assertEqual(g("/api/media/captions/a/b/c"), (400, {"error": "invalid caption export path"}))
        self.assertEqual(g(f"/api/media/captions/{key}"), (400, {"error": "invalid caption export path"}))
        self.assertEqual(g(f"/api/media/captions/{'0' * 64}/x"), (400, {"error": "media job not found"}))
        self.assertEqual(g("/api/media/captions/xyz/x"), (400, {"error": "invalid media job"}))
        self.assertEqual(g(f"/api/media/captions/{key}/other.txt"), (400, {"error": "caption export not found"}))
        self.assertEqual(g(f"/api/media/captions/{key}/..%2Freport.json"), (400, {"error": "caption export not found"}))
        self.assertEqual(g(f"/api/media/captions/{key}/gone.txt"), (404, {"error": "not ready"}))

    # ------------------------------------------------------------------ audio
    def audio_k(self, path=None):
        return audio_key((path or self.cap).resolve())

    def test_audio_missing_validation_and_keys(self):
        key = self.audio_k()
        self.assertEqual(self.j("GET", f"/api/audio?path={self.cap}")[:2], (200, {"status": "missing", "key": key}))
        for q, text in (("", OUTSIDE), ("?path=", OUTSIDE), ("?path=/etc/passwd", OUTSIDE),
                        (f"?path={self.tmp}/captures/gone.ts", "file does not exist")):
            self.assertEqual(self.j("GET", "/api/audio" + q)[:2], (400, {"error": text}), q)
        self.assertEqual(self.j("POST", "/api/audio", {})[:2], (400, {"error": OUTSIDE}))
        self.assertEqual(self.j("POST", "/api/audio", {"path": "/etc/passwd"})[:2], (400, {"error": OUTSIDE}))

    def test_audio_lifecycle(self):
        key = self.audio_k()
        status, doc, _ = self.j("POST", "/api/audio", {"path": str(self.cap)})
        self.assertEqual((status, doc), (202, {"status": "running", "progress": 0.0, "key": key}))
        # claimed or not, the document says "running" (legacy never exposes queued for audio)
        self.assertEqual(self.j("GET", f"/api/audio?path={self.cap}")[1], doc)
        self.store.claim("p", ("audio",))
        self.store.heartbeat(key, "p", 0.25)
        self.assertEqual(self.j("GET", f"/api/audio?path={self.cap}")[1], {"status": "running", "progress": 0.25, "key": key})
        self.assertEqual(self.j("POST", "/api/audio", {"path": str(self.cap)})[1]["progress"], 0.25)        # running: as-is
        self.assertEqual(self.j("POST", "/api/audio", {"path": str(self.cap), "force": True})[1]["progress"], 0.25)  # even with force
        (self.cache / "audio").mkdir(parents=True)
        (self.cache / "audio" / f"{key}.json").write_text(json.dumps({"streams": [1]}))
        self.store.complete(key, "p")
        self.assertEqual(self.j("GET", f"/api/audio?path={self.cap}")[1], {"status": "complete", "key": key, "result": {"streams": [1]}})
        self.assertEqual(self.j("POST", "/api/audio", {"path": str(self.cap)})[:2],
                         (202, {"status": "complete", "key": key, "result": {"streams": [1]}}))
        # force: cache deleted, job re-queued
        status, doc, _ = self.j("POST", "/api/audio", {"path": str(self.cap), "force": 1})
        self.assertEqual((status, doc), (202, {"status": "running", "progress": 0.0, "key": key}))
        self.assertFalse((self.cache / "audio" / f"{key}.json").exists())

    def test_audio_failure_is_visible_and_retryable(self):
        key = self.audio_k()
        self.j("POST", "/api/audio", {"path": str(self.cap)})
        self.store.claim("p", ("audio",))
        self.store.fail(key, "p", "no audio stream")
        status, doc, _ = self.j("GET", f"/api/audio?path={self.cap}")
        self.assertEqual((status, doc), (200, {"status": "failed", "progress": 0.0, "key": key, "error": "no audio stream"}))
        self.assertEqual(self.j("POST", "/api/audio", {"path": str(self.cap)})[1]["status"], "running")
        self.assertEqual(self.store.status_of(key), "queued")

    def test_audio_key_changes_with_the_file(self):
        before = self.j("GET", f"/api/audio?path={self.cap}")[1]["key"]
        self.cap.write_bytes(b"new content")
        self.assertNotEqual(self.j("GET", f"/api/audio?path={self.cap}")[1]["key"], before)

    def test_audio_and_media_workers_claim_only_their_own_tasks(self):
        self.j("POST", "/api/audio", {"path": str(self.cap)})
        self.assertIsNone(self.store.claim("p", ("align", "captions")))
        self.assertEqual(self.store.claim("p", ("audio",))["task"], "audio")


for _kind in store_kinds():
    globals()[f"Api_{_kind}"] = type(f"Api_{_kind}", (ApiBase, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
