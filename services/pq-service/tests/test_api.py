"""HTTP layer + Catalog: shapes, status codes and error texts, with parity checks against the real PqJobs."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from streamscope.pq_jobs import CSV_COLUMNS, PqJobs

from pq_service.adapters import Catalog
from pq_service.api import make_handler
from pq_service.config import Config
from pq_service.store import QUEUE_FULL

from .fakes import RESULT, fake_probe
from .helpers import job_doc, make_store, store_kinds


EXCLUDE_RECT = {"x": 100, "y": 200, "w": 120, "h": 40}


class ApiBase:
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-api-")).resolve()
        for d in ("references", "outputs", "captures", "uploads", "cache", "results"):
            (self.tmp / d).mkdir()
        self.ref = self.tmp / "references" / "ref.mov"
        self.out = self.tmp / "outputs" / "out.ts"
        self.out2 = self.tmp / "outputs" / "out2.ts"
        for f in (self.ref, self.out, self.out2):
            f.write_bytes(b"x" * 100)
        (self.tmp / "references" / "notes.txt").write_text("no")
        (self.tmp / "cache" / "hidden.mov").write_bytes(b"x")
        self.roots = [("PQ references", self.tmp / "references"), ("PQ outputs", self.tmp / "outputs"),
                      ("Captures", self.tmp / "captures"), ("Uploads", self.tmp / "uploads")]
        self.store = make_store(self.kind)
        self.cfg = Config.from_env({"PQ_DB_URL": "x", "PQ_RESULTS_DIR": str(self.tmp / "results")})
        self.catalog = Catalog(self.roots, self.tmp / "cache", self.store, self.tmp / "results")
        self.patch = mock.patch("streamscope.pq_jobs.probe", fake_probe)
        self.patch.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.catalog, self.store, self.cfg))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.patch.stop()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def req(self, method, path, body=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        resp = conn.getresponse()
        payload = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, headers, payload

    def j(self, method, path, body=None):
        status, headers, payload = self.req(method, path, body)
        return status, json.loads(payload), headers

    def post_jobs(self, outputs=None, **extra):
        body = {"reference": {"path": str(self.ref)},
                "outputs": outputs if outputs is not None else [{"path": str(self.out)}]}
        body.update(extra)
        return self.j("POST", "/api/pq/jobs", body)

    # ------------------------------------------------------------------ tests
    def test_files_shape_and_roots(self):
        status, doc, headers = self.j("GET", "/api/pq/files")
        self.assertEqual(status, 200)
        self.assertEqual(list(doc), ["roots", "files", "models", "max_seconds", "max_outputs"])
        self.assertEqual([r["label"] for r in doc["roots"]], ["PQ references", "PQ outputs", "Captures", "Uploads"])
        self.assertEqual(sorted(f["name"] for f in doc["files"]), ["out.ts", "out2.ts", "ref.mov"])
        self.assertEqual(set(doc["models"]), {"hd", "4k", "phone"})
        self.assertEqual((doc["max_seconds"], doc["max_outputs"]), (3600, 12))
        self.assertEqual(headers["x-served-by"], "pq-service")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["content-type"], "application/json")

    def test_files_identical_to_legacy_pqjobs(self):
        legacy_cache = Path(tempfile.mkdtemp())
        legacy = PqJobs(legacy_cache, dict(self.roots) | {}, None)
        legacy.cache_dir = (self.tmp / "cache").resolve()
        try:
            self.assertEqual(self.j("GET", "/api/pq/files")[1], json.loads(json.dumps(legacy.files())))
        finally:
            legacy.stop()

    def test_compact_json(self):
        _, _, raw = self.req("GET", "/api/pq/files")
        self.assertNotIn(b", ", raw)
        self.assertNotIn(b'": ', raw)

    def test_probe(self):
        status, doc, _ = self.j("GET", f"/api/pq/probe?path={self.ref}")
        self.assertEqual((status, doc["name"], doc["streams"][0]["width"]), (200, "ref.mov", 480))
        for q, text in (("", "choose a file"),
                        ("?path=/etc/passwd", "the file is outside the picture-quality, capture and upload folders"),
                        (f"?path={self.tmp}/cache/hidden.mov",
                         "the file is outside the picture-quality, capture and upload folders"),
                        (f"?path={self.tmp}/references/notes.txt", "notes.txt is not a supported video file")):
            status, doc, _ = self.j("GET", "/api/pq/probe" + q)
            self.assertEqual((status, doc), (400, {"error": text}), q)

    def test_submit_list_get(self):
        status, docs, _ = self.post_jobs([{"path": str(self.out)}, {"path": str(self.out2), "scan": "tff"}],
                                         model="phone", extended=True, max_duration_s=60, manual_offset_s=1.5)
        self.assertEqual(status, 202)
        self.assertEqual(len(docs), 2)
        d = docs[1]
        self.assertEqual((d["status"], d["progress"], d["model"], d["extended"], d["max_duration_s"],
                          d["manual_offset_s"]), ("queued", 0.0, "phone", True, 60, 1.5))
        self.assertEqual(d["output"], {"path": str(self.out2), "name": "out2.ts", "stream": 0, "scan": "tff"})
        self.assertEqual(d["reference"]["name"], "ref.mov")
        self.assertRegex(d["id"], r"^[0-9]{10}-[0-9a-f]{8}$")
        status, listed, _ = self.j("GET", "/api/pq/jobs")
        self.assertEqual({x["id"] for x in listed}, {x["id"] for x in docs})
        self.assertEqual(listed, sorted(listed, key=lambda x: x["created"], reverse=True))
        status, one, _ = self.j("GET", f"/api/pq/jobs/{docs[0]['id']}")
        self.assertEqual((status, one), (200, docs[0]))

    def _finish(self, i, fps, model="hd", extended=False):
        doc = job_doc(created=1_700_000_000.0 + i, model=model, extended=extended)
        self.store.insert_jobs([doc])
        claimed = self.store.claim("pod-h")
        claimed.update(status="complete", progress=1.0, finished=1_700_001_000.0 + i,
                       timings={"score_fps": fps, "frames": 100, "model": model, "extended": extended, "threads": 6,
                                "signatures_reference": 10.0, "signatures_output": 6.0, "align": 4.0, "score": 100 / fps,
                                "finalize": 2.0})
        self.assertTrue(self.store.save_from_worker(claimed, "pod-h"))
        return doc["id"]

    def test_eta_hint_additive_and_needs_two_matching_jobs(self):
        queued = job_doc(created=1_800_000_000.0, model="hd", extended=False)
        self.store.insert_jobs([queued])
        self._finish(1, 2.0)
        _, listed, _ = self.j("GET", "/api/pq/jobs")
        self.assertNotIn("eta_hint", [d for d in listed if d["id"] == queued["id"]][0])      # one sample: none
        self._finish(2, 4.0)
        self._finish(3, 4.0, model="4k")
        _, listed, _ = self.j("GET", "/api/pq/jobs")
        by_id = {d["id"]: d for d in listed}
        self.assertEqual(by_id[queued["id"]]["eta_hint"], {"samples": 2, "s_per_frame": 0.375, "pre_s": 20.0, "tail_s": 2.0})
        finished = [d for d in listed if d["status"] == "complete"]
        self.assertTrue(finished and all("eta_hint" not in d for d in finished))            # finished docs unchanged
        # running with frames: seconds = remaining pictures * s_per_frame; `get` carries the same hint
        claimed = self.store.claim("pod-w")
        self.assertEqual(claimed["id"], queued["id"])
        self.store.heartbeat(claimed["id"], "pod-w", 0.5, {"stage": "score", "stage_started": 1.0,
                                                            "frames_done": 40, "frames_total": 100})
        _, one, _ = self.j("GET", f"/api/pq/jobs/{claimed['id']}")
        self.assertEqual(one["eta_hint"], {"samples": 2, "s_per_frame": 0.375, "pre_s": 20.0, "tail_s": 2.0,
                                    "seconds": 59.5})        # 20 + 0.375 * 100 + 2
        self.assertEqual((one["stage"], one["frames_done"], one["frames_total"], one["attempt"]), ("score", 40, 100, 1))

    def test_validation_matches_legacy(self):
        legacy_cache = Path(tempfile.mkdtemp())
        legacy = PqJobs(legacy_cache, dict(self.roots), None)
        legacy.cache_dir = (self.tmp / "cache").resolve()
        ref, out = {"path": str(self.ref)}, {"path": str(self.out)}
        cases = [{}, {"reference": ref}, {"reference": ref, "outputs": []},
                 {"reference": ref, "outputs": [out] * 13}, {"reference": ref, "outputs": [out], "model": "x"},
                 {"reference": ref, "outputs": [out], "max_duration_s": 4},
                 {"reference": ref, "outputs": [out], "max_duration_s": 3601},
                 {"reference": ref, "outputs": [out], "max_duration_s": "9"},
                 {"reference": ref, "outputs": [out], "manual_offset_s": "a"},
                 {"reference": ref, "outputs": [out], "manual_offset_s": 7201},
                 {"reference": ref, "outputs": [out], "extended": 1},
                 {"reference": ref, "outputs": [{"path": str(self.out), "scan": "x"}]},
                 {"reference": ref, "outputs": [{"path": str(self.out), "stream": 99}]},
                 {"reference": {"path": "/etc/passwd"}, "outputs": [out]},
                 {"reference": ref, "outputs": ["nope"]}, {"reference": "nope", "outputs": [out]}]
        try:
            for body in cases:
                with self.assertRaises(Exception) as ctx:
                    legacy.submit(body)
                status, doc, _ = self.j("POST", "/api/pq/jobs", body)
                self.assertEqual((status, doc), (400, {"error": str(ctx.exception)}), body)
        finally:
            legacy.stop()
        self.assertEqual(self.j("GET", "/api/pq/jobs")[1], [])         # nothing was created
        # malformed body / array body
        self.assertEqual(self.req("POST", "/api/pq/jobs", raw="{nope")[0], 400)
        status, doc, _ = self.j("POST", "/api/pq/jobs", [1, 2])
        self.assertEqual(status, 400)

    def test_oversized_body(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/pq/jobs")
        conn.putheader("Content-Length", str((1 << 20) + 1))
        conn.endheaders()
        resp = conn.getresponse()
        self.assertEqual((resp.status, json.loads(resp.read())), (400, {"error": "request body too large"}))

    def test_queue_cap(self):
        for _ in range(3):
            self.assertEqual(self.post_jobs([{"path": str(self.out)}] * 12)[0], 202)
        self.assertEqual(self.post_jobs([{"path": str(self.out)}] * 4)[0], 202)      # 40 active
        status, doc, _ = self.post_jobs()
        self.assertEqual((status, doc), (400, {"error": QUEUE_FULL}))
        self.assertEqual(len(self.j("GET", "/api/pq/jobs")[1]), 40)

    def test_queue_cap_race_is_caught_at_insert(self):
        self.store.insert_jobs([job_doc(created=1_700_000_000.0 + i) for i in range(39)])
        with mock.patch.object(self.store, "active_statuses", return_value={}):   # stale snapshot
            status, doc, _ = self.post_jobs([{"path": str(self.out)}] * 2)
        self.assertEqual((status, doc), (400, {"error": QUEUE_FULL}))
        self.assertEqual(len(self.store.list_docs()), 39)

    def test_not_found_variants(self):
        for path in ("/api/pq/jobs/123", "/api/pq/jobs/0000000000-deadbeef", "/api/pq/jobs/123/csv"):
            self.assertEqual(self.j("GET", path)[:2], (400, {"error": "comparison not found"}), path)
        self.assertEqual(self.req("GET", "/api/pq/nope")[0], 404)
        self.assertEqual(self.req("GET", "/api/pq/jobs/XYZ")[0], 404)
        self.assertEqual(self.j("POST", "/api/pq/nope", {})[:2], (404, {"error": "not found"}))
        self.assertEqual(self.j("DELETE", "/api/pq/nope")[:2], (404, {"error": "not found"}))
        self.assertEqual(self.j("DELETE", "/api/pq/jobs/0000000000-deadbeef")[:2],
                         (400, {"error": "comparison not found"}))

    def complete_job(self):
        doc = job_doc(created=1_700_000_000.0)
        self.store.insert_jobs([doc])
        claimed = self.store.claim("pod-x")
        claimed.update(status="complete", progress=1.0, finished=1.0)
        self.store.save_from_worker(claimed, "pod-x")
        return doc

    def test_result_and_csv(self):
        doc = self.complete_job()
        self.assertNotIn("result", self.j("GET", f"/api/pq/jobs/{doc['id']}")[1])      # file not yet visible
        self.assertEqual(self.j("GET", f"/api/pq/jobs/{doc['id']}/csv")[:2],
                         (400, {"error": "the comparison has no results yet"}))
        (self.tmp / "results" / f"{doc['id']}.result.json").write_text(json.dumps(RESULT))
        status, got, _ = self.j("GET", f"/api/pq/jobs/{doc['id']}")
        self.assertEqual((status, got["result"]["compare"]["frames"]), (200, 3))
        status, headers, body = self.req("GET", f"/api/pq/jobs/{doc['id']}/csv")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(headers["content-disposition"], "attachment; filename*=UTF-8''vmaf-out-vs-ref.csv")
        lines = body.decode().splitlines()
        self.assertEqual(lines[0], ",".join(CSV_COLUMNS[c] for c in CSV_COLUMNS if c in RESULT["frames"]))
        self.assertEqual(len(lines), 4)

    def test_delete_removes_row_and_result(self):
        doc = self.complete_job()
        result = self.tmp / "results" / f"{doc['id']}.result.json"
        result.write_text("{}")
        self.assertEqual(self.j("DELETE", f"/api/pq/jobs/{doc['id']}")[:2], (200, {"deleted": doc["id"]}))
        self.assertFalse(result.exists())
        self.assertEqual(self.j("GET", "/api/pq/jobs")[1], [])

    # ------------------------------------------------------------------ comparison sets (cycle 20 W4)
    def test_sets_submit_append_rename_delete(self):
        meta = {"title": "Master 4K", "role": "reference", "tags": ["UHD"], "settings": [["encoder", "x265"]]}
        status, docs, _ = self.post_jobs([{"path": str(self.out), "meta": {"title": "Enc A"}}, {"path": str(self.out2)}],
                                         reference={"path": str(self.ref), "meta": meta}, batch_name=" Ladder ")
        self.assertEqual(status, 202)
        batch = docs[0]["id"]
        self.assertEqual({(d["batch"], d["batch_name"]) for d in docs}, {(batch, "Ladder")})
        self.assertEqual(docs[0]["reference"]["meta"], meta)
        self.assertEqual(docs[0]["output"]["meta"], {"title": "Enc A"})
        self.assertNotIn("meta", docs[1]["output"])
        status, more, _ = self.post_jobs(batch=batch)
        self.assertEqual((status, more[0]["batch"], more[0]["batch_name"]), (202, batch, "Ladder"))
        self.assertEqual(self.post_jobs(batch="1234567890-deadbeef")[:2], (400, {"error": "comparison set not found"}))
        status, renamed, _ = self.j("PUT", f"/api/pq/batches/{batch}", {"name": "Ladder v2"})
        ids = sorted([d["id"] for d in docs] + [more[0]["id"]])
        self.assertEqual((status, renamed), (200, {"batch": batch, "batch_name": "Ladder v2", "jobs": ids}))
        self.assertEqual({d["batch_name"] for d in self.j("GET", "/api/pq/jobs")[1]}, {"Ladder v2"})
        status, single, _ = self.post_jobs()                       # another set
        status, deleted, _ = self.j("DELETE", f"/api/pq/batches/{batch}")
        self.assertEqual((status, deleted), (200, {"batch": batch, "deleted": ids}))
        self.assertEqual([d["id"] for d in self.j("GET", "/api/pq/jobs")[1]], [single[0]["id"]])

    def test_sets_errors(self):
        for method, path, body, error in (
                ("PUT", "/api/pq/batches/1234567890-deadbeef", {"name": "x"}, "comparison set not found"),
                ("PUT", "/api/pq/batches/123", {"name": "x"}, "comparison set not found"),
                ("DELETE", "/api/pq/batches/1234567890-deadbeef", None, "comparison set not found"),
                ("PUT", "/api/pq/batches/1234567890-deadbeef", {}, "name is required"),
                ("PUT", "/api/pq/batches/1234567890-deadbeef", {"name": "x" * 121},
                 "comparison set name is longer than 120 characters")):
            self.assertEqual(self.j(method, path, body)[:2], (400, {"error": error}), (method, path, body))
        self.assertEqual(self.j("PUT", "/api/pq/jobs", {})[:2], (404, {"error": "not found"}))

    def test_set_and_snapshot_validation_matches_legacy(self):
        legacy_cache = Path(tempfile.mkdtemp())
        legacy = PqJobs(legacy_cache, dict(self.roots), None)
        legacy.cache_dir = (self.tmp / "cache").resolve()
        ref, out = {"path": str(self.ref)}, {"path": str(self.out)}
        cases = [{"reference": ref, "outputs": [out], "batch": "1234567890-deadbeef"},
                 {"reference": ref, "outputs": [out], "batch": 5},
                 {"reference": ref, "outputs": [out], "batch_name": "x" * 121},
                 {"reference": ref, "outputs": [out], "batch_name": []},
                 {"reference": ref | {"meta": {"title": "x" * 121}}, "outputs": [out]},
                 {"reference": ref | {"meta": {"settings": [[f"k{n}", "v" * 200] for n in range(20)]}}, "outputs": [out]},
                 {"reference": ref, "outputs": [out | {"meta": {"role": "boss"}}]},
                 {"reference": ref, "outputs": [out | {"meta": {"tags": [f"t{n}" for n in range(17)]}}]},
                 {"reference": ref, "outputs": [out | {"meta": {"tags": ["a;b"]}}]},
                 {"reference": ref, "outputs": [out | {"meta": {"settings": [["k", "v"]] * 25}}]},
                 {"reference": ref, "outputs": [out | {"meta": "x"}]}]
        try:
            for body in cases:
                with self.assertRaises(ValueError) as ctx:
                    legacy.submit(body)
                self.assertEqual(self.j("POST", "/api/pq/jobs", body)[:2], (400, {"error": str(ctx.exception)}), body)
        finally:
            legacy.stop()
        self.assertEqual(self.j("GET", "/api/pq/jobs")[1], [])

    def test_in_use(self):
        q = "/v1/in-use?path="
        self.assertEqual(self.j("GET", q + str(self.ref))[:2], (200, {"in_use": False, "reason": "", "jobs": []}))
        _, docs, _ = self.post_jobs()
        status, doc, _ = self.j("GET", q + str(self.tmp / "references" / "." / "ref.mov"))
        self.assertEqual((status, doc), (200, {"in_use": True, "jobs": [docs[0]["id"]],
                                               "reason": "wait for the picture-quality comparison that uses this file"}))
        self.assertTrue(self.j("GET", q + str(self.out))[1]["in_use"])
        self.assertFalse(self.j("GET", q + str(self.out2))[1]["in_use"])
        claimed = self.store.claim("pod-x")                         # running still counts
        self.assertTrue(self.j("GET", q + str(self.ref))[1]["in_use"])
        claimed.update(status="complete", progress=1.0, finished=1.0)
        self.store.save_from_worker(claimed, "pod-x")
        self.assertFalse(self.j("GET", q + str(self.ref))[1]["in_use"])
        self.assertEqual(self.j("GET", "/v1/in-use")[:2], (400, {"error": "path is required"}))

    def test_csv_name_from_snapshot_titles(self):
        doc = job_doc(created=1_700_000_000.0)
        doc["output"]["meta"] = {"title": "Encode #1 (6 Mb/s)"}
        self.store.insert_jobs([doc])
        claimed = self.store.claim("pod-x")
        claimed.update(status="complete", progress=1.0, finished=1.0)
        self.store.save_from_worker(claimed, "pod-x")
        (self.tmp / "results" / f"{doc['id']}.result.json").write_text(json.dumps(RESULT))
        headers = self.req("GET", f"/api/pq/jobs/{doc['id']}/csv")[1]
        self.assertEqual(headers["content-disposition"], "attachment; filename*=UTF-8''vmaf-Encode-1-6-Mb-s-vs-ref.csv")

    def test_health_and_ready(self):
        self.assertEqual(self.req("GET", "/healthz")[0], 200)
        self.assertEqual(self.req("GET", "/readyz")[0], 200)
        with mock.patch.object(self.store, "ping", side_effect=OSError("db down")):
            self.assertEqual(self.req("GET", "/readyz")[0], 503)
            self.assertEqual(self.req("GET", "/healthz")[0], 200)       # liveness does not depend on the DB

    def test_db_error_is_503_not_traceback(self):
        import psycopg
        with mock.patch.object(self.store, "list_docs", side_effect=psycopg.OperationalError("down")):
            status, doc, _ = self.j("GET", "/api/pq/jobs")
        self.assertEqual((status, doc), (503, {"error": "database unavailable"}))

    # ------------------------------------------------------------------ cycle 21 inbox fix: relocation
    def test_relocate_rewrites_jobs_and_results_and_resolves_stale_paths(self):
        """Same outcome as PqJobs.relocate: queued/finished jobs and result files follow the file; old paths resolve."""
        inbox = self.tmp / "references" / "inbox-ref.mov"          # stands for an inbox file inside a PQ root
        inbox.write_bytes(b"x" * 100)
        status, jobs, _ = self.j("POST", "/api/pq/jobs", {"reference": {"path": str(inbox)},
                                                          "outputs": [{"path": str(self.out)}, {"path": str(self.out2)}]})
        self.assertEqual(status, 202)
        first, second = jobs[0]["id"], jobs[1]["id"]
        claimed = self.store.claim("pod-a")                          # one of them is running
        running = claimed["id"]
        other = second if running == first else first
        status, doc, _ = self.j("POST", "/v1/relocate/check", {"path": str(inbox)})
        self.assertEqual((status, doc["running"]), (200, [running]))
        self.assertIn(running, doc["reason"])
        claimed.update(status="complete", progress=1.0, finished=2.0)
        self.store.save_from_worker(claimed, "pod-a")
        (self.tmp / "results" / f"{running}.result.json").write_text(json.dumps(
            {"reference": {"path": str(inbox), "name": inbox.name}, "output": {"path": str(self.out)}, "frames": []}))
        self.assertEqual(self.j("POST", "/v1/relocate/check", {"path": str(inbox)})[1]["running"], [])
        moved = self.tmp / "references" / "master.mov"
        inbox.rename(moved)                                          # media-ingest moves the file
        status, doc, _ = self.j("POST", "/v1/relocate", {"old": str(inbox), "new": str(moved)})
        self.assertEqual((status, doc["jobs"]), (200, sorted([first, second])))
        for job_id in (running, other):
            job = self.store.get_doc(job_id)
            self.assertEqual((job["reference"]["path"], job["reference"]["name"]), (str(moved), "master.mov"))
            self.assertEqual(job["output"]["path"] in (str(self.out), str(self.out2)), True)
        result = json.loads((self.tmp / "results" / f"{running}.result.json").read_text())
        self.assertEqual(result["reference"], {"path": str(moved), "name": "master.mov"})
        self.assertEqual(result["output"], {"path": str(self.out)})
        self.assertEqual(self.j("GET", "/v1/moved?path=" + str(inbox))[1], {"path": str(moved)})
        self.assertEqual(self.j("GET", "/v1/moved?path=" + str(self.out))[1], {"path": None})
        # a stale selection still submits (PqJobs.resolve falls back to the map)
        status, jobs, _ = self.j("POST", "/api/pq/jobs", {"reference": {"path": str(inbox)}, "outputs": [{"path": str(self.out)}]})
        self.assertEqual((status, jobs[0]["reference"]["path"]), (202, str(moved)))
        # chains: moved again, the first name follows; a retry changes nothing
        again = self.tmp / "outputs" / "master.mov"
        moved.rename(again)
        self.assertEqual(self.j("POST", "/v1/relocate", {"old": str(moved), "new": str(again)})[0], 200)
        self.assertEqual(self.j("GET", "/v1/moved?path=" + str(inbox))[1], {"path": str(again)})
        self.assertEqual(self.j("POST", "/v1/relocate", {"old": str(moved), "new": str(again)})[1]["jobs"], [])
        for body, error in (({"old": "", "new": "/x"}, "old is required"), ({"old": "/a", "new": "/a"}, "old and new are the same path"),
                            ({}, "old is required")):
            self.assertEqual(self.j("POST", "/v1/relocate", body)[:2], (400, {"error": error}))
        self.assertEqual(self.j("POST", "/v1/relocate/check", {})[:2], (400, {"error": "path is required"}))


    # cycle 35: optional exclude_regions (rectangles in reference pixels; the fake stream is 480x270)
    def test_exclude_regions_old_clients_unchanged(self):
        status, docs, _ = self.post_jobs()
        self.assertEqual(status, 202)
        self.assertNotIn("exclude_regions", docs[0])

    def test_exclude_regions_field_stored_listed_and_cleaned(self):
        status, docs, _ = self.post_jobs(exclude_regions=[{**EXCLUDE_RECT, "junk": 1}])
        self.assertEqual(status, 202)
        self.assertEqual(docs[0]["exclude_regions"], [EXCLUDE_RECT])
        self.assertEqual(self.j("GET", f"/api/pq/jobs/{docs[0]['id']}")[1]["exclude_regions"], [EXCLUDE_RECT])
        self.assertEqual(self.j("GET", "/api/pq/jobs")[1][0]["exclude_regions"], [EXCLUDE_RECT])

    def test_exclude_regions_claimed_job_keeps_the_field_for_the_worker(self):
        _, docs, _ = self.post_jobs(exclude_regions=[EXCLUDE_RECT])
        claimed = self.store.claim("pod-x")
        self.assertEqual(claimed["exclude_regions"], [EXCLUDE_RECT])

    def test_exclude_regions_validation_errors(self):
        for value, text in [([{"x": 400, "y": 0, "w": 200, "h": 10}], "outside the reference picture (480x270)"),
                            ([{"x": 0, "y": 0, "w": 480, "h": 100}], "more than 25 %"),
                            ([{"x": 1.5, "y": 0, "w": 20, "h": 20}], "whole numbers"),
                            ("x", "up to 4")]:
            with self.subTest(value=value):
                status, body, _ = self.post_jobs(exclude_regions=value)
                self.assertEqual(status, 400)
                self.assertIn(text, body["error"])


for _kind in store_kinds():
    globals()[f"Api_{_kind}"] = type(f"Api_{_kind}", (ApiBase, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
