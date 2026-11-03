"""One contract suite, run against the in-memory fake and (when available) real PostgreSQL (pgserver)."""
from __future__ import annotations

import threading
import unittest

from .helpers import fake_key, make_store, pg_url, store_kinds

K1, K2, K3 = fake_key("k1"), fake_key("k2"), fake_key("k3")
PARAMS = {"path": "/p.ts", "stream": 0, "deint": "off", "parity": "auto", "width": 1280}
DOC = lambda key: {"key": key, "status": "running", "progress": 0.0}


class StoreContract:
    kind = ""

    def setUp(self):
        self.s = make_store(self.kind)

    def tearDown(self):
        if hasattr(self.s, "drop"):
            self.s.drop()

    def add(self, key):
        with self.s.locked("m") as tx:
            return tx.upsert(key, PARAMS, DOC(key))

    def test_migrate_is_idempotent(self):
        self.assertEqual(self.s.migrate(), 1)
        self.assertEqual(self.s.migrate(), 1)

    def test_upsert_row_and_doc(self):
        self.assertTrue(self.add(K1))
        self.assertEqual(self.s.get_doc(K1), DOC(K1))                  # column says queued, doc says running
        with self.s.locked("m") as tx:
            row = tx.row(K1)
            self.assertEqual((row["status"], row["doc"]), ("queued", DOC(K1)))
            self.assertIsNone(tx.row(K2))
        self.assertIsNone(self.s.get_doc(K2))

    def test_upsert_does_not_replace_active_but_replaces_finished(self):
        self.assertTrue(self.add(K1))
        self.assertFalse(self.add(K1))                                 # queued
        job = self.s.claim("p")
        self.assertFalse(self.add(K1))                                 # running
        self.assertTrue(self.s.finish(job["key"], "p", "complete", {**DOC(K1), "status": "complete", "progress": 1.0}))
        self.assertIsNone(self.s.get_doc(K1))                          # a complete row is hidden: the file is the truth
        self.assertTrue(self.add(K1))                                  # complete -> re-run (file was purged)
        self.assertEqual(self.s.get_doc(K1), DOC(K1))
        self.s.claim("p")
        self.assertTrue(self.s.finish(K1, "p", "failed", {**DOC(K1), "status": "failed", "error": "boom"}))
        self.assertEqual(self.s.get_doc(K1)["error"], "boom")          # failed rows stay visible
        self.assertTrue(self.add(K1))                                  # failed -> re-run
        self.assertEqual((self.s.attempts(K1), self.s.get_doc(K1)), (0, DOC(K1)))

    def test_claim_is_fifo_and_returns_params(self):
        self.add(K1); self.add(K2)
        j1, j2 = self.s.claim("p"), self.s.claim("p")
        self.assertEqual((j1["key"], j2["key"]), (K1, K2))
        self.assertEqual(j1["params"], PARAMS)
        self.assertEqual(j1["doc"], DOC(K1))                           # the doc stays "running"
        self.assertIsNone(self.s.claim("p"))
        self.assertEqual(self.s.status_of(K1), "running")

    def test_claim_race_hands_each_job_to_one_worker(self):
        for i in range(6):
            self.add(fake_key(f"r{i}"))
        got, lock = [], threading.Lock()

        def grab(n):
            job = self.s.claim(f"pod{n}")
            with lock:
                got.append(job["key"] if job else None)
        threads = [threading.Thread(target=grab, args=(n,)) for n in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        keys = [k for k in got if k]
        self.assertEqual((len(keys), len(set(keys))), (6, 6))

    def test_heartbeat_updates_progress_and_checks_ownership(self):
        self.add(K1)
        self.s.claim("p")
        self.assertTrue(self.s.heartbeat(K1, "p", 0.42))
        self.assertEqual(self.s.get_doc(K1)["progress"], 0.42)
        self.assertFalse(self.s.heartbeat(K1, "other", 0.5))
        self.assertFalse(self.s.heartbeat(K2, "p", 0.5))

    def test_finish_by_a_stranger_changes_nothing(self):
        self.add(K1)
        self.s.claim("p")
        self.assertFalse(self.s.finish(K1, "other", "failed", {"x": 1}))
        self.assertEqual(self.s.get_doc(K1)["status"], "running")
        self.assertTrue(self.s.finish(K1, "p", "failed", {"key": K1, "status": "failed", "error": "e"}))
        self.assertFalse(self.s.finish(K1, "p", "failed", {"x": 1}))   # no longer running

    def test_release_requeues_without_counting_an_attempt(self):
        self.add(K1)
        self.s.claim("p")
        self.s.heartbeat(K1, "p", 0.7)
        self.assertTrue(self.s.release(K1, "p"))
        self.assertFalse(self.s.release(K1, "p"))
        self.assertEqual(self.s.get_doc(K1), DOC(K1))
        self.assertEqual((self.s.status_of(K1), self.s.attempts(K1)), ("queued", 0))
        self.assertIsNotNone(self.s.claim("q"))

    def test_reap_requeues_then_fails_on_the_last_attempt(self):
        self.add(K1)
        for attempt in (1, 2):
            self.s.claim("p")
            self.assertEqual(self.s.reap(90, 3), ([], []))             # fresh heartbeat: untouched
            self.s.age_heartbeat(K1, 120)
            self.assertEqual(self.s.reap(90, 3), ([K1], []))
            self.assertEqual(self.s.attempts(K1), attempt)
            self.assertEqual(self.s.get_doc(K1), DOC(K1))
        self.s.claim("p")
        self.s.age_heartbeat(K1, 120)
        self.assertEqual(self.s.reap(90, 3), ([], [K1]))
        doc = self.s.get_doc(K1)
        self.assertEqual((doc["status"], doc["error"]), ("failed", "the proxy worker stopped unexpectedly 3 times"))
        self.assertEqual(self.s.reap(90, 3), ([], []))

    def test_reaped_worker_can_no_longer_finish(self):
        self.add(K1)
        self.s.claim("p")
        self.s.age_heartbeat(K1, 120)
        self.s.reap(90, 3)
        self.assertFalse(self.s.heartbeat(K1, "p", 0.5))
        self.assertFalse(self.s.finish(K1, "p", "complete", {"x": 1}))


@unittest.skipUnless(pg_url(), "PostgreSQL not available")
class PgOnly(unittest.TestCase):
    def setUp(self):
        self.s = make_store("pg")

    def tearDown(self):
        self.s.drop()

    def test_key_check_constraint(self):
        import psycopg
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.s.locked("m") as tx:
                tx.upsert("nothex", PARAMS, {})

    def test_status_check_constraint(self):
        import psycopg
        with self.assertRaises(ValueError):
            self.s.finish(K1, "p", "queued", {})
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.s._conn() as conn:
                conn.execute("UPDATE proxy_jobs SET status='x'")
                conn.execute("INSERT INTO proxy_jobs (key,status,params,doc) VALUES (%s,'x','{}','{}')", (K1,))

    def test_advisory_lock_serialises_concurrent_requests_for_one_key(self):
        """Two replicas POSTing the same proxy at once: exactly one inserts."""
        wins, lock = [], threading.Lock()

        def submit():
            with self.s.locked("media-inspector:proxy:" + K1) as tx:
                if tx.row(K1) is None:
                    tx.upsert(K1, PARAMS, DOC(K1))
                    with lock:
                        wins.append(1)
        threads = [threading.Thread(target=submit) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(wins), 1)


for _kind in store_kinds():
    globals()[f"Store_{_kind}"] = type(f"Store_{_kind}", (StoreContract, unittest.TestCase), {"kind": _kind})
