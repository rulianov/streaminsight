"""2.6.0 `GET /api/learn-normal/{id}` on PostgreSQL: the same proposal as the pure function. Needs MS_TEST_DB_URL."""
from __future__ import annotations

import json
import time
import unittest
import urllib.error
import urllib.request

from streamscope import profiles

from metrics_service import channels
from metrics_service import schema as S
from metrics_service.api import make_context, make_handler
from metrics_service.config import Config
from metrics_service.spike import load_ops

from .helpers import PG_URL, scratch_store
from .parity import _serve

SECONDS = 4000


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Learn(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()
        self.addCleanup(self.store.close_pool)
        self.addCleanup(self.store.drop_schema)
        first = float(int(time.time())) - SECONDS
        self.rows, ops = [], []
        for i in range(SECONDS):
            row = {c: 0 for c in S.ROW_COLUMNS}
            row.update({c: None for c in S.NETWORK_COLUMNS})
            row.update(ts=first + i, bitrate_bps=6e6, pcr_interval_max_ms=30.0, df_ms=80.0, pcr_oj_ms=4.0, ses_flags=0)
            self.rows.append(tuple(row[c] for c in profiles.COLUMNS))
            ops.append({"op": "sample", "origin": 1, "source_id": "A", "ts": first + i, "row": row, "srt": None,
                        "active": True, "boot": "", "seq": i + 1})
        load_ops(self.store, ops)
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": ""})
        self.httpd, self.url = _serve(make_handler(make_context(cfg, self.store)))
        self.addCleanup(self.httpd.shutdown)

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=30) as answer:
            return json.loads(answer.read())

    def test_proposal(self):
        got = self.get("/api/learn-normal/A?hours=2")
        want = profiles.propose("A", self.rows, 2, got["since"], got["until"])
        self.assertEqual(got, want)
        self.assertEqual((got["samples"]["used"], got["values"]["df_limit_ms"]), (SECONDS, 120.0))
        unknown = self.get("/api/learn-normal/none")
        self.assertEqual((unknown["enough"], unknown["samples"]["total"]), (False, 0))

    def test_unknown_and_deleted_channels(self):
        class Sources:
            def request(self, method, target, body=None, **_):
                if target == "/v1/sources/A":
                    return 200, {}, b"{}"
                return 404, {}, b'{"error":"unknown input"}'

        cfg = Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": ""})
        ctx = make_context(cfg, self.store)
        ctx.registry = channels.Registry(Sources())
        httpd, url = _serve(make_handler(ctx))
        self.addCleanup(httpd.shutdown)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(url + "/api/learn-normal/none", timeout=30)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()
        # deleted and added again: nothing from before counts
        post = urllib.request.Request(url + "/v1/admin/removed", data=b'{"source_id":"A"}', method="POST",
                                      headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(post, timeout=30) as answer:
            self.assertEqual(json.loads(answer.read()), {"recorded": True})
        with urllib.request.urlopen(url + "/api/learn-normal/A?hours=2", timeout=30) as answer:
            self.assertEqual(json.loads(answer.read())["samples"]["total"], 0)
        with urllib.request.urlopen(url + "/v1/admin/removed", timeout=30) as answer:
            self.assertIn("A", json.loads(answer.read())["removed"])


if __name__ == "__main__":
    unittest.main()
