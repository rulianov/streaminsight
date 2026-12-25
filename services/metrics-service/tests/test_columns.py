"""Timeline columns (`?format=columns`): the same samples give the same answer from SQLite (Docker) and PostgreSQL (Kubernetes), and the
1-minute roll-ups give what the 1 s rows give, including the bucket that straddles the roll-up watermark."""
from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from streamscope import history
from streamscope.store import Store

from metrics_service import rollup
from metrics_service.spike import ops_from_sqlite

from .helpers import PG_URL, load, make_legacy, scratch_store

SECONDS = 2 * 3600
FIELDS = ["bitrate_bps", "df_ms", "loss_ts_packets", "pcr_drift_ppm"]


def main_values(answer: dict) -> dict:
    """What the graphs draw: every statistic both stores can give."""
    return {f: {k: v for k, v in column.items() if v is not None and (f == "bitrate_bps" or k in ("max", "sum") or f == "pcr_drift_ppm")}
            for f, column in answer["fields"].items()}


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set (PostgreSQL needed)")
class Columns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ms-columns-"))
        cls.base = float(int(time.time() - SECONDS - 300) // 3600 * 3600)
        make_legacy(cls.tmp / "legacy.db", cls.base, SECONDS, streams=("A",), srt_stream="SRT1")
        cls.sqlite = Store(cls.tmp / "legacy.db")
        cls.pg = scratch_store()
        load(cls.pg, ops_from_sqlite(cls.tmp / "legacy.db"))

    @classmethod
    def tearDownClass(cls):
        cls.pg.close_pool()
        cls.pg.drop_schema()
        cls.sqlite.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def series(self, store, since, until, step):
        rows = store.column_rows("A", since, until, step, FIELDS)
        return history.series_columns(rows, since, until, step, FIELDS)

    def test_sqlite_and_postgresql_agree_before_and_after_the_rollup(self):
        since, until = self.base, self.base + SECONDS
        expected = {step: main_values(self.series(self.sqlite, since, until, step)) for step in (10, 60, 600)}
        for step, want in expected.items():
            self.assertEqual(main_values(self.series(self.pg, since, until, step)), want, step)
        rates = history.bitrate_columns(self.sqlite, "A", since, until, 120, None, {256: "Video"}, time.time())
        self.assertEqual(history.bitrate_columns(self.pg, "A", since, until, 120, None, {256: "Video"}, time.time()), rates)
        rollup.run(self.pg, rollup_lag_s=0.0)
        with self.pg._conn() as conn:                    # a watermark in the middle of a 600 s bucket
            conn.execute("UPDATE meta SET value = %s::jsonb WHERE key = 'rollup_watermark'", (repr(self.base + 3600 + 240),))
        for step, want in expected.items():
            self.assertEqual(main_values(self.series(self.pg, since, until, step)), want, step)
        self.assertEqual(history.bitrate_columns(self.pg, "A", since, until, 120, None, {256: "Video"}, time.time()), rates)

    def test_min_step_below_the_raw_floor(self):
        self.pg._floor_cache = (self.pg.clock(), self.base + 3600)
        try:
            self.assertEqual(history.step_for(self.pg, self.base, self.base + 900), 60)
            self.assertEqual(history.step_for(self.pg, self.base + 3600, self.base + 4500), 1)
        finally:
            self.pg._floor_cache = (0.0, 0.0)


if __name__ == "__main__":
    unittest.main()
