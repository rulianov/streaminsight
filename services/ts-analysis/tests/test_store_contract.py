"""One contract suite, run against the in-memory fake and (when available) real PostgreSQL."""
from __future__ import annotations

import threading
import time
import unittest

from ts_analysis.store import REAPED_TEXT

from .helpers import make_store, pg_url, store_kinds

EV = lambda n: [("si.v1.scte35.event", f"m/{n}", f"payload-{n}")]


class StoreContract:
    kind = ""

    def setUp(self):
        self.s = make_store(self.kind)

    def tearDown(self):
        if hasattr(self.s, "drop"):
            self.s.drop()

    def test_migrate_is_idempotent(self):
        self.assertEqual(self.s.migrate(), 1)
        self.assertEqual(self.s.migrate(), 1)

    def test_first_id_is_at_least_the_base(self):
        self.assertGreaterEqual(self.s.create("/a.ts"), 1_000_000)
        s2 = make_store(self.kind, id_base=2_000_000)
        try:
            s2.migrate()
            self.assertGreaterEqual(s2.create("/a.ts"), 2_000_000)
        finally:
            if hasattr(s2, "drop"):
                s2.drop()

    def test_ids_increase(self):
        a, b = self.s.create("/a.ts"), self.s.create("/b.ts")
        self.assertEqual(b, a + 1)

    def test_queued_is_exposed_as_running_with_progress_zero(self):
        i = self.s.create("/a.ts", ts=10.0)
        [row] = self.s.rows(None, 10)
        self.assertEqual((row["id"], row["ts"], row["path"], row["status"], row["error"], row["progress"]),
                         (i, 10.0, "/a.ts", "running", None, 0.0))
        self.assertEqual(self.s.get(i)["status"], "running")
        self.s.claim("p")
        self.s.heartbeat(i, "p", 0.4)
        self.assertEqual(self.s.rows(None, 1)[0]["progress"], 0.4)

    def test_rows_order_since_and_limit(self):
        a = self.s.create("/a", ts=1.0); b = self.s.create("/b", ts=3.0); c = self.s.create("/c", ts=3.0)
        self.assertEqual([r["id"] for r in self.s.rows(None, 10)], [c, b, a])     # ts desc, id desc
        self.assertEqual([r["id"] for r in self.s.rows(None, 2)], [c, b])
        self.assertEqual(self.s.rows(None, 0), [])
        self.assertEqual(len(self.s.rows(None, -1)), 3)                            # negative = no limit
        self.assertEqual([r["id"] for r in self.s.rows(3.0, 10)], [c, b])
        self.assertEqual(len(self.s.rows(0, 10)), 3)                               # since=0 is no filter

    def test_claim_is_fifo_and_counts_an_attempt(self):
        a = self.s.create("/a"); b = self.s.create("/b")
        first = self.s.claim("p")
        self.assertEqual((first["id"], first["path"]), (a, "/a"))
        self.assertEqual(first["created_ms"], self.s.claim_created_ms(a))
        self.assertEqual(self.s.claim("p")["id"], b)
        self.assertIsNone(self.s.claim("p"))
        self.assertEqual((self.s.attempts(a), self.s.status_of(a)), (1, "running"))

    def test_claim_race_hands_each_row_to_one_worker(self):
        for i in range(6):
            self.s.create(f"/r{i}")
        got, lock = [], threading.Lock()

        def grab(n):
            job = self.s.claim(f"pod{n}")
            with lock:
                got.append(job["id"] if job else None)
        threads = [threading.Thread(target=grab, args=(n,)) for n in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        ids = [g for g in got if g]
        self.assertEqual((len(ids), len(set(ids))), (6, 6))

    def test_heartbeat_checks_ownership(self):
        i = self.s.create("/a")
        self.s.claim("p")
        self.assertTrue(self.s.heartbeat(i, "p", 0.42))
        self.assertFalse(self.s.heartbeat(i, "other", 0.5))
        self.assertFalse(self.s.heartbeat(i + 99, "p", 0.5))

    def test_complete_stores_the_text_and_the_outbox_rows_atomically(self):
        i = self.s.create("/a")
        self.s.claim("p")
        text = '{"b": 1, "a": {"z": 1, "y": 2}}'                                    # key order and spacing kept
        self.assertTrue(self.s.complete(i, "p", text, EV(1) + EV(2)))
        row = self.s.get(i)
        self.assertEqual((row["status"], row["result"], row["error"]), ("complete", text, None))
        self.assertEqual(self.s.outbox_count(), 2)
        self.assertFalse(self.s.complete(i, "p", text, EV(3)))                     # no longer running: nothing written
        self.assertEqual(self.s.outbox_count(), 2)
        self.assertIsNone(self.s.rows(None, 1)[0]["progress"])

    def test_fail_and_stranger_changes_nothing(self):
        i = self.s.create("/a")
        self.s.claim("p")
        self.assertFalse(self.s.fail(i, "other", "x", EV(1)))
        self.assertFalse(self.s.complete(i, "other", "{}", EV(1)))
        self.assertEqual((self.s.status_of(i), self.s.outbox_count()), ("running", 0))
        self.assertTrue(self.s.fail(i, "p", "boom", EV(1)))
        row = self.s.get(i)
        self.assertEqual((row["status"], row["error"], row["result"]), ("failed", "boom", None))

    def test_release_requeues_without_counting_an_attempt(self):
        i = self.s.create("/a")
        self.s.claim("p")
        self.s.heartbeat(i, "p", 0.7)
        self.assertTrue(self.s.release(i, "p"))
        self.assertFalse(self.s.release(i, "p"))
        self.assertEqual((self.s.status_of(i), self.s.attempts(i)), ("queued", 0))
        self.assertEqual(self.s.rows(None, 1)[0]["progress"], 0.0)
        self.assertEqual(self.s.claim("q")["id"], i)

    def test_reap_requeues_then_fails_after_max_attempts(self):
        i = self.s.create("/a")
        done = lambda aid, path, err: [("si.v1.analysis.done", f"done/{aid}", err)]
        for attempt in (1, 2):
            self.s.claim("p")
            self.assertEqual(self.s.reap(90, 3, done), ([], []))                    # fresh heartbeat: untouched
            self.s.age_heartbeat(i, 120)
            self.assertEqual(self.s.reap(90, 3, done), ([i], []))
            self.assertEqual((self.s.attempts(i), self.s.status_of(i)), (attempt, "queued"))
        self.s.claim("p")
        self.s.age_heartbeat(i, 120)
        self.assertEqual(self.s.reap(90, 3, done), ([], [i]))
        row = self.s.get(i)
        self.assertEqual((row["status"], row["error"], row["result"]), ("failed", REAPED_TEXT, None))
        self.assertEqual(REAPED_TEXT, "Service restarted before analysis completed")
        self.assertEqual(self.s.outbox_count(), 1)                                  # analysis.done for the failure
        self.assertEqual(self.s.reap(90, 3, done), ([], []))

    def test_reaped_worker_can_no_longer_complete(self):
        i = self.s.create("/a")
        self.s.claim("p")
        self.s.age_heartbeat(i, 120)
        self.s.reap(90, 3)
        self.assertFalse(self.s.heartbeat(i, "p", 0.5))
        self.assertFalse(self.s.complete(i, "p", "{}", EV(1)))

    def test_delete_one_and_all(self):
        a = self.s.create("/a"); b = self.s.create("/b")
        self.assertEqual(self.s.delete_one(a), "active")                             # queued
        self.s.claim("p")
        self.assertEqual(self.s.delete_one(a), "active")                             # running
        self.s.complete(a, "p", "{}", EV(1))
        self.assertEqual(self.s.delete_one(a), "deleted")
        self.assertEqual(self.s.delete_one(a), "missing")
        self.assertEqual(self.s.active_count(), 1)
        self.s.claim("p"); self.s.complete(b, "p", "{}", [])
        self.assertEqual(self.s.delete_all(), 1)
        self.assertEqual((self.s.rows(None, -1), self.s.outbox_count()), ([], 0))

    def test_active_filters(self):
        a = self.s.create("/a"); b = self.s.create("/b"); c = self.s.create("/c")
        self.s.claim("p")
        self.assertEqual([r["id"] for r in self.s.active()], [a, b, c])
        self.assertEqual([(r["id"], r["status"]) for r in self.s.active("running")], [(a, "running")])
        self.assertEqual([r["id"] for r in self.s.active("queued")], [b, c])
        self.assertEqual([r["id"] for r in self.s.active(path="/b")], [b])
        self.assertEqual(self.s.active(path="/none"), [])
        self.s.complete(a, "p", "{}", [])
        self.assertEqual(self.s.active(path="/a"), [])

    def test_prune_removes_old_finished_rows_only(self):
        old = time.time() - 40 * 86400
        a = self.s.seed(old, "/a", "complete", "{}"); b = self.s.seed(old, "/b", "running"); c = self.s.seed(time.time(), "/c", "failed")
        self.assertEqual(self.s.prune(30), 1)
        self.assertIsNone(self.s.get(a))
        self.assertIsNotNone(self.s.get(b))
        self.assertIsNotNone(self.s.get(c))

    def test_outbox_run_publishes_in_order_deletes_acked_and_stops_at_first_error(self):
        i = self.s.create("/a")
        self.s.claim("p")
        self.s.complete(i, "p", "{}", EV(1) + EV(2) + EV(3))
        seen = []

        def flaky(subject, msg_id, payload):
            if msg_id == "m/2" and not seen.count("boom"):
                seen.append("boom")
                raise RuntimeError("nats down")
            seen.append(msg_id)
        sent, err = self.s.outbox_run(flaky)
        self.assertEqual((sent, str(err), seen), (1, "nats down", ["m/1", "boom"]))
        self.assertEqual(self.s.outbox_count(), 2)
        sent, err = self.s.outbox_run(flaky)
        self.assertEqual((sent, err, seen[2:]), (2, None, ["m/2", "m/3"]))
        self.assertEqual(self.s.outbox_run(flaky), (0, None))

    def test_duplicate_msg_id_is_ignored_in_the_outbox(self):
        i = self.s.create("/a"); j = self.s.create("/b")
        self.s.claim("p"); self.s.claim("p")
        self.s.complete(i, "p", "{}", EV(1))
        self.s.complete(j, "p", "{}", EV(1))
        self.assertEqual(self.s.outbox_count(), 1)


@unittest.skipUnless(pg_url(), "PostgreSQL not available")
class PgOnly(unittest.TestCase):
    def setUp(self):
        self.s = make_store("pg")

    def tearDown(self):
        self.s.drop()

    def test_status_check_constraint(self):
        import psycopg
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.s.seed(1.0, "/a", "weird")

    def test_report_is_text_not_jsonb(self):
        """jsonb would reorder keys; text keeps json.dumps's order and spacing."""
        i = self.s.create("/a")
        self.s.claim("p")
        text = '{"zz": 1, "a": [1, 2], "m": {"b": 1, "a": 2}}'
        self.s.complete(i, "p", text, [])
        self.assertEqual(self.s.get(i)["result"], text)
        with self.s._conn() as conn:
            self.assertEqual(conn.execute("SELECT pg_typeof(result)::text FROM analyses WHERE id=%s", (i,)).fetchone()[0], "text")

    def test_migrate_does_not_restart_the_identity_of_a_used_table(self):
        i = self.s.create("/a")
        self.s.migrate()
        self.assertEqual(self.s.create("/b"), i + 1)

    def test_ids_are_never_reused_after_the_table_is_emptied(self):
        """F1: the identity is the persistent high-water mark; migrate on an empty table must not restart it at the base."""
        a, b = self.s.create("/a"), self.s.create("/b")
        self.s.claim("p"); self.s.claim("p")
        self.s.complete(a, "p", "{}", []); self.s.complete(b, "p", "{}", [])
        self.assertEqual(self.s.delete_all(), 2)
        self.s.migrate()
        self.assertEqual(self.s.create("/c"), b + 1)

    def test_migrate_still_raises_an_empty_unused_sequence_to_a_higher_base(self):
        i = self.s.create("/a")
        self.s.claim("p"); self.s.complete(i, "p", "{}", []); self.s.delete_all()
        self.s.id_base = i + 1000
        self.s.migrate()
        self.assertEqual(self.s.create("/x"), i + 1000)

    def test_reaper_lock_is_exclusive(self):
        """While another transaction holds the advisory lock, reap does nothing (returns None)."""
        with self.s._conn() as holder, holder.transaction():
            holder.execute("SELECT pg_advisory_xact_lock(hashtext('ts-analysis:reaper'))")
            self.assertIsNone(self.s.reap(90, 3))
        self.assertEqual(self.s.reap(90, 3), ([], []))

    def test_outbox_rows_are_not_shared_between_concurrent_publishers(self):
        i = self.s.create("/a")
        self.s.claim("p")
        self.s.complete(i, "p", "{}", EV(1) + EV(2))
        started, release, results = threading.Event(), threading.Event(), []

        def slow(subject, msg_id, payload):
            started.set()
            release.wait(5)

        t = threading.Thread(target=lambda: results.append(self.s.outbox_run(slow)))
        t.start()
        started.wait(5)
        got = []
        self.assertEqual(self.s.outbox_run(lambda s, m, p: got.append(m)), (0, None))   # rows are locked by the first
        release.set()
        t.join()
        self.assertEqual((results[0][0], got, self.s.outbox_count()), (2, [], 0))


for _kind in store_kinds():
    globals()[f"Store_{_kind}"] = type(f"Store_{_kind}", (StoreContract, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
