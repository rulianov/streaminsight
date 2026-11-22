"""Cycle 22: GET /v1/alarms/counts (report-service input) and the alarm_counts_15m snapshot: counts equal a brute-force count of the
alarm rows (the monolith rollup's GROUP BY), the table keeps them after the rows are pruned, refresh is idempotent and single-runner."""
from __future__ import annotations

import json
import random
import time
import unittest

from alarm_service import counts as C
from alarm_service.api import make_context, make_handler
from alarm_service.config import Config

from .helpers import http_call, make_store, needs_pg, serve

CODES = [("NO_SIGNAL", 1), ("CC_ERROR", 1), ("PTS_ERROR", 2), ("PCR_JITTER", 3), ("INPUT_RECONNECT", 1), ("INPUT_FAILED", 1)]


def insert(store, rows):
    with store._conn() as conn:
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO alarms (id, ts, stream_id, priority, code, message, pid, value, origin, src_seq) "
                            "VALUES (%s, %s, %s, %s, %s, %s, NULL, NULL, 'legacy', 0)", rows)


def brute(rows, sources, start, end):
    out = {}
    for _id, ts, sid, prio, code, _msg in rows:
        if start <= ts < end and (sources is None or sid in sources):
            key = (sid, int(ts // 900) * 900, code, prio)
            out[key] = out.get(key, 0) + 1
    return sorted([*k, n] for k, n in out.items())


@needs_pg
class Counts(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.now = float(int(time.time()))
        rnd = random.Random(5)
        self.rows = []
        for i in range(3000):
            ts = self.now - rnd.uniform(0, 3 * 86400)
            code, prio = rnd.choice(CODES)
            self.rows.append((i + 1, ts, rnd.choice(["sports1", "hbo", "tsn"]), prio, code, f"m{i}"))
        insert(self.store, self.rows)

    def tearDown(self):
        self.store.drop()

    def test_live_counts_equal_a_brute_force_count(self):
        start, end = C.bucket_of(self.now - 2 * 86400), C.bucket_of(self.now) + 900
        got = self.store.alarm_counts(["sports1", "tsn"], start, end, 30)["rows"]
        self.assertEqual(got, brute(self.rows, {"sports1", "tsn"}, start, end))
        every = self.store.alarm_counts(None, start, end, 30)["rows"]
        self.assertEqual(every, brute(self.rows, None, start, end))

    def test_table_part_after_the_rows_are_pruned(self):
        # retention 2 days: the split is 1 day ago; buckets before it must come from the snapshot table
        out = self.store.refresh_counts(self.now, 2, 400)
        self.assertFalse(out["locked"])
        start, end = C.bucket_of(self.now - 3 * 86400) - 900, C.bucket_of(self.now) + 900
        before = self.store.alarm_counts(None, start, end, 2, now=self.now)["rows"]
        self.assertEqual(before, brute(self.rows, None, start, end))
        with self.store._conn() as conn:
            conn.execute("DELETE FROM alarms WHERE ts < %s", (C.split_ts(self.now, 2),))
        after = self.store.alarm_counts(None, start, end, 2, now=self.now)["rows"]
        self.assertEqual(after, before)
        with self.store._conn() as conn:
            self.assertGreater(conn.execute("SELECT count(*) FROM alarm_counts_15m WHERE bucket < %s", (C.split_ts(self.now, 2),)).fetchone()[0], 0)

    def test_refresh_is_idempotent_and_single_runner(self):
        self.store.refresh_counts(self.now, 30, 400)
        with self.store._conn() as conn:
            first = conn.execute("SELECT * FROM alarm_counts_15m ORDER BY 1, 2, 3, 4").fetchall()
        self.store.refresh_counts(self.now, 30, 400)
        with self.store._conn() as conn:
            self.assertEqual(conn.execute("SELECT * FROM alarm_counts_15m ORDER BY 1, 2, 3, 4").fetchall(), first)
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (C.LOCK,))
                with self.store._conn() as other:
                    self.assertTrue(C.refresh(other, self.now, 30, 400)["locked"])

    def test_counts_retention(self):
        insert(self.store, [(99999, self.now - 500 * 86400, "old", 1, "NO_SIGNAL", "x")])
        out = self.store.refresh_counts(self.now, 30, 400)
        self.assertGreaterEqual(out["pruned"], 1)

    def test_http(self):
        ctx = make_context(Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": ""}), self.store)
        httpd, port = serve(make_handler(ctx))
        try:
            start, end = C.bucket_of(self.now - 86400), C.bucket_of(self.now) + 900
            status, headers, body = http_call(port, "GET", f"/v1/alarms/counts?sources=sports1&from={start}&to={end}&reasons=1")
            self.assertEqual(status, 200, body)
            doc = json.loads(body)
            self.assertEqual(doc["columns"], ["source", "bucket", "code", "priority", "n"])
            self.assertEqual(doc["rows"], brute(self.rows, {"sports1"}, start, end))
            want = sorted([ts, sid, code, msg] for _i, ts, sid, _p, code, msg in self.rows
                          if sid == "sports1" and code in C.REASON_CODES and start <= ts < end)
            self.assertEqual(doc["reasons"], want)
            self.assertEqual(headers.get("x-served-by"), "alarm-service")
            self.assertEqual(http_call(port, "GET", "/v1/alarms/counts?from=5&to=1")[0], 400)
            self.assertEqual(http_call(port, "GET", "/v1/alarms/counts?from=1")[0], 400)
            self.assertEqual(http_call(port, "GET", f"/v1/alarms/counts?from=1&to=2&step=60")[0], 400)
            many = ",".join(f"s{i}" for i in range(501))
            self.assertEqual(http_call(port, "GET", f"/v1/alarms/counts?from=1&to=2&sources={many}")[0], 400)
            self.assertNotIn("reasons", json.loads(http_call(port, "GET", f"/v1/alarms/counts?from={start}&to={end}")[2]))
        finally:
            httpd.shutdown()


if __name__ == "__main__":
    unittest.main()
