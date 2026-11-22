"""Reports in pq-service (cycle 20 W6): store contract (memory + PostgreSQL), API routes, report-worker Job."""
from __future__ import annotations

import http.client
import io
import json
import math
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import pq_report, pq_reports
from streamscope.reporting import render as r

from pq_service.adapters import Catalog
from pq_service.api import Reaper, make_handler
from pq_service.config import Config
from pq_service.reports import ReportCatalog, prune, run_report_worker

from .helpers import job_doc, make_store, pg_url

THUMB = b"\xff\xd8\xff\xe0thumb\xff\xd9"


def result(n: int = 120, base: float = 90.0) -> dict:
    frames = {"t": [round(i / 29.97, 4) for i in range(n)], "ref_t": [round(1 + i / 29.97, 4) for i in range(n)],
              "output_frame": list(range(n)), "reference_frame": [30 + i for i in range(n)],
              "vmaf": [round(base + 2 * math.sin(i / 5), 4) for i in range(n)],
              "psnr_y": [round(base / 2 + math.sin(i / 3), 4) for i in range(n)],
              "ssim": [0.98] * n, "similarity": [0.95] * n}
    summary = {k: {"mean": sum(v) / n, "min": min(v), "max": max(v), "p1": min(v), "p5": min(v)}
               for k, v in frames.items() if k in ("vmaf", "psnr_y", "ssim")}
    return {"version": 1, "model": "hd", "model_label": "HD", "summary": summary, "frames": frames,
            "alignment": {"offset_s": 1.0, "events": []}, "warnings": [],
            "reference": {"name": "ref.mov", "width": 1920, "height": 1080, "interlaced": False, "rate": 29.97,
                          "codec": "prores"},
            "output": {"name": "out.ts", "width": 1280, "height": 720, "interlaced": False, "rate": 29.97,
                       "codec": "h264", "duration": n / 29.97},
            "compare": {"width": 1920, "height": 1080, "frames": n}}


class Base:
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-rep-")).resolve()
        (self.tmp / "results").mkdir()
        self.store = make_store(self.kind)
        self.cfg = Config.from_env({"PQ_DB_URL": "x", "PQ_RESULTS_DIR": str(self.tmp / "results"), "POD_NAME": "rep-1",
                                    "PQ_HEARTBEAT_S": "0.05"})
        self.catalog = Catalog([("PQ outputs", self.tmp)], self.tmp / "cache", self.store, self.tmp / "results")
        self.reports = ReportCatalog(self.catalog, self.store, self.cfg)
        docs = [job_doc(created=1_795_290_000 + i, status="complete", batch="1795290000-aaaaaaaa", batch_name="Ladder")
                for i in range(3)]
        docs[2]["status"] = "queued"
        self.store.insert_jobs(docs)
        for i, doc in enumerate(docs[:2]):
            (self.tmp / "results" / f"{doc['id']}.result.json").write_text(json.dumps(result(base=90 - 10 * i)))
        self.ids = [d["id"] for d in docs[:2]]
        self.running = docs[2]["id"]

    def tearDown(self):
        if hasattr(self.store, "drop"):
            self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def work(self, **extra):
        return run_report_worker(self.cfg, self.store, install_signals=False, **extra)


class ReportStoreContract(Base):
    def test_templates(self):
        a = self.reports.save_template({"name": "Ladder", "formats": ["xlsx"]})
        with self.assertRaisesRegex(ValueError, 'a template named "LADDER" already exists'):
            self.reports.save_template({"name": "LADDER"})
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.reports.save_template({"name": "Full technical"})
        b = self.reports.save_template({"name": "Abc"})
        self.assertEqual([t["id"] for t in self.reports.templates()["templates"]][3:], [b["id"], a["id"]])
        renamed = self.reports.save_template({"name": "Zed", "metrics": ["vmaf"]}, a["id"])
        self.assertEqual((renamed["name"], renamed["created"], renamed["metrics"]), ("Zed", a["created"], ["vmaf"]))
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.reports.save_template({"name": "abc"}, a["id"])
        with self.assertRaisesRegex(ValueError, "template not found"):
            self.reports.save_template({"name": "Q"}, "tpl-00000000")
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.reports.delete_template("builtin-summary")
        self.assertEqual(self.reports.delete_template(a["id"]), {"deleted": a["id"]})
        with self.assertRaisesRegex(ValueError, "template not found"):
            self.reports.delete_template(a["id"])
        self.assertEqual(self.reports.template("builtin-data")["formats"], ["csv", "xlsx"])

    def test_queue_claim_heartbeat_save_pin(self):
        doc = self.reports.create({"template_id": "builtin-data", "job_ids": self.ids, "title": "T"})
        self.assertEqual((doc["status"], doc["title"], doc["formats"]), ("queued", "T", ["csv", "xlsx"]))
        with self.assertRaisesRegex(ValueError, f"comparison {self.running} is not complete"):
            self.reports.create({"template_id": "builtin-data", "job_ids": [self.running]})
        with self.assertRaisesRegex(ValueError, "comparison not found"):
            self.reports.create({"template_id": "builtin-data", "job_ids": ["1795290000-0000dead"]})
        claimed = self.store.claim_report("pod-a")
        self.assertEqual((claimed["id"], claimed["status"], claimed["phase"]), (doc["id"], "running", ""))
        self.assertIsNone(self.store.claim_report("pod-b"))
        self.assertTrue(self.store.heartbeat_report(doc["id"], "pod-a", .5, "Tables"))
        self.assertFalse(self.store.heartbeat_report(doc["id"], "pod-b", .5, "x"))
        self.assertEqual(self.reports.get(doc["id"])["phase"], "Tables")
        self.assertTrue(self.reports.pin(doc["id"], {"pinned": True})["pinned"])
        claimed.update(status="complete", progress=1.0, pinned=False, size=5)
        self.assertTrue(self.store.save_report_from_worker(claimed, "pod-a"))
        got = self.reports.get(doc["id"])
        self.assertEqual((got["status"], got["pinned"], got["size"]), ("complete", True, 5))  # pin survives the save
        self.assertFalse(self.store.save_report_from_worker(claimed, "pod-b"))
        self.assertEqual(self.reports.delete(doc["id"]), {"deleted": doc["id"]})
        with self.assertRaisesRegex(ValueError, "report not found"):
            self.reports.get(doc["id"])

    def test_queue_cap_and_reaper(self):
        for _ in range(pq_reports.MAX_ACTIVE):
            self.reports.create({"template_id": "builtin-data", "job_ids": self.ids[:1]})
        with self.assertRaisesRegex(ValueError, "too many reports"):
            self.reports.create({"template_id": "builtin-data", "job_ids": self.ids[:1]})
        claimed = self.store.claim_report("pod-a")
        self.store.age_heartbeat(claimed["id"], 600)
        reaper = Reaper(self.store, Config.from_env({"PQ_DB_URL": "x", "PQ_MAX_ATTEMPTS": "1"}))
        reaper.once()
        self.assertEqual(self.reports.get(claimed["id"])["status"], "failed")
        self.assertIn("report worker stopped", self.reports.get(claimed["id"])["error"])

    def test_prune_and_last_pruned(self):
        self.assertEqual(self.store.last_pruned(), 0.0)
        docs = []
        for _ in range(3):
            doc = self.reports.create({"template_id": "builtin-data", "job_ids": self.ids[:1]})
            claimed = self.store.claim_report("p")
            claimed.update(status="complete", size=100)
            self.store.save_report_from_worker(claimed, "p")
            docs.append(doc["id"])
            time.sleep(.01)
        (self.tmp / "results" / "reports" / docs[0]).mkdir(parents=True)
        cfg = Config.from_env({"PQ_DB_URL": "x", "PQ_RESULTS_DIR": str(self.tmp / "results"), "PQ_MAX_REPORTS": "1"})
        self.reports.pin(docs[1], {"pinned": True})
        self.assertEqual(sorted(prune(self.store, cfg)), sorted([docs[0], docs[2]]))
        self.assertFalse((self.tmp / "results" / "reports" / docs[0]).exists())
        self.assertGreater(self.store.last_pruned(), 0)
        self.assertIn("deleted automatically", self.reports.list()["warning"])


class WorkerTests(Base):
    def test_worker_renders_saves_and_serves(self):
        doc = self.reports.create({"template_id": "builtin-full", "job_ids": self.ids, "notes": "n",
                                   "formats": ["html", "csv", "xlsx"]})
        calls = []
        self.assertEqual(self.work(thumbnails=lambda d, res, p: calls.append(p) or (THUMB, THUMB)), 0)
        done = self.reports.get(doc["id"])
        self.assertEqual(done["status"], "complete", done.get("error"))
        self.assertEqual([f["format"] for f in done["files"]], ["html", "csv", "xlsx"])
        self.assertTrue(calls)
        path, item = self.reports.file(doc["id"], "csv")
        self.assertEqual(zipfile.ZipFile(io.BytesIO(path.read_bytes())).namelist()[0], "summary.csv")
        html = self.reports.file(doc["id"], "html")[0].read_text()
        self.assertEqual(html.count("<img"), 2 * len(calls))
        with self.assertRaisesRegex(FileNotFoundError, "no pdf file"):
            self.reports.file(doc["id"], "pdf")
        self.assertEqual(self.work(), 0)   # idle

    def test_without_inspector_thumbnails_are_skipped_with_a_warning(self):
        doc = self.reports.create({"template_id": "builtin-full", "job_ids": self.ids[:1], "formats": ["html"]})
        self.work()
        done = self.reports.get(doc["id"])
        self.assertEqual(done["status"], "complete")
        self.assertIn("thumbnails need PQ_INSPECTOR_URL (media-inspector); none were added", done["warnings"])

    def test_missing_result_fails_and_cancel_drops_files(self):
        doc = self.reports.create({"template_id": "builtin-data", "job_ids": self.ids})
        (self.tmp / "results" / f"{self.ids[1]}.result.json").unlink()
        self.work()
        failed = self.reports.get(doc["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("no longer available", failed["error"])
        self.assertFalse((self.tmp / "results" / "reports" / doc["id"]).exists())
        doc = self.reports.create({"template_id": "builtin-full", "job_ids": self.ids[:1], "formats": ["html"]})

        def slow(d, res, p):        # the row is deleted while the worker renders
            if self.store.get_report(doc["id"]):
                self.store.delete_report(doc["id"])
            time.sleep(.2)
            return THUMB, THUMB
        self.work(thumbnails=slow)
        self.assertIsNone(self.store.get_report(doc["id"]))
        self.assertFalse((self.tmp / "results" / "reports" / doc["id"]).exists())


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.catalog, self.store, self.cfg, self.reports))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=30)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        kind = response.getheader("Content-Type") or ""
        return response.status, json.loads(data) if kind.startswith("application/json") else data, response

    def test_routes(self):
        status, caps, response = self.call("GET", "/api/pq/reports/capabilities")
        self.assertEqual((status, caps["pdf"], response.getheader("X-Served-By")), (200, r.pdf_available(), "pq-service"))
        self.assertEqual(caps, pq_report.capabilities(r.pdf_available(), r.PDF_UNAVAILABLE))
        status, item, _ = self.call("POST", "/api/pq/report-templates", {"name": "Mine"})
        self.assertEqual(status, 201)
        self.assertEqual(self.call("PUT", f"/api/pq/report-templates/{item['id']}", {"name": "Mine2"})[1]["name"], "Mine2")
        self.assertEqual(self.call("DELETE", f"/api/pq/report-templates/{item['id']}")[:2],
                         (200, {"deleted": item["id"]}))
        self.assertEqual(len(self.call("GET", "/api/pq/report-templates")[1]["templates"]), 3)
        status, page, response = self.call("POST", "/api/pq/reports/preview",
                                           {"template_id": "builtin-full", "job_ids": self.ids})
        self.assertEqual(status, 200)
        self.assertIn(b"Ladder", page)
        self.assertNotIn(b"<img", page)                       # preview never fetches thumbnails
        self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
        status, doc, _ = self.call("POST", "/api/pq/reports", {"template_id": "builtin-full", "job_ids": self.ids,
                                                               "formats": ["html"]})
        self.assertEqual((status, doc["status"]), (202, "queued"))
        self.assertEqual(self.call("GET", f"/api/pq/reports/{doc['id']}/download?format=html")[:2],
                         (404, {"error": "this report has no html file"}))
        self.work(thumbnails=lambda d, res, p: (THUMB, THUMB))
        status, body, response = self.call("GET", f"/api/pq/reports/{doc['id']}/download?format=html&inline=1")
        self.assertEqual(status, 200)
        self.assertTrue(response.getheader("Content-Disposition").startswith("inline; filename*=UTF-8''pq-report-"))
        self.assertEqual(self.call("GET", f"/api/pq/reports/{doc['id']}/download?format=exe")[0], 400)
        listing = self.call("GET", "/api/pq/reports")[1]
        self.assertEqual((listing["reports"][0]["id"], listing["max_reports"]), (doc["id"], 200))
        self.assertEqual(self.call("PUT", f"/api/pq/reports/{doc['id']}", {"pinned": True})[1]["pinned"], True)
        self.assertEqual(self.call("DELETE", f"/api/pq/reports/{doc['id']}")[:2], (200, {"deleted": doc["id"]}))
        self.assertEqual(self.call("GET", f"/api/pq/reports/{doc['id']}")[:2], (400, {"error": "report not found"}))
        self.assertEqual(self.call("POST", "/api/pq/reports", {"template_id": "builtin-full", "job_ids": []})[:2],
                         (400, {"error": "choose 1 to 48 comparisons"}))


for _cls in (ReportStoreContract, WorkerTests, RouteTests):
    globals()[f"{_cls.__name__}Memory"] = type(f"{_cls.__name__}Memory", (_cls, unittest.TestCase), {"kind": "memory"})
    globals()[f"{_cls.__name__}Pg"] = unittest.skipUnless(pg_url(), "no PostgreSQL (PQ_TEST_DB_URL or pgserver)")(
        type(f"{_cls.__name__}Pg", (_cls, unittest.TestCase), {"kind": "pg"}))
del _cls

if __name__ == "__main__":
    unittest.main()
