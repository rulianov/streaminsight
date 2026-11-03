"""One contract suite, run against the in-memory fake and (when available) real PostgreSQL."""
from __future__ import annotations

import threading
import unittest

from .helpers import fake_key, make_store, pg_url, store_kinds

A1, A2, A3, C1 = fake_key("a1"), fake_key("a2"), fake_key("a3"), fake_key("c1")
AU1, AU2 = fake_key("au1", 40), fake_key("au2", 40)
MEDIA_DOC = lambda key, task: {"key": key, "task": task, "status": "queued", "progress": 0}
AUDIO_DOC = lambda key: {"status": "running", "progress": 0.0, "key": key}


class StoreContract:
    kind = ""

    def setUp(self):
        self.s = make_store(self.kind)

    def tearDown(self):
        if hasattr(self.s, "drop"):
            self.s.drop()

    def media(self, key, task="align"):
        with self.s.locked("m") as tx:
            return tx.upsert(key, task, {"a": "x", "cache_dir": "/c"}, MEDIA_DOC(key, task))

    def audio(self, key):
        with self.s.locked("a") as tx:
            return tx.upsert(key, "audio", {"path": "/p"}, AUDIO_DOC(key))

    def test_migrate_is_idempotent(self):
        self.assertEqual(self.s.migrate(), 1)
        self.assertEqual(self.s.migrate(), 1)

    def test_upsert_row_and_doc(self):
        self.assertTrue(self.media(A1, "captions"))
        self.assertEqual(self.s.get_doc(A1), MEDIA_DOC(A1, "captions"))
        with self.s.locked("m") as tx:
            row = tx.row(A1)
            self.assertEqual((row["task"], row["status"]), ("captions", "queued"))
            self.assertIsNone(tx.row(A2))
        self.assertIsNone(self.s.get_doc(A2))

    def test_upsert_does_not_replace_active_but_replaces_finished(self):
        self.assertTrue(self.media(A1))
        self.assertFalse(self.media(A1))                              # queued
        job = self.s.claim("p", ("align", "captions"))
        self.assertFalse(self.media(A1))                              # running
        self.assertTrue(self.s.complete(job["key"], "p"))
        self.assertTrue(self.media(A1))                               # complete -> re-run
        self.assertEqual(self.s.get_doc(A1), MEDIA_DOC(A1, "align"))
        job = self.s.claim("p", ("align",))
        self.assertTrue(self.s.fail(A1, "p", "boom"))
        self.assertTrue(self.media(A1))                               # failed -> re-run
        self.assertEqual(self.s.attempts(A1), 0)

    def test_active_media_counts_only_queued_and_running_media_jobs(self):
        self.media(A1); self.media(C1, "captions"); self.media(A2); self.audio(AU1)
        with self.s.locked("m") as tx:
            self.assertEqual(tx.active_media(), 3)
        job = self.s.claim("p", ("align", "captions"))
        self.s.complete(job["key"], "p")
        with self.s.locked("m") as tx:
            self.assertEqual(tx.active_media(), 2)

    def test_claim_filters_by_class_and_is_fifo(self):
        self.media(A1); self.audio(AU1); self.media(C1, "captions"); self.audio(AU2)
        self.assertIsNone(self.s.claim("p", ("nothing",)))
        j1 = self.s.claim("p", ("align", "captions"))
        j2 = self.s.claim("p", ("align", "captions"))
        self.assertEqual((j1["key"], j1["task"]), (A1, "align"))
        self.assertEqual((j2["key"], j2["task"]), (C1, "captions"))
        self.assertEqual(j1["params"], {"a": "x", "cache_dir": "/c"})
        self.assertEqual(j1["doc"]["status"], "running")
        self.assertIsNone(self.s.claim("p", ("align", "captions")))
        a1 = self.s.claim("p", ("audio",))
        self.assertEqual((a1["key"], a1["params"]), (AU1, {"path": "/p"}))
        self.assertEqual(a1["doc"], AUDIO_DOC(AU1))                  # audio doc stays "running" (never "queued")
        self.assertEqual(self.s.status_of(AU1), "running")

    def test_claim_race_hands_each_job_to_one_worker(self):
        for i in range(6):
            self.media(fake_key(f"r{i}"))
        got, lock = [], threading.Lock()

        def grab(n):
            job = self.s.claim(f"pod{n}", ("align",))
            with lock:
                got.append(job["key"] if job else None)
        threads = [threading.Thread(target=grab, args=(n,)) for n in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        keys = [k for k in got if k]
        self.assertEqual((len(keys), len(set(keys))), (6, 6))

    def test_heartbeat_updates_progress_and_checks_ownership(self):
        self.media(A1)
        self.s.claim("p", ("align",))
        self.assertTrue(self.s.heartbeat(A1, "p", 0.42))
        self.assertEqual(self.s.get_doc(A1)["progress"], 0.42)
        self.assertFalse(self.s.heartbeat(A1, "other", 0.5))
        self.assertFalse(self.s.heartbeat(A2, "p", 0.5))

    def test_complete_and_fail_set_the_legacy_doc_fields(self):
        self.media(A1); self.audio(AU1)
        self.s.claim("p", ("align",)); self.s.claim("p", ("audio",))
        self.assertTrue(self.s.complete(A1, "p"))
        self.assertEqual(self.s.get_doc(A1), {"key": A1, "task": "align", "status": "complete", "progress": 1})
        self.assertFalse(self.s.complete(A1, "p"))                   # no longer running
        self.assertTrue(self.s.fail(AU1, "p", "ffmpeg died"))
        self.assertEqual(self.s.get_doc(AU1), {"status": "failed", "progress": 0.0, "key": AU1, "error": "ffmpeg died"})

    def test_complete_by_a_stranger_changes_nothing(self):
        self.media(A1)
        self.s.claim("p", ("align",))
        self.assertFalse(self.s.complete(A1, "other"))
        self.assertFalse(self.s.fail(A1, "other", "x"))
        self.assertEqual(self.s.get_doc(A1)["status"], "running")

    def test_release_requeues_without_counting_an_attempt(self):
        self.media(A1); self.audio(AU1)
        self.s.claim("p", ("align",)); self.s.claim("p", ("audio",))
        self.s.heartbeat(A1, "p", 0.7); self.s.heartbeat(AU1, "p", 0.7)
        self.assertTrue(self.s.release(A1, "p"))
        self.assertTrue(self.s.release(AU1, "p"))
        self.assertFalse(self.s.release(A1, "p"))
        self.assertEqual(self.s.get_doc(A1), MEDIA_DOC(A1, "align"))
        self.assertEqual(self.s.get_doc(AU1), AUDIO_DOC(AU1))        # audio doc stays "running"
        self.assertEqual((self.s.status_of(A1), self.s.status_of(AU1), self.s.attempts(A1)), ("queued", "queued", 0))
        self.assertIsNotNone(self.s.claim("q", ("align",)))

    def test_reap_requeues_then_fails_on_the_last_attempt(self):
        self.media(A1); self.audio(AU1)
        for attempt in (1, 2):
            self.s.claim("p", ("align",)); self.s.claim("p", ("audio",))
            self.assertEqual(self.s.reap(90, 3), ([], []))           # fresh heartbeat: untouched
            self.s.age_heartbeat(A1, 120); self.s.age_heartbeat(AU1, 120)
            requeued, failed = self.s.reap(90, 3)
            self.assertEqual((sorted(requeued), failed), (sorted([A1, AU1]), []))
            self.assertEqual(self.s.attempts(A1), attempt)
            self.assertEqual(self.s.get_doc(A1)["status"], "queued")
            self.assertEqual(self.s.get_doc(AU1)["status"], "running")
        self.s.claim("p", ("align",)); self.s.claim("p", ("audio",))
        self.s.age_heartbeat(A1, 120); self.s.age_heartbeat(AU1, 120)
        requeued, failed = self.s.reap(90, 3)
        self.assertEqual((requeued, sorted(failed)), ([], sorted([A1, AU1])))
        self.assertEqual(self.s.get_doc(A1)["error"], "the media worker stopped unexpectedly 3 times")
        self.assertEqual(self.s.get_doc(A1)["status"], "failed")
        self.assertEqual(self.s.get_doc(AU1)["status"], "failed")
        self.assertEqual(self.s.reap(90, 3), ([], []))

    def test_reaped_worker_can_no_longer_complete(self):
        self.media(A1)
        self.s.claim("p", ("align",))
        self.s.age_heartbeat(A1, 120)
        self.s.reap(90, 3)
        self.assertFalse(self.s.heartbeat(A1, "p", 0.5))
        self.assertFalse(self.s.complete(A1, "p"))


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
                tx.upsert("nothex", "align", {}, {})

    def test_task_check_constraint(self):
        import psycopg
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.s.locked("m") as tx:
                tx.upsert(A1, "other", {}, {})

    def test_advisory_lock_serialises_the_queue_limit(self):
        """Two API replicas racing on the limit of 4: exactly 4 get in."""
        ok, lock = [], threading.Lock()

        def submit(i):
            key = fake_key(f"race{i}")
            with self.s.locked("media-batch:media") as tx:
                if tx.active_media() < 4:
                    tx.upsert(key, "align", {}, MEDIA_DOC(key, "align"))
                    with lock:
                        ok.append(key)
        threads = [threading.Thread(target=submit, args=(i,)) for i in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(ok), 4)


for _kind in store_kinds():
    globals()[f"Store_{_kind}"] = type(f"Store_{_kind}", (StoreContract, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
