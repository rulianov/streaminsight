"""Availability method 2 (2.2.0): `samples_1s.ses_flags` ingest, `report_ses` / `report_15m.err_only_s`, late data, history
written without them, the read API data, and metrics-service 2.1.0 on the migrated database. Needs MS_TEST_DB_URL."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from metrics_service import reports
from metrics_service import schema as S

from .helpers import PG_URL, load, scratch_store

ROOT = Path(__file__).resolve().parents[3]
NO_SIGNAL, NO_AUDIO = 1, 64

OLD = '''
import sys, time
from metrics_service import reports, schema as S
from metrics_service.spike import load_ops
from metrics_service.store import PgStore
url, schema, now = sys.argv[1], sys.argv[2], float(sys.argv[3])
store = PgStore(url, schema, pool_size=2)
store.migrate()
ops = []
for i in range(1800):
    ts = now - 1800 + i
    row = {c: 0 for c in S.ROW_COLUMNS}
    row.update(ts=ts, bitrate_bps=0.0 if 100 <= i < 160 else 1e6, pcr_interval_max_ms=30.0)
    for c in S.NETWORK_COLUMNS:
        row[c] = None
    ops.append({"op": "sample", "origin": 1, "source_id": "A", "ts": ts, "row": row, "srt": None, "active": True, "boot": "", "seq": 10000 + i})
load_ops(store, ops)
roll = reports.ReportRollup(store, clock=lambda: now + 900)
roll.run(60)
data = reports.report_data(store, ["A"], now - 3600, now, parts=("intervals", "buckets"))
with store._conn() as c:
    roll.prune(c, now)
print(sum(e - s for s, e, state, _ in data["intervals"]["A"] if state == "no_signal"))
'''


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Ses(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()
        self.now = float(int(time.time() // 900) * 900)
        self.seq = 0

    def tearDown(self):
        self.store.drop_schema()
        self.store.close_pool()

    def ops(self, first: float, seconds: int, no_sound: range = range(0), flags: bool = True, rows: range | None = None):
        ops = []
        for i in rows if rows is not None else range(seconds):
            row = {c: 0 for c in S.ROW_COLUMNS}
            row.update(ts=first + i, bitrate_bps=1e6, pcr_interval_max_ms=30.0)
            for c in S.NETWORK_COLUMNS:
                row[c] = None
            if flags:
                row["ses_flags"] = NO_AUDIO if i in no_sound else 0
            self.seq += 1
            ops.append({"op": "sample", "origin": 1, "source_id": "A", "ts": first + i, "row": row, "srt": None,
                        "active": True, "boot": "", "seq": self.seq})
        return ops

    def query(self, sql: str, *args: Any) -> list[tuple]:
        with self.store._conn() as c:
            return [tuple(r) for r in c.execute(sql, args).fetchall()]

    def rollup(self) -> reports.ReportRollup:
        roll = reports.ReportRollup(self.store, clock=lambda: self.now)
        roll.run(120)
        return roll

    def data(self, first: float):
        return reports.report_data(self.store, ["A"], first, self.now, parts=("intervals", "buckets"))

    def test_flags_are_stored_and_bad_values_are_not_measured(self):
        ops = self.ops(self.now - 600, 3)
        ops[0]["row"]["ses_flags"] = "64"
        ops[1]["row"]["ses_flags"] = 64
        del ops[2]["row"]["ses_flags"]
        load(self.store, ops, clock=lambda: self.now)
        self.assertEqual([r[0] for r in self.query("SELECT ses_flags FROM samples_1s ORDER BY ts")], [None, 64, None])

    def test_tail_and_rollup_give_the_same_pieces(self):
        first = self.now - 3600
        ops = self.ops(first, 3000, no_sound=range(1000, 1060))
        load(self.store, ops[:900], clock=lambda: first + 900)
        reports.ReportRollup(self.store, clock=lambda: first + 990).run(60)      # rolled up to the first quarter hour
        load(self.store, ops[900:], clock=lambda: first + 3000)
        tail = self.data(first)
        self.rollup()
        rolled = self.data(first)
        for doc in (tail, rolled):
            self.assertEqual([x for x in doc["ses"]["A"] if x[2]], [[first + 999, first + 1059, NO_AUDIO]])
            self.assertIsNotNone(doc["coverage"]["ses_exact_from"])
        self.assertEqual(self.query('SELECT start, "end", flags FROM report_ses'), [(first + 999, first + 1059, NO_AUDIO)])

    def test_late_samples_are_rolled_again(self):
        first = self.now - 3600
        load(self.store, self.ops(first, 0, rows=range(0, 900)) + self.ops(first, 0, rows=range(1200, 3000)), clock=lambda: self.now)
        self.rollup()
        self.assertEqual(self.data(first)["ses"]["A"], [])
        load(self.store, self.ops(first, 0, no_sound=range(1000, 1060), rows=range(900, 1200)), clock=lambda: self.now)
        self.assertEqual(sorted(self.query("SELECT bucket FROM report_dirty")), [(int(first),), (int(first) + 900,)])
        self.rollup()
        self.assertEqual(self.query("SELECT bucket FROM report_dirty"), [])
        stored = self.query('SELECT start, "end" FROM report_intervals ORDER BY start')
        for a, b in zip(stored, stored[1:]):
            self.assertLessEqual(a[1], b[0] + 1e-3)
        doc = self.data(first)
        self.assertEqual(doc["ses"]["A"], [[first + 999, first + 1059, NO_AUDIO]])
        ivs = doc["intervals"]["A"]
        self.assertFalse([iv for iv in ivs if iv[2] == "unknown" and iv[0] < first + 2900])
        for a, b in zip(ivs, ivs[1:]):
            self.assertAlmostEqual(a[1], b[0], places=3)
        self.assertEqual(self.query("SELECT up_s FROM report_15m WHERE bucket = %s", int(first) + 900), [(900.0,)])

    def test_history_without_method_2_is_caught_up_and_resumes(self):
        first = self.now - 3 * 3600
        load(self.store, self.ops(first, 3 * 3600 - 200, no_sound=range(1000, 1060)), clock=lambda: self.now)
        roll = self.rollup()
        with self.store._conn() as c:
            c.execute("UPDATE report_15m SET err_only_s = NULL")             # as 2.1.0 wrote them
            c.execute("DELETE FROM report_ses")
        self.assertFalse([x for x in self.data(first)["ses"]["A"] if x[2]])        # only "no per-second flags"
        self.rollup()
        self.assertEqual(self.query("SELECT count(*) FROM report_15m WHERE err_only_s IS NULL AND bucket >= %s", int(first)), [(0,)])
        self.assertEqual(self.data(first)["ses"]["A"], [[first + 999, first + 1059, NO_AUDIO]])
        with self.store._conn() as c:
            self.assertEqual(roll.ses_backfill(c, time.monotonic(), 60), 0)

    def test_migrate_twice_and_prune(self):
        self.assertEqual((self.store.migrate(), self.store.migrate()), (3, 3))
        first = self.now - 3600
        load(self.store, self.ops(first, 1800, no_sound=range(100, 200)), clock=lambda: self.now)
        roll = self.rollup()
        with self.store._conn() as c:
            self.assertEqual(roll.prune(c, self.now + 500 * 86400)["report_ses"], 1)


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Rollback(unittest.TestCase):
    def test_2_1_0_runs_on_the_migrated_database(self):
        tmp = Path(tempfile.mkdtemp(prefix="si-2c-ms-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        done = subprocess.run(["git", "-C", str(ROOT), "archive", "-o", str(tmp / "old.tar"), "v2.1.0", "src",
                               "services/metrics-service/src"], capture_output=True, check=False)
        if done.returncode:
            self.skipTest("the v2.1.0 tag is not available")
        with tarfile.open(tmp / "old.tar") as tar:
            tar.extractall(tmp / "old", filter="data")
        store = scratch_store()
        self.addCleanup(store.close_pool)
        self.addCleanup(store.drop_schema)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp / "old" / "services" / "metrics-service" / "src"),
                                                           str(tmp / "old" / "src")])}
        now = float(int(time.time() // 900) * 900)
        out = subprocess.run([sys.executable, "-c", OLD, PG_URL, store.schema, str(now)], env=env, cwd=tmp,
                             capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertAlmostEqual(float(out.stdout.strip().splitlines()[-1]), 60.0, delta=1)
        # 2.2.0 again: what 2.1.0 wrote has no method 2 values yet and gets them from the raw samples
        reports.ReportRollup(store, clock=lambda: now + 900).run(120)
        with store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM report_15m WHERE err_only_s IS NULL AND bucket >= %s",
                                       (int(now) - 1800,)).fetchone()[0], 0)
        self.assertEqual(store.migrate(), 3)


if __name__ == "__main__":
    unittest.main()
