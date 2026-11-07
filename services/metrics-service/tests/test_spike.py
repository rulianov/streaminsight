"""Spikes S1/S2 on random (non-dyadic) floats. PostgreSQL's `avg(x ORDER BY ts)` must be the plain left-to-right running sum divided by N,
which is what SQLite <= 3.42 computes; the local SQLite (3.43+) sums with compensation, so the comparison here is against a Python
left-to-right sum (the 3.40.1 algorithm); the byte comparison against the real 3.40.1 is `python -m metrics_service.spike` in the cluster."""
from __future__ import annotations

import random
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from metrics_service import spike

from .helpers import PG_URL, scratch_store, load


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class FloatOrder(unittest.TestCase):
    def test_pg_ordered_avg_and_sum_are_plain_running_sums(self):
        rng = random.Random(11)
        store = scratch_store()
        try:
            base = float(int(time.time()) - 7200)
            ops = []
            vals = []
            for i in range(7200):
                v = rng.uniform(1e5, 9e6) * (1 + rng.random() * 1e-9)
                loss = rng.uniform(0, 1e3)
                vals.append((v, loss))
                ops.append({"op": "sample", "seq": i + 1, "source_id": "S", "origin": 1, "ts": base + i, "active": True, "boot": "", "srt": None,
                            "row": {"bitrate_bps": v, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
                                    "pcr_interval_max_ms": 1.0, "loss_ts_packets": loss, "pcr_drift_ppm": loss}})
            load(store, ops)
            mismatches = 0
            for bucket in (1, 4, 24, 96, 672, 2880):
                rows = store.metric_series("S", base, bucket, base + 7200)
                groups: dict[int, list[tuple[float, float]]] = {}
                for i, (v, loss) in enumerate(vals):
                    groups.setdefault(int((base + i) / bucket) * bucket, []).append((v, loss))
                self.assertEqual([r["t"] for r in rows], sorted(groups))
                for r in rows:
                    g = groups[r["t"]]
                    total = 0.0
                    for v, _ in g:
                        total += v
                    lsum = 0.0
                    for _, loss in g:
                        lsum += loss
                    mismatches += (r["bitrate_bps"] != total / len(g)) + (r["loss_ts_packets"] != lsum) + (r["pcr_drift_ppm"] != lsum / len(g))
            self.assertEqual(mismatches, 0)
        finally:
            store.close_pool()
            store.drop_schema()

    def test_s1_s2_compare_function_on_exact_floats(self):
        """The command's compare() on dyadic floats: identical bytes against the baseline Store, whatever the SQLite version."""
        from .helpers import make_legacy
        tmp = Path(tempfile.mkdtemp(prefix="ms-spike-"))
        store = scratch_store()
        try:
            base = float(int(time.time()) - 7200)
            make_legacy(tmp / "legacy.db", base, 7200, streams=("S",), srt_stream="T")
            counts = spike.copy_rows(str(tmp / "legacy.db"), tmp / "scratch.db", "S", base, base + 7200)
            self.assertGreater(counts["metrics"], 7000)
            self.assertGreater(counts["pid_metrics"], 100)
            spike.load_ops(store, spike.ops_from_sqlite(tmp / "scratch.db"))
            self.assertEqual(spike.compare(tmp / "scratch.db", store, "S", base, base + 7200), [])
            # the SRT stream too
            counts = spike.copy_rows(str(tmp / "legacy.db"), tmp / "scratch2.db", "T", base, base + 7200)
            self.assertGreater(counts["srt_metrics"], 50)
            store2 = scratch_store()
            try:
                spike.load_ops(store2, spike.ops_from_sqlite(tmp / "scratch2.db"))
                self.assertEqual(spike.compare(tmp / "scratch2.db", store2, "T", base, base + 7200), [])
            finally:
                store2.close_pool()
                store2.drop_schema()
        finally:
            store.close_pool()
            store.drop_schema()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pid_order_inside_a_bucket_is_ascending(self):
        store = scratch_store()
        try:
            base = float(int(time.time()) - 3600)
            ops = [{"op": "pid", "seq": m + 1, "source_id": "S", "origin": 1, "ts": base + 60 * m + 0.5, "active": True,
                    "rates": [(pid, float(pid)) for pid in random.Random(m).sample([0, 17, 256, 257, 4096, 8191, 5000], 7)]} for m in range(50)]
            load(store, ops)
            for bucket in (60, 120, 2880):
                rows = store.pid_rows("S", base, base + 3600, bucket)
                by_bucket: dict[int, list[int]] = {}
                for r in rows:
                    by_bucket.setdefault(r["ts"], []).append(r["pid"])
                for t, pids in by_bucket.items():
                    self.assertEqual(pids, sorted(pids), (bucket, t))
        finally:
            store.close_pool()
            store.drop_schema()


if __name__ == "__main__":
    unittest.main()
