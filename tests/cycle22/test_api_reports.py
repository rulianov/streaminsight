"""Cycle 22 W2: /api/reports* through the real ApiHandler (validation, JSON-only guard, revisions, runs and files)."""
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from cycle22 import helpers
from streamscope.app import ApiHandler
from streamscope.reporting import render as r


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = helpers.Workdir()
        cls.m, cls.svc = helpers.service(cls.work.path, [helpers.stream("a"), helpers.stream("b", enabled=False)])
        now = time.time()
        t = now - 7200
        helpers.insert_rows(cls.m.store, [(t + i, "a", 0.0 if 3000 <= i < 3100 else 5e6, 0, 0, 0, 0) for i in range(7000)])
        cls.m.reports = cls.svc
        cls.svc.worker.start()

        class Handler(ApiHandler):
            manager = cls.m
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.svc.stop()
        cls.work.cleanup()

    def call(self, method, path, body=None, ctype="application/json"):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": ctype} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                raw = res.read()
                return res.status, (json.loads(raw) if res.headers.get_content_type() == "application/json" else raw), res.headers
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}"), exc.headers

    def test_capabilities(self):
        status, caps, _ = self.call("GET", "/api/reports/capabilities")
        self.assertEqual(status, 200)
        self.assertEqual(caps["pdf"], r.pdf_available())
        self.assertEqual(caps["timezone"]["effective"], "America/New_York")
        self.assertIn("destinations", caps)

    def test_json_only_guard(self):
        status, body, _ = self.call("POST", "/api/reports/definitions", b"name=x", "application/x-www-form-urlencoded")
        self.assertEqual(status, 400)
        self.assertIn("application/json", body["error"])

    def test_validation(self):
        bad = [{"name": "x", "timezone": "zone:Mars/Base"},
               {"name": "x", "range": {"preset": "custom", "from": "2025-01-01T00:00", "to": "2026-11-01T00:00"}},
               {"name": "x", "options": {"outage_min_s": 0}},
               {"name": "x", "scope": {"inputs": ["../etc"]}},
               {"name": "x", "schedule": {"enabled": True, "destinations": ["nope1234"]}}]
        for d in bad:
            status, body, _ = self.call("POST", "/api/reports/definitions", {"definition": d})
            self.assertEqual(status, 400, (d, body))

    def test_revision_conflict_and_delete(self):
        _, saved, _ = self.call("POST", "/api/reports/definitions", {"definition": {"name": "Daily"}})
        status, again, _ = self.call("POST", "/api/reports/definitions",
                                     {"definition": {**saved, "name": "Daily 2"}, "revision": saved["revision"]})
        self.assertEqual(status, 200)
        status, _, _ = self.call("POST", "/api/reports/definitions",
                                 {"definition": {**saved, "name": "Daily 3"}, "revision": saved["revision"]})
        self.assertEqual(status, 409)
        self.assertEqual(self.call("DELETE", f"/api/reports/definitions/{saved['id']}")[0], 200)
        self.assertEqual(self.call("DELETE", f"/api/reports/definitions/{saved['id']}")[0], 404)

    def test_definition_limit(self):
        with self.svc.store.lock, self.svc.store.db:
            self.svc.store.db.executemany("INSERT INTO rpt_definitions VALUES(?,?,?,?,?)",
                                          [(f"zz{i:06d}", '{"id":"x","name":"x"}', "r", 0, 0) for i in range(50)])
        try:
            status, body, _ = self.call("POST", "/api/reports/definitions", {"definition": {"name": "one too many"}})
            self.assertEqual(status, 400)
            self.assertIn("at most 50", body["error"])
        finally:
            with self.svc.store.lock, self.svc.store.db:
                self.svc.store.db.execute("DELETE FROM rpt_definitions WHERE id LIKE 'zz%'")

    def test_run_live_tail_and_export(self):
        status, res, _ = self.call("POST", "/api/reports/run", {"definition": {"name": "Ad hoc", "range": {"preset": "last_1h"},
                                                                               "scope": {"inputs": ["a"]}}})
        self.assertEqual(status, 200)
        a = res["report"]["inputs"][0]
        self.assertEqual(a["status_now"], "running")
        self.assertGreater(a["up_s"], 3000)  # computed from raw rows: nothing is rolled up in this test
        status, res, _ = self.call("POST", "/api/reports/run", {"definition": {"name": "Two hours",
                                   "range": {"preset": "last_24h"}, "scope": {"inputs": ["a"]}}})
        self.assertEqual(res["report"]["inputs"][0]["outages"], 1)
        status, job, _ = self.call("POST", "/api/reports/export", {"definition": {"name": "Ad hoc"}, "format": "xlsx"})
        self.assertEqual(status, 202)
        for _ in range(100):
            _, run, _ = self.call("GET", f"/api/reports/runs/{job['run_id']}")
            if run["status"] in ("done", "failed"):
                break
            time.sleep(0.1)
        self.assertEqual(run["status"], "done", run)
        status, data, headers = self.call("GET", f"/api/reports/runs/{job['run_id']}/file?format=xlsx")
        self.assertEqual(status, 200)
        self.assertTrue(data.startswith(b"PK"))
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(self.call("GET", f"/api/reports/runs/{job['run_id']}/file?format=pdf")[0], 404)
        self.assertEqual(self.call("GET", "/api/reports/runs/../../etc/file?format=x")[0], 404)

    def test_sets_and_windows(self):
        status, s, _ = self.call("POST", "/api/reports/sets", {"set": {"name": "Sports", "inputs": ["a", "b"]}})
        self.assertEqual(status, 200)
        status, w, _ = self.call("POST", "/api/reports/maintenance", {"window": {
            "name": "Upgrade", "scope": {"sets": [s["id"]]}, "recurrence": "none", "start": "2026-11-20T01:00",
            "end": "2026-11-20T03:00"}})
        self.assertEqual(status, 200, w)
        self.assertEqual(w["end"] - w["start"], 7200)
        status, _, _ = self.call("POST", "/api/reports/maintenance", {"window": {"name": "x", "recurrence": "none",
                                                                               "scope": {"all": True}}})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
