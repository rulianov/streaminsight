"""Cycle 22: GET /v1/scte35/counts (report-service input) and scte35_counts_15m: counts equal a brute-force count of the live events
(the monolith rollup's GROUP BY), file-analysis rows are not counted, the table keeps the counts after the rows are pruned."""
from __future__ import annotations

import json
import random
import time
import unittest

from scte35_service import counts as C
from scte35_service.api import make_context, make_handler
from scte35_service.config import Config

from .helpers import http_call, make_store, needs_pg, serve


def insert(store, rows):
    with store._conn() as conn:
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO scte35 (id, ts, stream_id, command, data, derived_exact, origin, kind, src_seq) "
                            "VALUES (%s, %s, %s, %s, '{}', true, %s, %s, 0)", rows)


def brute(rows, sources, start, end):
    out = {}
    for _id, ts, sid, cmd, _origin, kind in rows:
        if kind == "live" and start <= ts < end and (sources is None or sid in sources):
            key = (sid, int(ts // 900) * 900, cmd)
            out[key] = out.get(key, 0) + 1
    return sorted([*k, n] for k, n in out.items())


@needs_pg
class Counts(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.now = float(int(time.time()))
        rnd = random.Random(3)
        self.rows = []
        for i in range(2000):
            kind = "file" if i % 10 == 0 else "live"
            self.rows.append((i + 1, self.now - rnd.uniform(0, 3 * 86400), rnd.choice(["sports1", "hallmark"]),
                              rnd.choice(["splice_insert", "time_signal"]), "analysis" if kind == "file" else "legacy", kind))
        insert(self.store, self.rows)

    def tearDown(self):
        self.store.drop()

    def test_counts_and_snapshot(self):
        start, end = C.bucket_of(self.now - 3 * 86400) - 900, C.bucket_of(self.now) + 900
        live = self.store.scte35_counts(None, start, end, 30, now=self.now)
        self.assertEqual(live, brute(self.rows, None, start, end))
        self.assertEqual(self.store.scte35_counts(["sports1"], start, end, 30, now=self.now), brute(self.rows, {"sports1"}, start, end))
        self.assertFalse(self.store.refresh_counts(self.now, 2, 400)["locked"])
        with self.store._conn() as conn:
            conn.execute("DELETE FROM scte35 WHERE ts < %s", (C.split_ts(self.now, 2),))
        self.assertEqual(self.store.scte35_counts(None, start, end, 2, now=self.now), live)

    def test_http(self):
        ctx = make_context(Config.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": ""}), self.store)
        httpd, port = serve(make_handler(ctx))
        try:
            start, end = C.bucket_of(self.now - 86400), C.bucket_of(self.now) + 900
            status, headers, body = http_call(port, "GET", f"/v1/scte35/counts?sources=hallmark&from={start}&to={end}")
            self.assertEqual(status, 200, body)
            doc = json.loads(body)
            self.assertEqual(doc["rows"], brute(self.rows, {"hallmark"}, start, end))
            self.assertEqual(doc["columns"], ["source", "bucket", "command", "n"])
            self.assertEqual(http_call(port, "GET", "/v1/scte35/counts?from=9&to=1")[0], 400)
        finally:
            httpd.shutdown()


if __name__ == "__main__":
    unittest.main()
