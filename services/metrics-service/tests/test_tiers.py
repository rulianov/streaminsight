"""Partitions, retention, rollup and the tiered queries (gates G10, G11 in miniature). Needs MS_TEST_DB_URL."""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from metrics_service import rollup
from metrics_service import schema as S
from metrics_service.partitions import Partitions

from .helpers import PG_URL, load, make_legacy, ops_from_sqlite, partitions_for, scratch_store
from .parity import Pair, Workers, get

SECONDS = 3 * 3600


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class PartitionLifecycle(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store(raw_retention_hours=2, retention_days=1)
        self.now = float(int(time.time()))
        self.parts = Partitions(self.store, 2, 1, 48, 7, lambda: self.now)

    def tearDown(self):
        self.store.drop_schema()

    def names(self, table):
        self.parts.refresh()
        return sorted(self.parts.known[table])

    def test_names_round_trip(self):
        for table in S.PARTITIONED:
            start = S.align(table, self.now)
            self.assertEqual(S.part_start(table, S.part_name(table, start)), start)
        self.assertIsNone(S.part_start(S.RAW_TABLE, "samples_1s_pbad"))
        self.assertIsNone(S.part_start(S.RAW_TABLE, "samples_1m_p2026110612"))

    def test_create_ahead_and_idempotent(self):
        made = self.parts.ensure_ahead(back_hours=1)
        self.assertGreater(made, 48)
        raw = self.names(S.RAW_TABLE)
        self.assertGreaterEqual(raw[-1], S.align(S.RAW_TABLE, self.now + 47 * 3600))
        self.assertEqual(self.parts.ensure_ahead(back_hours=1), 0)

    def test_expired_partitions_are_dropped_and_raw_floor_advances(self):
        self.parts.create(S.RAW_TABLE, [S.align(S.RAW_TABLE, self.now) - h * 3600 for h in range(0, 6)])
        self.parts.create(S.MINUTE_TABLE, [S.align(S.MINUTE_TABLE, self.now) - d * 86400 for d in range(0, 4)])
        out = self.parts.maintain()
        raw = self.names(S.RAW_TABLE)
        self.assertLess(out["dropped"][S.RAW_TABLE], 6)
        self.assertGreater(out["dropped"][S.RAW_TABLE], 0)
        self.assertTrue(all(s + 3600 > self.now - 2 * 3600 for s in raw))
        self.assertEqual(out["raw_floor"], float(raw[0]))
        self.assertEqual(self.store.get_meta("raw_floor"), float(raw[0]))
        self.assertTrue(all(s + 86400 > self.now - 86400 for s in self.names(S.MINUTE_TABLE)))
        self.assertEqual(out["overdue"], 0)

    def test_rows_outside_the_retention_have_no_partition(self):
        avail = self.parts.available(S.RAW_TABLE, [self.now, self.now - 5 * 3600, self.now + 100 * 3600])
        self.assertEqual(avail, {S.align(S.RAW_TABLE, self.now)})

    def test_on_demand_creation_inside_retention(self):
        avail = self.parts.available(S.RAW_TABLE, [self.now - 3600])
        self.assertEqual(avail, {S.align(S.RAW_TABLE, self.now - 3600)})

    def test_migrate_twice(self):
        self.assertEqual((self.store.migrate(), self.store.migrate()), (4, 4))          # steps: report tables, method 2, link counters


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Tiers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ms-tiers-"))
        cls.base = float(int(time.time()) - SECONDS - 5)
        cls.meta = make_legacy(cls.tmp / "legacy.db", cls.base, SECONDS, streams=("A",), srt_stream="SRT1")
        cls.store = scratch_store()
        cls.ops = ops_from_sqlite(cls.tmp / "legacy.db")
        load(cls.store, cls.ops)
        cls.end = cls.base + SECONDS

    @classmethod
    def tearDownClass(cls):
        cls.store.close_pool()
        cls.store.drop_schema()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_a_rollup_minute_is_the_aggregate_of_its_raw_rows(self):
        out = rollup.run(self.store, rollup_lag_s=0.0)
        self.assertTrue(out["complete"])
        with self.store._conn() as c:
            n = c.execute("SELECT count(*) FROM samples_1m").fetchone()[0]
            bad = c.execute(
                "SELECT count(*) FROM samples_1m m JOIN LATERAL (SELECT count(*) AS n, sum(bitrate_bps ORDER BY ts) AS bs, min(bitrate_bps) AS mn, "
                "max(bitrate_bps) AS mx, max(iat_jitter_ms) AS jit, sum(loss_ts_packets) AS loss, count(pcr_drift_ppm) AS dn FROM samples_1s s "
                "WHERE s.source_key = m.source_key AND s.ts >= m.minute AND s.ts < m.minute + 60) r ON true "
                "WHERE m.n <> r.n OR m.bitrate_sum <> r.bs OR m.bitrate_min <> r.mn OR m.bitrate_max <> r.mx "
                "OR m.max_iat_jitter_ms IS DISTINCT FROM r.jit OR m.sum_loss_ts_packets IS DISTINCT FROM r.loss OR m.pcr_drift_n <> r.dn").fetchone()[0]
            total = c.execute("SELECT sum(n) FROM samples_1m").fetchone()[0]
        self.assertGreater(n, 2 * 60 * 2)
        self.assertEqual(bad, 0)
        self.assertEqual(rollup.run(self.store, rollup_lag_s=0.0)["minutes_from"], self.store.get_meta("rollup_watermark"))      # rerun: nothing new, idempotent
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT sum(n) FROM samples_1m").fetchone()[0], total)

    def test_dirty_minutes_are_recomputed_and_empty_ones_dropped(self):
        rollup.run(self.store, rollup_lag_s=0.0)
        minute = float(int((self.base + 600) // 60) * 60)
        with self.store._conn() as c:
            before = c.execute("SELECT n FROM samples_1m WHERE minute = %s", (minute,)).fetchone()[0]
            c.execute("DELETE FROM samples_1s WHERE ts >= %s AND ts < %s", (minute, minute + 30))
            c.execute("INSERT INTO rollup_dirty SELECT source_key, %s FROM sources", (minute,))
            c.execute("INSERT INTO rollup_dirty SELECT source_key, %s FROM sources", (minute - 3600,))
        out = rollup.run(self.store, rollup_lag_s=0.0)
        self.assertEqual(out["dirty_recomputed"], 4)
        with self.store._conn() as c:
            after = c.execute("SELECT n FROM samples_1m WHERE minute = %s", (minute,)).fetchone()[0]
            self.assertLess(after, before)
            self.assertEqual(c.execute("SELECT count(*) FROM rollup_dirty").fetchone()[0], 0)

    def test_windows_below_the_raw_floor_come_from_rollups_and_say_so(self):
        store = scratch_store()
        try:
            load(store, self.ops)
            rollup.run(store, rollup_lag_s=0.0)
            # an hour boundary at least 30 minutes after the first row: the windows below start under it whatever the time of the run
            floor_ = float(int((self.base + 1800 + 3599) // 3600) * 3600)
            with store._conn() as c:
                c.execute("DELETE FROM samples_1s WHERE ts < %s", (floor_,))
            store.set_meta("raw_floor", floor_)
            store._floor_cache = (0.0, 0.0)
            pair = Pair(self.tmp / "legacy.db", store, Workers())
            try:
                # resolution 60 (a multiple of a minute): rollup answers equal the raw answers of the reference
                m0, m1 = float(int(self.base // 60) * 60 + 120), float(int(self.end // 60) * 60 - 120)
                for since, until in ((m0, m1), (m0, floor_ + 900), (floor_ - 1800, floor_ - 60)):
                    r = get(pair.ref, f"/api/streams/A/bitrates?since={since}&until={until}")
                    p = get(pair.p, f"/api/streams/A/bitrates?since={since}&until={until}")
                    self.assertEqual(r[0], p[0])
                    doc_r, doc_p = json.loads(r[2]), json.loads(p[2])
                    self.assertEqual([s["t"] for s in doc_r["samples"]], [s["t"] for s in doc_p["samples"]])
                    self.assertEqual([(s.get("ts"), s.get("ts_min"), s.get("ts_max")) for s in doc_r["samples"]],
                                     [(s.get("ts"), s.get("ts_min"), s.get("ts_max")) for s in doc_p["samples"]])
                import urllib.request
                with urllib.request.urlopen(f"{pair.p}/api/streams/A/bitrates?since={m0}&until={m1}") as resp:
                    self.assertEqual(resp.headers.get("X-SI-Approximate"), "rollup-1m")
                with urllib.request.urlopen(f"{pair.p}/api/streams/A/bitrates?since={floor_ + 60}&until={m1}") as resp:
                    self.assertIsNone(resp.headers.get("X-SI-Approximate"))
                # /series with a step that is a multiple of a minute through /v1: same values as raw
                v1 = get(pair.p, f"/v1/metrics/sources/A/series?since={m0}&until={m1}&step=60&fields=bitrate_bps,iat_jitter_ms,loss_ts_packets")
                self.assertEqual(v1[0], 200)
                rows = json.loads(v1[2])["rows"]
                want = {r["t"]: r for r in pair.ref_store.metric_series("A", m0, 60, m1)}
                self.assertGreater(len(rows), 100)
                for t, bitrate, jitter, loss in rows:
                    if t < floor_ - 60 or t >= floor_ + 60:
                        self.assertEqual((bitrate, jitter, loss), (want[t]["bitrate_bps"], want[t]["iat_jitter_ms"], want[t]["loss_ts_packets"]), t)
            finally:
                pair.close()
        finally:
            store.close_pool()
            store.drop_schema()


if __name__ == "__main__":
    unittest.main()
