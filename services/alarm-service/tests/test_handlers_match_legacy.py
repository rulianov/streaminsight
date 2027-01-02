"""The service handler against the BASELINE ApiHandler with a real baseline Store on a temporary SQLite.

The same rows are seeded on both sides (legacy through SQL with explicit ids, the service through the ingest path), the same request
matrix goes to both servers, and status + body bytes must be equal (design 1.1 and 8.3). Rows include mixed-case stream ids (SQLite
BINARY order vs PostgreSQL collation), NULL pids, equal counts, equal ts, float ts and int/float values."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

from streamscope.app import ApiHandler
from streamscope.store import Store

from alarm_service.api import make_context, make_handler
from alarm_service.config import Config
from alarm_service.ingest import Delivered, decode

from .helpers import http_call, make_store, needs_pg, raised_env, serve


class StubManager:
    def __init__(self, store):
        self.store = store
        self.settings = {}


def seed_rows(base: float) -> list[tuple]:
    streams = ["NEWS1-1", "apbio-2", "Zed", "alpha", "SPORTS1_HD", "sports1_hd"]
    codes = [("NO_SIGNAL", 1), ("CC_ERRORS", 2), ("BITRATE_LOW", 2), ("rtp_loss", 3), ("PCR_JITTER", 3)]
    rows = []
    for i in range(1, 361):
        stream = streams[i % len(streams)]
        code, prio = codes[(i * 7) % len(codes)]
        ts = base + (i // 3) * 5.0 + (0.0 if i % 3 == 0 else 0.123456 * (i % 3))       # groups of equal and distinct ts
        pid = None if i % 4 == 0 else 256 + (i % 5)
        value = None if i % 5 == 0 else (i % 7 if i % 2 else (i % 7) + 0.25)
        rows.append((i, ts, stream, prio, code, f"msg {i % 9} for {stream}", pid, value))
    return rows


class Matrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from .helpers import PG_URL
        if not PG_URL:
            raise unittest.SkipTest("AL_TEST_DB_URL is not set (PostgreSQL needed)")
        cls.tmp = Path(tempfile.mkdtemp(prefix="al-legacy-")).resolve()
        cls.base = float(int(time.time()) - 2400)
        cls.rows = seed_rows(cls.base)
        # ---- legacy side
        cls.legacy_store = Store(cls.tmp / "legacy.db")
        for r in cls.rows:
            cls.legacy_store.db.execute("INSERT INTO alarms(id,ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?,?)", r)
        cls.legacy_store.db.commit()
        lhandler = type("LegacyHandler", (ApiHandler,), {"manager": StubManager(cls.legacy_store)})
        cls.lhttpd, cls.lport = serve(lhandler)
        # ---- service side
        cls.store = make_store()
        ops = []
        for seq, r in enumerate(cls.rows, 1):
            op = decode(Delivered("si.v1.alarm.raised", seq, raised_env(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7])), 0.0)
            ops.append(op)
        cls.store.apply_batch(ops, len(ops))
        cfg = Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": ""})
        cls.phttpd, cls.pport = serve(make_handler(make_context(cfg, cls.store)))

    @classmethod
    def tearDownClass(cls):
        for h in (cls.lhttpd, cls.phttpd):
            h.shutdown()
            h.server_close()
        cls.store.drop()

    # ------------------------------------------------------------------
    def both(self, method: str, path: str, **kw):
        legacy = http_call(self.lport, method, path, **kw)
        service = http_call(self.pport, method, path, **kw)
        return legacy, service

    def same(self, path: str, method: str = "GET", **kw):
        (ls, lh, lb), (ps, ph, pb) = self.both(method, path, **kw)
        self.assertEqual(ps, ls, f"{path}: status")
        self.assertEqual(pb, lb, f"{path}\nlegacy : {lb[:300]!r}\nservice: {pb[:300]!r}")
        self.assertEqual(ph.get("content-type"), lh.get("content-type"), path)
        self.assertEqual(ph.get("cache-control"), lh.get("cache-control"), path)
        self.assertEqual(ph.get("x-served-by"), "alarm-service")
        return ls, lb

    def q(self, **params):
        return urlencode({k: v for k, v in params.items() if v is not None})

    @property
    def window(self):
        return {"since": self.base - 1, "until": self.base + 700}

    # ------------------------------------------------------------------ list / summary / timeline
    def test_list_summary_timeline_filters(self):
        w = self.window
        variants = [
            {},
            {"stream_id": "NEWS1-1"}, {"stream_id": "apbio-2"}, {"stream_id": "nonexistent"},
            {"stream_ids": "NEWS1-1,apbio-2"}, {"stream_ids": "Zed,alpha,SPORTS1_HD"},
            {"priority": 1}, {"priority": 2}, {"priority": 3}, {"priorities": "1,2"}, {"priorities": "3"},
            {"code": "NO_SIGNAL"}, {"codes": "NO_SIGNAL"}, {"codes": "CC_ERRORS,rtp_loss"},
            {"pid": 257}, {"pid": 260},
            {"priorities": "1", "codes": "rtp_loss"},                   # whole group OR individual code
            {"priority": 2, "codes": "NO_SIGNAL"},
            {"stream_id": "Zed", "code": "CC_ERRORS", "pid": 258},
            {"stream_ids": "Zed,alpha", "priorities": "2,3", "pid": 256},
        ]
        for kind in ("list", "summary", "timeline"):
            for extra in variants:
                with self.subTest(kind=kind, extra=extra):
                    self.same(f"/api/alarms/{kind}?" + self.q(**w, **extra))

    def test_search_records_and_csv(self):               # 2.10.0: one implementation over two stores
        from streamscope.app import ExtApiHandler
        handler = type("SearchHandler", (ExtApiHandler,), {"manager": StubManager(self.legacy_store), "log_message": lambda *a: None})
        httpd, port = serve(handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def same(path):
            (ls, _, lb), (ps, _, pb) = http_call(port, "GET", path), http_call(self.pport, "GET", path)
            self.assertEqual((ps, ls), (200, 200), path)
            self.assertEqual(pb, lb, path)
        w = self.window
        for extra in ({}, {"q": "msg cc"}, {"q": "3 zed"}, {"q": "msg_1"}, {"groups": "other"}, {"groups": "P1,other", "pid": 257},
                      {"exclude_codes": "NO_SIGNAL", "q": "news1"}, {"codes": "CC_ERRORS", "pid": "none"}):
            with self.subTest(extra=extra):
                same("/api/alarms/matches?" + self.q(**w, **extra))
                same("/api/alarms/records?" + self.q(**w, limit=50, **extra))
                same("/api/alarms/export.csv?" + self.q(**w, **extra))

    def test_limits(self):
        w = self.window
        for limit in ("50", "2000", "10000", "99999", "-1", "0", "1"):
            with self.subTest(limit=limit):
                self.same("/api/alarms/list?" + self.q(**w, limit=limit))
                self.same("/api/alarms/list?" + self.q(**w, stream_id="Zed", limit=limit))

    def test_timeline_buckets(self):
        w = self.window
        for buckets in ("1", "30", "120", "500", "5000"):
            with self.subTest(buckets=buckets):
                self.same("/api/alarms/timeline?" + self.q(**w, buckets=buckets))
                self.same("/api/alarms/timeline?" + self.q(**w, buckets=buckets, stream_id="alpha"))

    def test_minutes_form_with_explicit_until(self):
        until = self.base + 900
        for minutes in ("1", "5", "15", "60", "0.5"):
            with self.subTest(minutes=minutes):
                self.same("/api/alarms/list?" + self.q(until=until, minutes=minutes))
                self.same("/api/alarms/summary?" + self.q(until=until, minutes=minutes))
                self.same("/api/alarms/list?" + self.q(stream_id="Zed", until=until, minutes="15", limit=50))      # UI detail view

    def test_ties_equal_ts_and_equal_counts(self):
        # base-aligned groups of equal ts exist (i % 3 == 0); a narrow window keeps several rows of equal ts
        self.same("/api/alarms/list?" + self.q(since=self.base + 4.9, until=self.base + 5.1))
        self.same("/api/alarms/summary?" + self.q(since=self.base, until=self.base + 40))
        self.same("/api/alarms/timeline?" + self.q(since=self.base, until=self.base + 40, buckets="40"))

    def test_summary_last_message_is_of_all_time_not_the_window(self):
        # a window that excludes the newest rows of a (stream, code, pid): last_message still comes from outside the window
        self.same("/api/alarms/summary?" + self.q(since=self.base, until=self.base + 30))

    # ------------------------------------------------------------------ facets and the raw table route
    def test_facets(self):
        self.same("/api/alarms/facets")
        self.same("/api/alarms/facets?" + self.q(since=self.base + 100))
        self.same("/api/alarms/facets?since=")
        self.same("/api/alarms/facets?since=0")

    def test_plain_alarms_route(self):
        for query in ("", "limit=10", "limit=5000", "limit=99999", "limit=-1", "limit=0", "stream_id=Zed", "stream_id=Zed&limit=7",
                      "stream_id=nonexistent", f"since={self.base + 100}", f"since={self.base + 100}&stream_id=alpha&limit=20", "since=0", "stream_id="):
            with self.subTest(query=query):
                self.same("/api/alarms" + ("?" + query if query else ""))

    def test_head_matches_get(self):
        (ls, lh, lb), (ps, ph, pb) = self.both("HEAD", "/api/alarms/list?" + self.q(**self.window))
        self.assertEqual((ps, pb, ph.get("content-length")), (ls, lb, lh.get("content-length")))

    # ------------------------------------------------------------------ errors
    def test_errors_are_identical(self):
        w = self.window
        bad = [
            "/api/alarms/list?" + self.q(since=100, until=50),                 # time range is empty
            "/api/alarms/list?" + self.q(since=100, until=100),
            "/api/alarms/list?since=x",
            "/api/alarms/list?until=y",
            "/api/alarms/list?" + self.q(**w, limit="x"),
            "/api/alarms/list?" + self.q(**w, priority="x"),
            "/api/alarms/list?" + self.q(**w, pid="x"),
            "/api/alarms/summary?" + self.q(**w, priorities="1,x"),
            "/api/alarms/timeline?" + self.q(**w, buckets="x"),
            "/api/alarms/list?minutes=x",
            "/api/alarms?since=x", "/api/alarms?limit=x",
            "/api/alarms/facets?since=x",
        ]
        for path in bad:
            with self.subTest(path=path):
                status, body = self.same(path)
                self.assertEqual(status, 400, path)

    def test_unknown_get_subpath_is_404_html_with_the_same_status(self):
        (ls, _, _), (ps, _, _) = self.both("GET", "/api/alarms/nope")
        self.assertEqual((ls, ps), (404, 404))

    def test_post_and_delete_are_404_json(self):
        for method in ("POST", "DELETE"):
            for path in ("/api/alarms/list", "/api/alarms", "/api/alarms/summary"):
                with self.subTest(method=method, path=path):
                    status, body = self.same(path, method, body={})
                    self.assertEqual(status, 404)
                    self.assertEqual(body, b'{"error":"not found"}')


if __name__ == "__main__":
    unittest.main()
