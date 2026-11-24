"""Cycle 26 (MPTS in PQ): the unmodified PqJobs.probe/_side run on the adapters, so the monolith's selection logic must
reach the API, the job `doc` jsonb and the job list. ffprobe is replaced by an MPTS probe (no FFmpeg needed)."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from pq_service.adapters import Catalog
from streamscope import mpts

from pq_service.api import make_handler
from pq_service.config import Config

from .helpers import make_store, store_kinds


def vstream(index, pid, width, height):
    return {"index": index, "id": f"0x{pid:x}", "codec_type": "video", "codec_name": "h264", "width": width, "height": height,
            "pix_fmt": "yuv420p", "field_order": "progressive", "avg_frame_rate": "25/1", "r_frame_rate": "25/1",
            "disposition": {"attached_pic": 0}}


RAW = {"format": {"format_name": "mpegts", "duration": "8.0"},
       "streams": [vstream(0, 257, 1280, 720),
                   {"index": 1, "id": "0x102", "codec_type": "audio", "codec_name": "aac", "channels": 2, "disposition": {}},
                   vstream(2, 513, 960, 540),
                   {"index": 3, "id": "0x202", "codec_type": "audio", "codec_name": "aac", "channels": 2, "disposition": {}}],
       "programs": [{"program_id": 101, "pmt_pid": 4096, "pcr_pid": 257, "tags": {"service_name": "Ref"}, "streams": [{"index": 0}, {"index": 1}]},
                    {"program_id": 202, "pmt_pid": 4097, "pcr_pid": 513, "tags": {"service_name": "Enc"}, "streams": [{"index": 2}, {"index": 3}]}]}


class MptsApiBase:
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-mpts-")).resolve()
        for d in ("references", "outputs", "cache", "results"):
            (self.tmp / d).mkdir()
        self.mux, self.out = self.tmp / "references" / "mux.ts", self.tmp / "outputs" / "out.ts"
        for f in (self.mux, self.out):
            f.write_bytes(b"x" * 100)
        roots = [("PQ references", self.tmp / "references"), ("PQ outputs", self.tmp / "outputs")]
        self.store = make_store(self.kind)
        self.cfg = Config.from_env({"PQ_DB_URL": "x", "PQ_RESULTS_DIR": str(self.tmp / "results")})
        self.catalog = Catalog(roots, self.tmp / "cache", self.store, self.tmp / "results")
        self.raw = mock.patch.object(mpts, "ffprobe_programs", return_value=RAW)
        self.raw.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.catalog, self.store, self.cfg))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.raw.stop()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def j(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body) if body is not None else None
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        resp = conn.getresponse()
        payload = json.loads(resp.read())
        conn.close()
        return resp.status, payload, dict(resp.getheaders())

    def post_jobs(self):
        return self.j("POST", "/api/pq/jobs", {"reference": {"path": str(self.mux)}, "outputs": [{"path": str(self.out)}]})

    def test_probe_lists_programs(self):
        status, doc, _ = self.j("GET", f"/api/pq/probe?path={self.mux}")
        self.assertEqual(status, 200)
        self.assertTrue(doc["mpts"])
        self.assertEqual([(p["service_id"], p["name"]) for p in doc["programs"]], [(101, "Ref"), (202, "Enc")])
        self.assertEqual([(s["pid"], s["program"]) for s in doc["streams"]], [(257, 101), (513, 202)])

    def test_submit_stores_selection_in_the_job_doc(self):
        body = {"reference": {"path": str(self.mux), "program": 101}, "outputs": [{"path": str(self.mux), "program": 202}]}
        status, docs, _ = self.j("POST", "/api/pq/jobs", body)
        self.assertEqual(status, 202, docs)
        out = docs[0]["output"]
        self.assertEqual((out["stream"], out["selection"]["service_id"], out["selection"]["video_pid"]), (2, 202, 513))
        self.assertEqual(docs[0]["reference"]["selection"]["service_name"], "Ref")
        _, one, _ = self.j("GET", f"/api/pq/jobs/{docs[0]['id']}")
        self.assertEqual(one["output"]["selection"], out["selection"])
        _, listed, _ = self.j("GET", "/api/pq/jobs")
        self.assertEqual(listed[0]["output"]["selection"]["service_id"], 202)

    def test_ambiguous_mpts_is_refused_with_the_services(self):
        status, doc, _ = self.post_jobs()
        self.assertEqual(status, 400)
        self.assertEqual(doc["error"], 'mux.ts carries 2 services with video: 101 "Ref" (h264 1280x720), 202 "Enc" (h264 960x540); '
                                       "choose the reference service or video PID")

    def test_old_bodies_on_single_stream_files_have_no_selection(self):
        single = {
                "format": {"format_name": "mpegts", "duration": "8.0"}, "streams": [vstream(0, 256, 480, 270)],
                  "programs": [{"program_id": 1, "pmt_pid": 4096, "pcr_pid": 256, "streams": [{"index": 0}]}]}
        with mock.patch.object(mpts, "ffprobe_programs", return_value=single):
            self.catalog.probes.clear()
            status, docs, _ = self.post_jobs()
        self.assertEqual(status, 202)
        self.assertEqual(docs[0]["output"], {"path": str(self.out), "name": "out.ts", "stream": 0, "scan": "auto"})
        self.assertNotIn("selection", docs[0]["reference"])


for _kind in store_kinds():
    globals()[f"MptsApi_{_kind}"] = type(f"MptsApi_{_kind}", (MptsApiBase, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
