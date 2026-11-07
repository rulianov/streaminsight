"""Writer rules on PostgreSQL (design 2.3): shadow, inactive, handover overlap, window, redelivery, rejects, SRT accumulation identical to
Store.srt_metric, legacy srt upserts, sync repairs, rollback safety. Needs MS_TEST_DB_URL."""
from __future__ import annotations

import random
import tempfile
import time
import unittest
from pathlib import Path

import psycopg

from metrics_service import schema as S
from metrics_service.applier import Applier, srt_apply, srt_point
from metrics_service.partitions import Partitions

from .helpers import PG_URL, partitions_for, scratch_store

ROW = {"bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0}
NOW = float(int(time.time()))


def sample(seq, sid, ts, origin=2, active=True, boot="b1", srt=None, **row):
    return {"op": "sample", "seq": seq, "source_id": sid, "origin": origin, "ts": ts, "row": {**ROW, **row}, "srt": srt, "active": active, "boot": boot}


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Applying(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()
        self.ap = Applier(self.store, partitions_for(self.store))

    def tearDown(self):
        self.ap.reset()
        self.store.close_pool()
        self.store.drop_schema()

    def count(self, table="samples_1s", where="true"):
        with self.store._conn() as c:
            return c.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0]

    def test_inserts_cursor_and_redelivery(self):
        res = self.ap.apply_batch([sample(1, "A", NOW), sample(2, "A", NOW + 1)], 2)
        self.assertEqual((res.samples, res.last_seq, self.store.last_seq()), (2, 2, 2))
        res = self.ap.apply_batch([sample(1, "A", NOW), sample(2, "A", NOW + 1), sample(3, "A", NOW + 2)], 3)
        self.assertEqual((res.redelivered, res.samples), (2, 1))
        self.assertEqual(self.count(), 3)

    def test_same_key_twice_in_one_batch_and_across_batches(self):
        self.ap.apply_batch([sample(1, "A", NOW), sample(2, "A", NOW)], 2)
        self.ap.apply_batch([sample(3, "A", NOW)], 3)
        self.assertEqual(self.count(), 1)

    def test_shadow_and_inactive_are_not_stored(self):
        res = self.ap.apply_batch([{"op": "shadow", "seq": 1}, sample(2, "A", NOW, active=False)], 2)
        self.assertEqual((res.shadow, res.inactive, self.count()), (1, 1, 0))

    def test_handover_overlap_rule(self):
        self.ap.apply_batch([sample(1, "A", NOW, boot="b1"), sample(2, "A", NOW + 1, boot="b1")], 2)
        res = self.ap.apply_batch([sample(3, "A", NOW + 1.3, boot="b2"), sample(4, "A", NOW + 2, boot="b1"), sample(5, "A", NOW + 2.2, boot="b2"),
                                   sample(6, "A", NOW + 3, boot="b2"), sample(7, "A", NOW + 4, boot="b2")], 7)
        self.assertEqual(res.handover_overlap, 2)                     # b2@+1.3 (b1 is last) and b2@+2.2 (b1 is last again)
        self.assertEqual(self.count(), 5)
        self.assertEqual(self.ap.sources["A"]["boot"], "b2")

    def test_legacy_rows_before_the_window_are_stale(self):
        self.store.set_window_start("metrics", NOW + 10)
        self.ap._window = (0.0, {})
        res = self.ap.apply_batch([sample(1, "A", NOW + 5, origin=1), sample(2, "A", NOW + 11, origin=1), sample(3, "A", NOW + 12, origin=2)], 3)
        self.assertEqual((res.samples, res.stale), (2, 1))

    def test_rejected_rows_are_counted_and_do_not_fail_the_batch(self):
        res = self.ap.apply_batch([sample(1, "A", NOW, packets=None), sample(2, "A", NOW + 1, packets=1.5), sample(3, "A", NOW + 2, bitrate_bps=float("nan")),
                                   sample(4, "A", 5.0), sample(5, "A", NOW + 3, iat_jitter_ms=float("nan"))], 5)
        self.assertEqual(res.rejected, {"null_required": 2, "bad_type": 1, "out_of_range": 1})
        self.assertEqual((res.samples, self.store.last_seq()), (1, 5))
        with self.store._conn() as c:
            self.assertIsNone(c.execute("SELECT iat_jitter_ms FROM samples_1s").fetchone()[0])        # NaN is stored as NULL

    def test_a_failed_transaction_changes_nothing_and_a_retry_applies_it(self):
        ops = [sample(2, "A", NOW), sample(3, "A", NOW + 1, srt={"connected": True, "t": NOW + 1, "rtt_ms": 5.0, "packetsUnique": 1})]
        self.ap.apply_batch([sample(1, "B", NOW)], 1)
        orig = self.ap._update_sources

        def boom(*a):
            raise psycopg.errors.DataException("boom")
        self.ap._update_sources = boom
        with self.assertRaises(psycopg.errors.DataException):
            self.ap.apply_batch(ops, 3)
        self.ap._update_sources = orig
        self.assertEqual((self.count(), self.count("srt_1m"), self.store.last_seq(), self.ap.srt_open), (1, 0, 1, {}))
        self.ap.apply_batch(ops, 3)
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT samples FROM srt_1m").fetchone()[0], 1)           # not 2: memory was not advanced by the failed batch

    def test_pid_rows(self):
        op = {"op": "pid", "seq": 1, "source_id": "A", "origin": 2, "ts": NOW, "rates": [(256, 10.5), (257, 1.0)], "active": True}
        self.ap.apply_batch([op, {**op, "seq": 2}], 2)
        self.assertEqual(self.count("pid_1m"), 2)
        res = self.ap.apply_batch([{**op, "seq": 3, "active": False, "ts": NOW + 1}], 3)
        self.assertEqual((res.inactive, self.count("pid_1m")), (1, 2))

    def test_two_writers_serialise_on_the_cursor_row(self):
        other = Applier(self.store, partitions_for(self.store))
        self.ap.apply_batch([sample(1, "A", NOW)], 1)
        res = other.apply_batch([sample(1, "A", NOW), sample(2, "A", NOW + 1)], 2)
        self.assertEqual((res.redelivered, res.samples, self.count()), (1, 1, 2))
        other.reset()

    # ------------------------------------------------------------------ SRT
    def test_probe_srt_equals_store_srt_metric(self):
        from streamscope.store import Store
        rng = random.Random(5)
        legacy = Store(Path(tempfile.mkdtemp()) / "s.db")
        t0 = float(int(NOW // 60) * 60 - 120)
        ops = []
        for i in range(400):
            t = t0 + i * 0.7
            point = {"connected": rng.random() > 0.05, "stale": rng.random() > 0.97, "t": t,
                     "rtt_ms": rng.uniform(0.1, 90) if rng.random() > 0.1 else None, "buffer_ms": rng.uniform(0, 8000), "latency_ms": rng.uniform(100, 130),
                     "rate_mbps": rng.uniform(1, 40), "packetsUnique": rng.randrange(0, 2000), "packetsLost": rng.randrange(0, 3),
                     "packetsDropped": rng.randrange(0, 2), "packetsRetransmitted": rng.randrange(0, 4), "packetsBelated": rng.randrange(0, 2)}
            legacy.srt_metric("A", point)
            ops.append(sample(i + 1, "A", t, srt=point))
        for i in range(0, len(ops), 37):
            self.ap.apply_batch(ops[i:i + 37], ops[min(i + 37, len(ops)) - 1]["seq"])
        want = {r["ts"]: r for r in (dict(x) for x in legacy.db.execute("SELECT * FROM srt_metrics ORDER BY ts"))}
        with self.store._conn() as c:
            c.row_factory = psycopg.rows.dict_row
            got = {r["ts"]: r for r in c.execute("SELECT * FROM srt_1m ORDER BY ts").fetchall()}
        self.assertEqual(set(want), set(got))
        for ts, w in want.items():
            for col in S.SRT_COLUMNS:
                self.assertEqual(w[col], got[ts][col], (ts, col))        # bit-equal, including the float sums
        # redelivery of all points changes nothing
        res = self.ap.apply_batch([{**o, "seq": o["seq"] + 10_000} for o in ops[-5:]], 10_005)
        self.assertGreater(res.srt_guarded, 0)

    def test_srt_point_rules(self):
        self.assertIsNone(srt_point({"connected": False, "t": 1.0}))
        self.assertIsNone(srt_point({"connected": True, "stale": True, "t": 1.0}))
        stamp, vals, t = srt_point({"connected": True, "t": 125.5, "rtt_ms": None})
        self.assertEqual((stamp, vals["rtt_n"], vals["rtt_min"], vals["rtt_sum"]), (120, 0, None, 0.0))
        first = srt_apply(None, vals, t)
        second = srt_apply(first, srt_point({"connected": True, "t": 126.0, "rtt_ms": 3.0})[1], 126.0)
        self.assertEqual((second["samples"], second["rtt_n"], second["rtt_min"], second["rtt_max"]), (2, 1, 3.0, 3.0))

    def test_legacy_srt_state_is_replaced_and_only_grows(self):
        base = {"samples": 3, "rtt_sum": 6.0, "rtt_n": 3, "rtt_min": 1.0, "rtt_max": 3.0, "buffer_sum": 1.0, "latency_sum": 2.0, "rate_sum": 3.0,
                "packets_unique": 10, "packets_lost": 0, "packets_dropped": 0, "packets_retransmitted": 0, "packets_belated": 0}
        ts = float(int(NOW // 60) * 60)

        def op(seq, **kw):
            return {"op": "srt", "seq": seq, "source_id": "A", "origin": 1, "ts": ts, "values": {**base, **kw}}
        self.ap.apply_batch([op(1), op(2, samples=5, rtt_sum=9.0), op(3, samples=4, rtt_sum=7.0)], 3)           # the third is older state
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT samples, rtt_sum FROM srt_1m").fetchone(), (5, 9.0))

    # ------------------------------------------------------------------ sync
    def test_sync_replaces_a_range_of_legacy_rows_only(self):
        hour = float(int(NOW // 3600) * 3600)
        self.ap.apply_batch([sample(1, "A", hour + 10, origin=1), sample(2, "A", hour + 20, origin=1), sample(3, "A", hour + 30, origin=2),
                             sample(4, "A", hour + 3700, origin=1)], 4)
        row = [1.0, 1, 0, 0, 0, 0, 1.0] + [None] * 16
        sync = {"op": "sync", "seq": 5, "source_id": "A", "origin": 1, "table": "metrics", "from_ts": hour, "to_ts": hour + 3600, "part": 1, "parts": 2,
                "rows": [[hour + 10] + row, [hour + 40] + row], "request_id": "r"}
        res = self.ap.apply_batch([sync, {**sync, "seq": 6, "part": 2, "rows": [[hour + 50] + row]}], 6)
        self.assertEqual((res.sync_deleted, res.sync_rows), (2, 3))
        with self.store._conn() as c:
            got = c.execute("SELECT ts, origin FROM samples_1s ORDER BY ts").fetchall()
        self.assertEqual(got, [(hour + 10, 1), (hour + 30, 2), (hour + 40, 1), (hour + 50, 1), (hour + 3700, 1)])

    def test_late_rows_below_the_rollup_watermark_are_marked_dirty(self):
        self.store.set_meta("rollup_watermark", NOW)
        self.ap.apply_batch([sample(1, "A", NOW - 125.5, origin=1), sample(2, "A", NOW + 5, origin=1)], 2)
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT minute FROM rollup_dirty").fetchall(), [(float(int((NOW - 125.5) // 60) * 60),)])

    def test_sync_below_the_rollup_watermark_marks_minutes_dirty_and_rollup_recomputes(self):
        """D1 (cycle 9 cluster test): the dirty-minute INSERT of a `metrics` sync part with lo below the watermark used generate_series(float8, float8, int),
        which PostgreSQL does not have; the writer retried the same message forever. Rows are missing in PG below the watermark, the bridge republishes them."""
        from metrics_service import rollup
        self.ap.partitions.ensure_ahead(back_hours=2)
        minute0 = float(int((NOW - 1800) // 60) * 60)
        row = [1.0, 1, 0, 0, 0, 0, 1.0] + [None] * 16
        # PG has seconds 0..19 of the minutes m0, m0+60, m0+120 (origin legacy); the rest of the block is "missing in PG"
        have = [sample(i + 1, "A", minute0 + 60 * m + s, origin=1) for i, (m, s) in enumerate((m, s) for m in range(3) for s in range(20))]
        self.ap.apply_batch(have, len(have))
        out = rollup.run(self.store, rollup_lag_s=0.0)
        self.assertTrue(out["complete"])
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT array_agg(n ORDER BY minute) FROM samples_1m WHERE minute < %s", (minute0 + 180,)).fetchone()[0], [20, 20, 20])
        wm = self.store.get_meta("rollup_watermark")
        self.assertGreater(wm, minute0 + 180)
        # the repaired block: 40 seconds per minute for three minutes, plus a range edge that is not minute aligned (lo = m0 + 30, hi = m0 + 150.5)
        seq = len(have) + 1
        rows = [[minute0 + 60 * m + s] + row for m in range(3) for s in range(40)]
        sync = {"op": "sync", "seq": seq, "source_id": "A", "origin": 1, "table": "metrics", "from_ts": minute0, "to_ts": minute0 + 180, "part": 1, "parts": 1,
                "rows": rows, "request_id": "r"}
        res = self.ap.apply_batch([sync], seq)
        self.assertEqual((res.sync_rows, res.last_seq), (120, seq))
        with self.store._conn() as c:
            dirty = c.execute("SELECT minute FROM rollup_dirty ORDER BY minute").fetchall()
        self.assertEqual(dirty, [(minute0,), (minute0 + 60,), (minute0 + 120,)])
        odd = {**sync, "seq": seq + 1, "from_ts": minute0 + 300 + 30.25, "to_ts": minute0 + 300 + 150.5, "rows": []}
        self.ap.apply_batch([odd], seq + 1)
        with self.store._conn() as c:
            dirty = [m for (m,) in c.execute("SELECT minute FROM rollup_dirty ORDER BY minute").fetchall()]
        self.assertEqual(dirty, [minute0 + 60 * i for i in (0, 1, 2, 5, 6, 7)])          # [lo, hi) touches minutes 5, 6 and 7 (hi - 1e-6 falls in minute 7)
        out = rollup.run(self.store, rollup_lag_s=0.0)
        self.assertEqual(out["dirty_recomputed"], 6)
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT array_agg(n ORDER BY minute) FROM samples_1m WHERE minute < %s", (minute0 + 180,)).fetchone()[0], [40, 40, 40])
            self.assertEqual(c.execute("SELECT count(*) FROM rollup_dirty").fetchone()[0], 0)

    def test_sync_part_entirely_above_the_watermark_marks_nothing(self):
        self.store.set_meta("rollup_watermark", NOW - 600)
        row = [1.0, 1, 0, 0, 0, 0, 1.0] + [None] * 16
        sync = {"op": "sync", "seq": 1, "source_id": "A", "origin": 1, "table": "metrics", "from_ts": NOW - 300, "to_ts": NOW - 240, "part": 1, "parts": 1,
                "rows": [[NOW - 290] + row], "request_id": "r"}
        self.ap.apply_batch([sync], 1)
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM rollup_dirty").fetchone()[0], 0)

    def test_cache_bookkeeping(self):
        self.ap.apply_batch([sample(1, "A", NOW, boot="x"), sample(2, "B", NOW + 1, boot="y")], 2)
        with self.store._conn() as c:
            rows = c.execute("SELECT source_id, record_origin, record_ts, last_boot FROM sources ORDER BY source_id").fetchall()
        self.assertEqual(rows, [("A", 2, NOW, "x"), ("B", 2, NOW + 1, "y")])
        self.assertEqual(self.store.record_owner("A"), (2, NOW))


if __name__ == "__main__":
    unittest.main()
