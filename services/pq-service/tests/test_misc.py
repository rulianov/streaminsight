import json
import threading
import time
import unittest

from pq_service.__main__ import main
from pq_service.api import Reaper
from pq_service.config import DEFAULT_ROOTS, Config

from .helpers import job_doc, make_store


class ConfigTests(unittest.TestCase):
    def test_defaults_match_the_design(self):
        c = Config.from_env({})
        self.assertEqual([list(r) for r in c.roots], DEFAULT_ROOTS)
        self.assertEqual([r[0] for r in c.roots], ["PQ references", "PQ outputs", "Captures", "Uploads"])
        self.assertEqual((c.threads, c.heartbeat_s, c.stale_s, c.max_attempts, c.http_port, c.db_schema),
                         (6, 2.0, 90.0, 3, 8080, "public"))
        self.assertEqual((c.cache_exclude, c.results_dir, c.work_dir),
                         ("/var/lib/streamscope/cache", "/var/lib/pq-service/results", "/work"))

    def test_overrides_and_validation(self):
        c = Config.from_env({"PQ_ROOTS": json.dumps([["A", "/a"]]), "PQ_THREADS": "4", "POD_NAME": "p"})
        self.assertEqual((c.roots, c.threads, c.pod_name), ((("A", "/a"),), 4, "p"))
        for bad in ({"PQ_DB_SCHEMA": "x; drop"}, {"PQ_ROOTS": "{}"}, {"PQ_ROOTS": '[["a"]]'}):
            with self.assertRaises(ValueError):
                Config.from_env(bad)

    def test_signature_cache_dir(self):
        from pathlib import Path
        from pq_service.adapters import RunAdapter
        self.assertEqual(Config.from_env({}).sig_cache_dir, "/var/lib/streamscope/cache")
        self.assertEqual(Config.from_env({"PQ_CACHE_EXCLUDE": "/c"}).sig_cache_dir, "/c")
        self.assertEqual(Config.from_env({"PQ_SIG_CACHE_DIR": ""}).sig_cache_dir, "")
        import tempfile
        work = Path(tempfile.mkdtemp())
        self.assertEqual(RunAdapter(job_doc(), work, 1, None, work, "p", "").cache_dir, work / "sig-cache")
        self.assertEqual(RunAdapter(job_doc(), work, 1, None, work, "p", "/c").cache_dir, Path("/c"))

    def test_main_usage(self):
        self.assertEqual(main(["bogus"]), 2)


class ReaperThread(unittest.TestCase):
    def test_background_reaper_requeues(self):
        store = make_store("memory")
        doc = job_doc()
        store.insert_jobs([doc])
        store.claim("dead")
        store.age_heartbeat(doc["id"], 500)
        cfg = Config.from_env({"PQ_STALE_S": "90", "PQ_REAP_INTERVAL_S": "0.05"})
        reaper = Reaper(store, cfg)
        reaper.start()
        try:
            end = time.time() + 5
            while time.time() < end and store.get_doc(doc["id"])["status"] != "queued":
                time.sleep(0.02)
        finally:
            reaper.halt.set()
        self.assertEqual(store.get_doc(doc["id"])["status"], "queued")

    def test_reaper_survives_db_errors(self):
        class Boom:
            calls = 0

            def reap(self, *a):
                Boom.calls += 1
                raise RuntimeError("db down")
        reaper = Reaper(Boom(), Config.from_env({"PQ_REAP_INTERVAL_S": "0.02"}))
        reaper.start()
        time.sleep(0.2)
        reaper.halt.set()
        self.assertGreater(Boom.calls, 2)


if __name__ == "__main__":
    unittest.main()
