"""Cycle 22 W1: rollup, backfill, retention, store hooks (streamscope/reporting/rollup.py, store.py)."""
import threading
import time
import unittest

from cycle22 import helpers, synth
from streamscope.reporting import state as st
from streamscope.reporting.rollup import COLUMNS, Rollup

INPUTS = synth.DEFAULT_INPUTS[:3] + synth.DEFAULT_INPUTS[4:5]
DAY = 86400


class TimedLock:
    """Drop-in for Store.lock that records every hold: wall time and the holder's CPU time."""
    def __init__(self):
        self.inner = threading.Lock()
        self.wall: list[float] = []
        self.cpu: list[float] = []
        self.t = self.c = 0.0

    def __enter__(self):
        self.inner.acquire()
        self.t, self.c = time.perf_counter(), time.thread_time()

    def __exit__(self, *exc):
        self.wall.append(time.perf_counter() - self.t)
        self.cpu.append(time.thread_time() - self.c)
        self.inner.release()

    def acquire(self, *a, **k):
        return self.inner.acquire(*a, **k)

    def release(self):
        self.inner.release()


class RollupParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = helpers.Workdir()
        cls.end = 1_795_000_000 // 900 * 900
        cls.start = cls.end - 2 * DAY
        cls.spec = synth.generate(cls.work.path / "streamscope.db", cls.start, 2, INPUTS)
        cls.m, cls.svc = helpers.service(cls.work.path, synth.config_streams(INPUTS))
        cls.lock = TimedLock()
        cls.m.store.lock = cls.lock
        ru = cls.ru = cls.svc.rollup
        cls.t0 = cls.start + DAY + 7 * 900          # deployment quarter hour in the middle of the history
        ru.rs.set_meta({"backfill_until": cls.t0})
        now = cls.end + 3600
        # interrupt the backfill half way: a new Rollup resumes from the stored cursors
        for _ in range(40):
            ru.backfill_once(now)
        cls.ru2 = Rollup(cls.m.store, cls.svc._configured)
        while cls.ru2.backfill_once(now):
            pass
        cls.ru2.live(now, max_windows=1000)
        cls.now = now

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    def brute(self, sid):
        with self.m.store._reading() as db:
            rows = db.execute(f"SELECT {COLUMNS} FROM metrics WHERE stream_id=? ORDER BY ts", (sid,)).fetchall()
        lo = st.bucket_of(rows[0][0])
        hi = st.bucket_of(self.now - 90)
        return st.classify(rows, lo, hi, None, trailing_unknown=False), lo, hi  # inputs disabled in config

    def test_stored_intervals_equal_brute_force(self):
        stored = self.ru2.rs.intervals(0, 2e10)
        for inp in INPUTS:
            sid = inp["id"]
            w, lo, hi = self.brute(sid)
            mine = st.merge_touching(stored[sid])
            ref = st.merge_touching(w.intervals)
            self.assertEqual(len(mine), len(ref), sid)
            for a, b in zip(mine, ref):
                self.assertEqual(a[2], b[2])
                self.assertAlmostEqual(a[0], b[0], places=6)
                self.assertAlmostEqual(a[1], b[1], places=6)

    def test_counters_equal_brute_force(self):
        rows = self.ru2.rs.buckets(0, 2**40)
        for inp in INPUTS:
            sid = inp["id"]
            w, lo, hi = self.brute(sid)
            mine = [r for r in rows if r["stream_id"] == sid]
            for key in ("cc", "tei", "loss_ts", "br_n"):
                self.assertEqual(sum(r[key] for r in mine), sum(b[key] for b in w.buckets.values()), (sid, key))
            self.assertAlmostEqual(sum(r["errored_s"] for r in mine), sum(b["errored_s"] for b in w.buckets.values()), 3)
            self.assertAlmostEqual(sum(r["unknown_s"] for r in mine), w.seconds()["unknown"], 3)

    def test_alarms_scte_srt_folded(self):
        codes = self.ru2.rs.codes(0, 2**40)
        with self.m.store._reading() as db:
            n_alarms = db.execute("SELECT COUNT(*) FROM alarms WHERE ts < ?", (st.bucket_of(self.now - 90),)).fetchone()[0]
            n_scte = db.execute("SELECT COUNT(*) FROM scte35").fetchone()[0]
        self.assertEqual(sum(c[5] for c in codes if c[2] == "alarm"), n_alarms)
        self.assertEqual(sum(c[5] for c in codes if c[2] == "scte35"), n_scte)
        rows = self.ru2.rs.buckets(0, 2**40)
        self.assertTrue(any(r["srt_n"] for r in rows if r["stream_id"] == "hallmark"))

    def test_reasons_from_input_state_alarms(self):
        ivs = self.ru2.rs.intervals(0, 2e10)["hallmark"]
        reasons = {iv[3] for iv in ivs if iv[2] == "no_signal" and iv[1] - iv[0] >= 10}
        self.assertIn("SRT/RIST reconnecting", reasons)

    def test_lock_held_briefly(self):
        # design: < 20 ms; CI slack. The work done under the lock (CPU time) is bounded for every hold. The wall time is checked at
        # the 99th percentile: each hold ends in a commit, and on a shared CI disk a single commit can stall for hundreds of ms.
        self.assertGreater(len(self.lock.wall), 100)
        self.assertLess(max(self.lock.cpu), 0.05, "rollup must not work under Store.lock")
        self.assertLess(sorted(self.lock.wall)[int(len(self.lock.wall) * 0.99)], 0.05, "rollup must not hold Store.lock long")

    def test_backfill_state_done(self):
        state = self.ru2.backfill_state(self.now)
        self.assertTrue(state["done"])
        self.assertEqual(state["pct"], 100.0)


class StoreHooks(unittest.TestCase):
    def setUp(self):
        self.work = helpers.Workdir()
        self.m, self.svc = helpers.service(self.work.path, [helpers.stream("a"), helpers.stream("b")])
        t = 1_795_000_000 // 900 * 900
        helpers.insert_rows(self.m.store, [(t + i, sid, 5e6, 0, 0, 0, 0) for i in range(1, 2000) for sid in ("a", "b")])
        self.svc.rollup.rs.set_meta({"backfill_until": t})
        self.svc.rollup.live(t + 4000)
        self.t = t

    def tearDown(self):
        self.work.cleanup()

    def test_delete_stream_history_includes_report_rows(self):
        res = self.m.store.delete_stream_history("a")
        self.assertGreater(res["report_aggregates_deleted"]["rpt_15m"], 0)
        self.assertNotIn("a", self.svc.rs.intervals(0, 2e10))
        self.assertIn("b", self.svc.rs.intervals(0, 2e10))

    def test_clean_database_clears_aggregates_keeps_definitions(self):
        self.svc.save("definitions", {"definition": {"name": "Keep me"}})
        res = self.m.store.clean_database()
        self.assertIn("rpt_intervals", res["report_aggregates_deleted"])
        self.assertEqual(self.svc.rs.intervals(0, 2e10), {})
        self.assertEqual(len(self.svc.rs.docs("definitions")), 1)

    def test_tr101290_minute_accumulates(self):
        self.m.store.tr101290_minute("a", self.t + 10, {"CC_ERROR": (1, 4), "PTS_ERROR": (2, 0)})
        self.m.store.tr101290_minute("a", self.t + 70, {"CC_ERROR": (1, 3)})
        codes = [c for c in self.svc.rs.codes(0, 2**40) if c[2] == "tr101290"]
        self.assertEqual(codes, [("a", self.t, "tr101290", "CC_ERROR", 1, 7)])

    def test_batched_prune_and_report_retention(self):
        self.m.store.retention_days = 1
        out = self.m.store.prune_batched(["a", "b"], now=self.t + 3 * DAY, batch=500)
        self.assertEqual(out["metrics"], 2 * 1999)
        deleted = self.svc.rs.prune(self.t + 10 * DAY, self.t + 10 * DAY, batch=2)
        self.assertGreater(deleted["rpt_intervals"], 0)

    def test_source_history_changes(self):
        ru = self.svc.rollup
        self.assertEqual(ru.sync_sources(100.0), 2)
        self.assertEqual(ru.sync_sources(101.0), 0)
        self.m.settings["streams"][0]["enabled"] = False
        self.m.settings["streams"].pop(1)
        self.assertEqual(ru.sync_sources(102.0), 2)
        latest = ru.rs.latest_history()
        self.assertFalse(latest["a"]["enabled"])
        self.assertTrue(latest["b"]["removed"])


if __name__ == "__main__":
    unittest.main()


class IdleSamples(unittest.TestCase):
    """Design 3.1: failed / starting / connecting inputs store 0 b/s (no signal) instead of leaving a gap (unknown)."""

    def test_idle_samples(self):
        from streamscope.monitor import MonitorManager

        work = helpers.Workdir()
        self.addCleanup(work.cleanup)
        mm = MonitorManager.__new__(MonitorManager)
        mm.store = helpers.FakeManager(work.path).store
        mm._idle_since, mm._idle_failed = {}, set()

        class W:
            def __init__(self, status):
                self.status, self.stop_event = status, threading.Event()

            def state(self):
                return {"status": self.status, "metrics": {"cc_errors": 7, "packets": 99}}

        mm.workers = {"conn": W("connecting"), "run": W("running"), "fail": W("failed"), "restart": W("restarting")}
        self.assertEqual(mm.idle_samples(1000.0), 0)       # grace period
        self.assertEqual(mm.idle_samples(1004.0), 2)       # connecting + failed; restarting without a failure: unknown
        self.assertEqual(mm.idle_samples(1004.5), 0)       # at most one sample per ~2 s
        mm.workers["fail"].status = "restarting"
        mm.store.last_metric["fail"] = 0
        mm.store.last_metric["conn"] = 0
        self.assertEqual(mm.idle_samples(1007.0), 2)       # a restart after a failure stays no signal
        with mm.store._reading() as db:
            rows = db.execute("SELECT stream_id, bitrate_bps, cc_errors FROM metrics ORDER BY rowid").fetchall()
        self.assertEqual({r[0] for r in rows}, {"conn", "fail"})
        self.assertTrue(all(r[1] == 0 and r[2] == 7 for r in rows))
