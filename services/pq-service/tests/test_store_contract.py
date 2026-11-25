"""One contract suite, run against the in-memory fake and (when available) real PostgreSQL."""
from __future__ import annotations

import threading
import unittest

from pq_service.store import QUEUE_FULL, SCHEMA_VERSION, QueueFull

from .helpers import job_doc, make_store, pg_url


class StoreContract:
    kind = ""

    def setUp(self):
        self.s = make_store(self.kind)

    def tearDown(self):
        if hasattr(self.s, "drop"):
            self.s.drop()

    def add(self, n=1, base=1_700_000_000.0, **extra):
        docs = [job_doc(created=base + i, **extra) for i in range(n)]
        self.s.insert_jobs(docs)
        return [d["id"] for d in docs]

    def test_migrate_is_idempotent(self):
        self.assertEqual(self.s.migrate(), SCHEMA_VERSION)
        self.assertEqual(self.s.migrate(), SCHEMA_VERSION)

    def test_insert_list_get_delete(self):
        ids = self.add(3)
        self.assertEqual([d["id"] for d in self.s.list_docs()], ids[::-1])       # created desc
        self.assertEqual(self.s.get_doc(ids[1])["status"], "queued")
        self.assertIsNone(self.s.get_doc("0000000000-deadbeef"))
        self.assertEqual(self.s.delete(ids[1]), "queued")
        self.assertIsNone(self.s.delete(ids[1]))
        self.assertEqual(len(self.s.list_docs()), 2)

    def test_doc_roundtrip_is_exact_and_drops_cancel(self):
        doc = job_doc(created=1_700_000_000.5)
        self.s.insert_jobs([dict(doc, cancel=True)])
        self.assertEqual(self.s.get_doc(doc["id"]), doc)

    def test_queue_cap_and_atomicity(self):
        for i in range(4):
            self.add(10, base=1_700_000_000.0 + i * 100)
        with self.assertRaises(QueueFull) as ctx:
            self.add(1, base=1_800_000_000.0)
        self.assertEqual(str(ctx.exception), QUEUE_FULL)
        self.assertEqual(len(self.s.list_docs()), 40)
        # finished jobs do not count
        first = self.s.claim("p")
        first["status"] = "failed"
        self.s.save_from_worker(first, "p")
        self.add(1, base=1_800_000_000.0)

    def test_batch_over_cap_inserts_nothing(self):
        self.add(35)
        with self.assertRaises(QueueFull):
            self.s.insert_jobs([job_doc(created=1_800_000_000.0 + i) for i in range(6)])
        self.assertEqual(len(self.s.list_docs()), 35)

    def test_claim_is_fifo_and_marks_running(self):
        ids = self.add(3)
        doc = self.s.claim("pod-a")
        self.assertEqual(doc["id"], ids[0])
        self.assertEqual((doc["status"], doc["progress"]), ("running", 0.0))
        self.assertGreater(doc["started"], 1_000_000_000)
        self.assertEqual(self.s.active_statuses()[ids[0]], {"status": "running"})
        self.assertEqual(self.s.claim("pod-b")["id"], ids[1])
        self.assertEqual(self.s.claim("pod-b")["id"], ids[2])
        self.assertIsNone(self.s.claim("pod-b"))

    def test_concurrent_claims_never_share_a_job(self):
        ids = self.add(5)
        got, barrier = [], threading.Barrier(10)

        def grab(n):
            barrier.wait()
            doc = self.s.claim(f"pod-{n}")
            if doc:
                got.append(doc["id"])
        threads = [threading.Thread(target=grab, args=(n,)) for n in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(got), sorted(ids))        # 5 jobs, each claimed exactly once

    def test_heartbeat_owner_progress_and_cancel_signal(self):
        [jid] = self.add(1)
        self.s.claim("pod-a")
        self.assertTrue(self.s.heartbeat(jid, "pod-a", 0.25))
        self.assertEqual(self.s.get_doc(jid)["progress"], 0.25)
        self.assertFalse(self.s.heartbeat(jid, "pod-b", 0.5))        # not the owner
        self.s.delete(jid)
        self.assertFalse(self.s.heartbeat(jid, "pod-a", 0.5))        # deleted -> cancel

    def test_save_from_worker_requires_ownership(self):
        [jid] = self.add(1)
        doc = self.s.claim("pod-a")
        doc.update(status="complete", progress=1.0, finished=1.0, summary={"vmaf": 95.0}, cancel=True)
        self.assertFalse(self.s.save_from_worker(doc, "pod-b"))
        self.assertTrue(self.s.save_from_worker(doc, "pod-a"))
        stored = self.s.get_doc(jid)
        self.assertEqual((stored["status"], stored["summary"]), ("complete", {"vmaf": 95.0}))
        self.assertNotIn("cancel", stored)
        self.assertNotIn(jid, self.s.active_statuses())
        self.s.delete(jid)
        self.assertFalse(self.s.save_from_worker(doc, "pod-a"))      # deleted meanwhile

    def test_requeue_via_save_clears_ownership(self):
        [jid] = self.add(1)
        doc = self.s.claim("pod-a")
        doc.update(status="queued", progress=0.0)
        self.assertTrue(self.s.save_from_worker(doc, "pod-a"))
        self.assertFalse(self.s.heartbeat(jid, "pod-a", 0.1))
        self.assertEqual(self.s.claim("pod-b")["id"], jid)
        self.assertEqual(self.s.attempts(jid), 0)                    # SIGTERM re-queue is not a failed attempt

    def test_release(self):
        [jid] = self.add(1)
        self.s.claim("pod-a")
        self.assertFalse(self.s.release(jid, "pod-b"))
        self.assertTrue(self.s.release(jid, "pod-a"))
        self.assertEqual(self.s.get_doc(jid)["status"], "queued")
        self.assertFalse(self.s.release(jid, "pod-a"))

    # ---- cycle 28 W3: live ETA fields, attempt, history
    LIVE = {"stage": "score", "stage_started": 1_800_000_100.5, "frames_done": 250, "frames_total": 6190}

    def test_heartbeat_merges_live_fields_and_keeps_other_keys(self):
        [jid] = self.add(1)
        self.s.claim("pod-a")
        self.assertTrue(self.s.heartbeat(jid, "pod-a", 0.5, dict(self.LIVE)))
        doc = self.s.get_doc(jid)
        self.assertEqual({k: doc[k] for k in self.LIVE}, self.LIVE)
        self.assertEqual((doc["progress"], doc["status"], doc["model"], doc["attempt"]), (0.5, "running", "hd", 1))
        # an old worker (no fields) or None values do not wipe or add keys
        self.assertTrue(self.s.heartbeat(jid, "pod-a", 0.6))
        self.assertTrue(self.s.heartbeat(jid, "pod-a", 0.7, {"stage": None, "frames_done": None}))
        doc = self.s.get_doc(jid)
        self.assertEqual((doc["progress"], doc["stage"], doc["frames_done"]), (0.7, "score", 250))

    def test_old_worker_heartbeat_adds_no_keys(self):
        [jid] = self.add(1)
        before = self.s.claim("pod-a")
        self.assertTrue(self.s.heartbeat(jid, "pod-a", 0.3))
        after = self.s.get_doc(jid)
        self.assertEqual(set(after) - set(before), set())
        self.assertEqual(after["progress"], 0.3)

    def test_claim_and_requeue_clear_live_fields_and_count_attempts(self):
        [jid] = self.add(1)
        self.assertEqual(self.s.claim("pod-a")["attempt"], 1)
        self.s.heartbeat(jid, "pod-a", 0.5, dict(self.LIVE))
        self.s.age_heartbeat(jid, 100)
        self.assertEqual(self.s.reap(90, 3), ([jid], []))
        doc = self.s.get_doc(jid)
        self.assertEqual((doc["status"], doc["progress"]), ("queued", 0.0))
        for key in list(self.LIVE) + ["attempt"]:
            self.assertNotIn(key, doc)
        self.assertEqual(self.s.claim("pod-b")["attempt"], 2)
        self.s.heartbeat(jid, "pod-b", 0.2, dict(self.LIVE))
        self.assertTrue(self.s.release(jid, "pod-b"))              # SIGTERM give-back: also clears
        for key in list(self.LIVE) + ["attempt"]:
            self.assertNotIn(key, self.s.get_doc(jid))
        self.assertEqual(self.s.claim("pod-c")["attempt"], 2)      # release is not an attempt

    def test_history_is_newest_first_and_matches_model_and_extended(self):
        def done(i, model="hd", extended=False, timings=True, **kw):
            [jid] = self.add(1, base=1_700_000_000.0 + i, model=model, extended=extended)
            doc = self.s.claim("pod-x")
            doc.update(status="complete", progress=1.0, finished=1_700_001_000.0 + i, **kw)
            if timings:
                doc["timings"] = {"score_fps": 1.0 + i}
            self.assertTrue(self.s.save_from_worker(doc, "pod-x"))
        for i in range(5):
            done(i)
        done(10, model="4k")
        done(11, extended=True)
        done(12, timings=False)
        self.assertEqual([t["timings"]["score_fps"] for t in self.s.history("hd", False)], [5.0, 4.0, 3.0, 2.0, 1.0])
        self.assertEqual([t["timings"]["score_fps"] for t in self.s.history("hd", False, 2)], [5.0, 4.0])
        self.assertEqual([t["timings"]["score_fps"] for t in self.s.history("4k", False)], [11.0])
        self.assertEqual([t["timings"]["score_fps"] for t in self.s.history("hd", True)], [12.0])

    def test_reaper_ignores_fresh_and_non_running(self):
        ids = self.add(2)
        self.s.claim("pod-a")
        self.s.age_heartbeat(ids[0], 30)
        self.assertEqual(self.s.reap(90, 3), ([], []))
        self.assertEqual(self.s.get_doc(ids[1])["status"], "queued")

    def test_reaper_requeues_then_fails_after_max_attempts(self):
        [jid] = self.add(1)
        for attempt in (1, 2):
            self.s.claim(f"pod-{attempt}")
            self.s.heartbeat(jid, f"pod-{attempt}", 0.7)
            self.s.age_heartbeat(jid, 120)
            self.assertEqual(self.s.reap(90, 3), ([jid], []))
            doc = self.s.get_doc(jid)
            self.assertEqual((doc["status"], doc["progress"]), ("queued", 0.0))
            self.assertEqual(self.s.attempts(jid), attempt)
            self.assertFalse(self.s.heartbeat(jid, f"pod-{attempt}", 0.9))   # the dead worker lost it
        self.s.claim("pod-3")
        self.s.age_heartbeat(jid, 120)
        self.assertEqual(self.s.reap(90, 3), ([], [jid]))
        doc = self.s.get_doc(jid)
        self.assertEqual(doc["status"], "failed")
        self.assertEqual(doc["error"], "the comparison worker stopped unexpectedly 3 times")
        self.assertIn("finished", doc)
        self.assertIsNone(self.s.claim("pod-4"))
        self.assertEqual(self.s.reap(90, 3), ([], []))                     # idempotent

    def test_reaper_two_concurrent_runs_requeue_once(self):
        [jid] = self.add(1)
        self.s.claim("pod-a")
        self.s.age_heartbeat(jid, 120)
        results = []
        barrier = threading.Barrier(4)

        def go():
            barrier.wait()
            results.append(self.s.reap(90, 3))
        threads = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(len(r[0]) for r in results), 1)
        self.assertEqual(self.s.attempts(jid), 1)


    # ------------------------------------------------------------------ comparison sets (cycle 20 W4)
    def test_batches(self):
        a = self.add(2, batch="1700000000-aaaaaaaa", batch_name="Set A")
        b = self.add(1, base=1_700_000_100.0, batch="1700000100-bbbbbbbb", batch_name="")
        self.add(1, base=1_700_000_200.0)                                   # old job: no batch
        self.assertEqual(self.s.batch_name("1700000000-aaaaaaaa"), "Set A")
        self.assertEqual(self.s.batch_name("1700000100-bbbbbbbb"), "")
        self.assertIsNone(self.s.batch_name("1234567890-deadbeef"))
        self.assertEqual(self.s.batch_ids("1700000000-aaaaaaaa"), sorted(a))
        self.assertEqual(self.s.rename_batch("1700000000-aaaaaaaa", "Renamed"), sorted(a))
        self.assertEqual(self.s.rename_batch("1234567890-deadbeef", "x"), [])
        self.assertEqual({self.s.get_doc(i)["batch_name"] for i in a}, {"Renamed"})
        self.assertEqual(self.s.get_doc(b[0])["batch_name"], "")

    def test_rename_while_running_survives_the_final_save(self):
        [jid] = self.add(1, batch="1700000000-aaaaaaaa", batch_name="Old")
        job = self.s.claim("pod-a")
        self.s.rename_batch("1700000000-aaaaaaaa", "New")
        job.update(status="complete", progress=1.0, finished=2.0)          # worker still holds "Old"
        self.assertTrue(self.s.save_from_worker(job, "pod-a"))
        doc = self.s.get_doc(jid)
        self.assertEqual((doc["status"], doc["batch_name"], doc["finished"]), ("complete", "New", 2.0))

    def test_active_using(self):
        [q] = self.add(1)
        [r] = self.add(1, base=1_700_000_100.0)
        ref = "/var/lib/streamscope/pq/ref.mov"
        self.assertEqual(self.s.active_using([ref]), sorted([q, r]))
        self.assertEqual(self.s.active_using(["/var/lib/streamscope/pq/out.mov", "/nope"]), sorted([q, r]))
        job = self.s.claim("pod-a")
        job.update(status="failed", finished=1.0)
        self.s.save_from_worker(job, "pod-a")
        self.assertEqual(self.s.active_using([ref]), [r if job["id"] == q else q])
        self.assertEqual(self.s.active_using(["/nope"]), [])

class MemoryContract(StoreContract, unittest.TestCase):
    kind = "memory"


@unittest.skipUnless(pg_url(), "no PostgreSQL (set PQ_TEST_DB_URL or pip install pgserver)")
class PgContract(StoreContract, unittest.TestCase):
    kind = "pg"


if __name__ == "__main__":
    unittest.main()
