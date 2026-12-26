"""Cycle 22 W4: report_15m / report_intervals from samples_1s equal the monolith's rpt_15m / rpt_intervals for the same samples (design
11.3 "rollup parity with the monolith state.py on the same rows"), live + backfill, idempotent re-run, the read API with the live tail,
retention, purge. Needs MS_TEST_DB_URL and the monolith reporting package (./src of the repository; the image has the 0.14.0 baseline
without it, so the parity part is skipped there)."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from metrics_service import reports
from metrics_service.api import make_context, make_handler
from metrics_service.config import Config

from .helpers import PG_URL, load, ops_from_sqlite, scratch_store
from .parity import _serve
from .test_api import req

ROOT = Path(__file__).resolve().parents[3]
try:
    sys.path.insert(0, str(ROOT / "tests" / "cycle22"))
    import synth                                    # noqa: E402  (tests/cycle22/synth.py: the monolith tests' generator)
    from streamscope.reporting.rollup import Rollup  # noqa: E402
    from streamscope.store import Store              # noqa: E402
    MONOLITH = True
except Exception:                                    # noqa: BLE001 - baseline image: no reporting package
    MONOLITH = False

INPUTS = [{"id": "sports1", "name": "SPORTS1", "url": "udp://239.1.1.1:5000", "rate": 8e6},
          {"id": "tsn", "name": "TSN", "url": "udp://239.1.1.3:5000", "rate": 5e6},
          {"id": "hallmark", "name": "Hallmark SRT", "url": "srt://192.0.2.10:9000?mode=caller", "rate": 4e6}]
HOURS = 6


def small_plan(start: float, hours: float) -> dict[str, Any]:
    """Outages (one common cause, glitches, flapping), monitor gaps of 40 s and 120 s and a quarter-hour edge crossing."""
    end = start + hours * 3600
    outages = {
        "sports1": [(start + 3600 + 7, start + 3600 + 1800), (start + 3 * 3600 + 100, start + 3 * 3600 + 103),
                 (start + 4 * 3600 + 890, start + 4 * 3600 + 920)],
        "tsn": [(start + 3600 + 15, start + 3600 + 1795)] + [(start + 2 * 3600 + 6 * k, start + 2 * 3600 + 6 * k + 4) for k in range(4)],
        "hallmark": [(start + 5 * 3600 + 40, start + 5 * 3600 + 400)],
    }
    gaps = [(start + 2.5 * 3600, start + 2.5 * 3600 + 120), (start + 4 * 3600 + 3, start + 4 * 3600 + 43)]
    return {"start": start, "end": end, "outages": outages, "gaps": gaps}


def build_history(work: Path, end: float, hours: float = HOURS) -> dict[str, Any]:
    start = end - hours * 3600
    spec = small_plan(start, hours)
    original = synth.plan
    synth.plan = lambda *_a, **_k: spec
    try:
        synth.generate(work / "streamscope.db", start, hours / 24, INPUTS)
    finally:
        synth.plan = original
    return spec


def monolith_rollup(db: Path, now: float) -> Store:
    store = Store(db)
    roll = Rollup(store, lambda: [{"id": i["id"], "name": i["name"], "url": i["url"], "enabled": True} for i in INPUTS])
    while roll.live(now):
        pass
    while roll.backfill_once(now):
        pass
    return store


def pg_rollup(store: Any, now: float) -> list[dict[str, Any]]:
    runs = []
    for _ in range(20):
        out = reports.ReportRollup(store, clock=lambda: now).run(600)
        runs.append(out)
        if out["backfill_done"]:
            break
    return runs


FIELDS = reports.ROW_FIELDS


def empty(row: dict[str, Any]) -> bool:
    return all((row.get(f) in (None, 0, 0.0)) for f in FIELDS)


@unittest.skipUnless(PG_URL and MONOLITH, "needs MS_TEST_DB_URL and the monolith reporting package")
class ReportRollupParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ms-c22-"))
        # A fixed place in the quarter hour (7 min after its start, in the past). Within lag_s (90 s) after a quarter edge the live
        # cursor is already at `now`, so there is no live tail to check and the expected values below do not hold.
        cls.now = float(int((time.time() - 420) // 900) * 900 + 420)
        cls.end = cls.now - 600
        cls.spec = build_history(cls.tmp, cls.end)
        cls.mono = monolith_rollup(cls.tmp / "streamscope.db", cls.now)
        cls.store = scratch_store()
        load(cls.store, ops_from_sqlite(cls.tmp / "streamscope.db"))
        cls.runs = pg_rollup(cls.store, cls.now)

    @classmethod
    def tearDownClass(cls):
        cls.store.close_pool()
        cls.store.drop_schema()
        cls.mono.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def mono_intervals(self) -> list[tuple]:
        return [tuple(r) for r in self.mono.db.execute("SELECT stream_id, start, end, state FROM rpt_intervals ORDER BY stream_id, start")]

    def pg_intervals(self) -> list[tuple]:
        with self.store._conn() as c:
            return [tuple(r) for r in c.execute('SELECT s.source_id, i.start, i."end", i.state FROM report_intervals i JOIN sources s USING (source_key) '
                                                "ORDER BY s.source_id, i.start").fetchall()]

    def mono_rows(self) -> dict[tuple, dict]:
        self.mono.db.row_factory = None
        cols = ",".join(FIELDS)
        out = {}
        for r in self.mono.db.execute(f"SELECT stream_id, bucket, {cols} FROM rpt_15m"):
            row = dict(zip(FIELDS, r[2:]))
            if not empty(row):
                out[(r[0], int(r[1]))] = row
        return out

    def pg_rows(self) -> dict[tuple, dict]:
        cols = ",".join(f"r.{c}" for c in FIELDS)
        with self.store._conn() as c:
            rows = c.execute(f"SELECT s.source_id, r.bucket, {cols} FROM report_15m r JOIN sources s USING (source_key)").fetchall()
        return {(r[0], int(r[1])): dict(zip(FIELDS, r[2:])) for r in rows if not empty(dict(zip(FIELDS, r[2:])))}

    def test_backfill_finished_and_live_reached_the_lag(self):
        self.assertTrue(self.runs[-1]["backfill_done"], self.runs)
        with self.store._conn() as c:
            state = reports.backfill_state(c, self.now)
            cursors = {k: v for k, v in reports._meta(c, "live:").items()}
        self.assertTrue(state["done"])
        t0 = float(self.now // 900 * 900)                  # the first run's quarter hour: live starts there, the backfill covers what is before
        self.assertEqual(state["until"], t0)
        self.assertLessEqual(set(cursors.values()), {t0})

    def test_intervals_equal_the_monolith(self):
        mono, pg = self.mono_intervals(), self.pg_intervals()
        self.assertGreater(len(mono), 20)
        self.assertEqual(pg, mono)
        states = {r[3] for r in pg}
        self.assertEqual(states, {"up", "no_signal", "unknown"})

    def test_quarter_hour_counters_equal_the_monolith(self):
        mono, pg = self.mono_rows(), self.pg_rows()
        self.assertEqual(set(pg), set(mono))
        for key in sorted(mono):
            for f in FIELDS:
                with self.subTest(key=key, field=f):
                    a, b = mono[key][f], pg[key][f]
                    if isinstance(a, float) or isinstance(b, float):
                        self.assertAlmostEqual(float(a or 0), float(b or 0), places=6)
                    else:
                        self.assertEqual(a, b)
        self.assertTrue(any(r["srt_n"] for r in pg.values()))
        self.assertTrue(any(r["errored_s"] for r in pg.values()))

    def test_rerun_is_idempotent(self):
        before = (self.pg_intervals(), self.pg_rows())
        out = reports.ReportRollup(self.store, clock=lambda: self.now).run(60)
        self.assertEqual(out["live_windows"], 0)
        self.assertEqual((self.pg_intervals(), self.pg_rows()), before)

    def test_read_api_adds_the_live_tail(self):
        start, end = self.end - 4 * 3600, self.now
        out = reports.report_data(self.store, ["sports1", "tsn", "hallmark", "nope"], start, end, now=self.now)
        self.assertEqual(out["sources"], ["hallmark", "sports1", "tsn"])          # sorted by name
        cursor = (self.now - 90) // 900 * 900
        self.assertEqual(out["coverage"]["tail_from"], cursor)
        for sid, ivs in out["intervals"].items():
            self.assertEqual(ivs[0][0], start)
            self.assertEqual(ivs[-1][1], end)            # stored + tail reach `to` (the time after the last sample is unknown)
            self.assertEqual(ivs[-1][2], "unknown")
            for a, b in zip(ivs, ivs[1:]):
                self.assertLessEqual(a[1], b[0] + 1e-6)
        self.assertTrue(all(b["bucket"] >= reports.st.bucket_of(start) - 900 for b in out["buckets"]))

    def test_http_routes(self):
        ctx = make_context(Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": ""}), self.store)
        httpd, base = _serve(make_handler(ctx))
        try:
            q = f"from={self.end - 3600}&to={self.end}&sources=sports1,tsn"
            status, headers, body = req(base, f"/v1/reports/data?{q}")
            self.assertEqual(status, 200, body)
            doc = json.loads(body)
            self.assertEqual(set(doc), {"from", "to", "step", "sources", "intervals", "buckets", "coverage", "last_sample", "ses"})
            self.assertEqual(set(doc["intervals"]), {"sports1", "tsn"})
            status, _, body = req(base, f"/v1/reports/states?{q}")
            self.assertNotIn("buckets", json.loads(body))
            status, _, body = req(base, f"/v1/reports/aggregates?{q}")
            self.assertNotIn("intervals", json.loads(body))
            self.assertEqual(req(base, f"/v1/reports/data?{q}&step=3600")[0], 400)
            self.assertEqual(req(base, "/v1/reports/data?from=10&to=5")[0], 400)
            self.assertEqual(req(base, f"/v1/reports/data?from=0&to={500 * 86400}")[0], 400)
            self.assertEqual(json.loads(req(base, "/v1/reports/sources")[2])["sources"], ["hallmark", "sports1", "tsn"])
            status, _, body = req(base, "/v1/reports/status")
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["backfill"]["done"])
        finally:
            httpd.shutdown()


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class ReportRollupUnit(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()

    def tearDown(self):
        self.store.close_pool()
        self.store.drop_schema()

    def _sample_ops(self, sid: str, t0: float, n: int, rate: float = 1e6) -> list[dict[str, Any]]:
        from metrics_service import schema as S
        ops = []
        for i in range(n):
            row = {c: 0 for c in S.ROW_COLUMNS}
            row.update(ts=t0 + i, bitrate_bps=rate, pcr_interval_max_ms=30.0)
            for c in S.NETWORK_COLUMNS:
                row[c] = None
            ops.append({"op": "sample", "origin": 1, "source_id": sid, "ts": t0 + i, "row": row, "srt": None, "active": True, "boot": ""})
        for i, op in enumerate(ops, 1):
            op["seq"] = i
        return ops

    def test_retention_and_purge(self):
        now = float(int(time.time() // 900) * 900)
        load(self.store, self._sample_ops("A", now - 3 * 3600, 3600) + [])
        roll = reports.ReportRollup(self.store, retention_days=400, clock=lambda: now)
        roll.run(60)
        with self.store._conn() as c:
            n15 = c.execute("SELECT count(*) FROM report_15m").fetchone()[0]
            self.assertGreater(n15, 0)
            c.execute("INSERT INTO report_15m (source_key, bucket) SELECT source_key, 900 FROM sources")
            c.execute('INSERT INTO report_intervals (source_key, start, "end", state) SELECT source_key, 0, 900, \'up\' FROM sources')
            pruned = roll.prune(c, now)
        self.assertEqual(pruned, {"report_15m": 1, "report_intervals": 1, "report_ses": 0})
        ctx = make_context(Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": ""}), self.store)
        httpd, base = _serve(make_handler(ctx))
        try:
            status, _, body = req(base, "/v1/admin/purge", "POST", {"scope": "stream", "stream_id": "A", "confirmation": "DELETE"})
            doc = json.loads(body)
            self.assertEqual(status, 200)
            self.assertEqual(set(doc), {"deleted", "report_aggregates_deleted"})
            self.assertEqual(doc["report_aggregates_deleted"]["report_15m"], n15)
            self.assertNotIn("report_15m", doc["deleted"])            # the cycle 11 owner-contract keys are unchanged
        finally:
            httpd.shutdown()
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM report_15m").fetchone()[0], 0)
            live = reports._meta(c, "live:")
        self.assertEqual(live["live:A"], now)          # `now` is a quarter edge; the clock may have passed another one since

    def test_two_runs_do_not_overlap(self):
        with self.store._conn() as c:
            c.execute("SELECT pg_advisory_lock(hashtext(%s))", (reports.LOCK,))
            try:
                self.assertTrue(reports.ReportRollup(self.store).run(5)["locked"])
            finally:
                c.execute("SELECT pg_advisory_unlock(hashtext(%s))", (reports.LOCK,))


if __name__ == "__main__":
    unittest.main()
