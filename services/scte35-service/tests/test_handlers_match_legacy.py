"""The service handler against the BASELINE ApiHandler with a real baseline Store on a temporary SQLite (design 1.2, 10.2).

The same events go into both sides: the baseline through Store.scte35() (the monolith's own insert), the service through the ingest
path (legacy-bridge envelopes built from the rows SQLite stored: id, ts, command, event_id, pts_time exactly as read back). A large
request matrix then goes to both servers and status + body bytes must be equal, or both connections must drop (OverflowError)."""
from __future__ import annotations

import gzip
import itertools
import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

from streamscope.app import ApiHandler
from streamscope.store import Store

from scte35_service.api import make_context, make_handler
from scte35_service.config import Config
from scte35_service.ingest import Delivered, decode

from .helpers import PG_URL, http_call, legacy_event_env, make_store, sample_event, serve

SUMMARY_KEYS = {"id", "ts", "stream_id", "command", "pid", "event_id", "out", "out_source", "immediate", "pts_s", "pts", "preroll_s",
                "duration_s", "auto_return", "segmentation", "stream_time_s", "packet", "crc_ok"}
STREAMS = ["hallmark", "Hallmark", "hallmark-161", "file:SCTE35_cdl.ts", "file:BackToBack.ts", "SPORTS1_HD", "sports1_hd", "Zed", "alpha"]


class StubManager:
    def __init__(self, store):
        self.store = store
        self.settings = {}


def seed_events(base: float, n: int = 480, seed: int = 11) -> list[tuple[str, dict]]:
    rng = random.Random(seed)
    out = []
    for i in range(n):
        stream = rng.choice(STREAMS)
        ts = base + (i // 4) * 7.0 + (0.0 if i % 4 < 2 else 0.5)                      # pairs of equal ts (ties) and distinct ts
        pid = rng.choice([1010, 1010, 1011, 1011, 500, None])
        extra = {}
        if rng.random() < 0.08:
            extra["crc_ok"] = False
        elif rng.random() < 0.03:
            extra.pop("crc_ok", None)
        event = sample_event(ts, rng, pid=pid, **extra)
        if rng.random() < 0.03:
            del event["crc_ok"]
        if rng.random() < 0.05:
            event["detail"] = {}                                                        # no flags at all
        if rng.random() < 0.04:
            event["note"] = "50% off_100 \\ \"quoted\" é"                               # LIKE metacharacters in data
        out.append((stream, event))
    return out


class Pair:
    """Baseline handler + service handler over the same events."""

    def __init__(self, events: list[tuple[str, dict]], extra_sqlite_rows: list[tuple] | None = None) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sc-legacy-")).resolve()
        self.legacy_store = Store(self.tmp / "legacy.db")
        for stream, event in events:
            self.legacy_store.scte35(stream, event)
        for row in extra_sqlite_rows or []:
            self.legacy_store.db.execute("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?)", row)
        self.legacy_store.db.commit()
        self.rows = [tuple(r) for r in self.legacy_store.db.execute(
            "SELECT id, ts, stream_id, command, event_id, pts_time, data FROM scte35 ORDER BY id").fetchall()]
        handler = type("LegacyHandler", (ApiHandler,), {"manager": StubManager(self.legacy_store)})
        self.lhttpd, self.lport = serve(handler)
        self.store = make_store()
        ops = []
        for seq, (rid, ts, stream, command, event_id, pts_time, data) in enumerate(self.rows, 1):
            event = json.loads(data)
            env = legacy_event_env(rid, ts, stream, event, command=command, event_id=event_id, pts_time=pts_time)
            ops.append(decode(Delivered("si.v1.scte35.event", seq, env), time.time(), 1e12, 0.0))
        self.store.apply_batch(ops, len(ops))
        cfg = Config.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": ""})
        self.phttpd, self.pport = serve(make_handler(make_context(cfg, self.store)))

    def close(self) -> None:
        for h in (self.lhttpd, self.phttpd):
            h.shutdown()
            h.server_close()
        self.store.drop()


class ParityCase(unittest.TestCase):
    pair: Pair
    compared = 0

    def both(self, method: str, path: str, **kw):
        return (http_call(self.pair.lport, method, path, dropped_ok=True, **kw),
                http_call(self.pair.pport, method, path, dropped_ok=True, **kw))

    def same(self, path: str, method: str = "GET", **kw):
        (ls, lh, lb), (ps, ph, pb) = self.both(method, path, **kw)
        type(self).compared += 1
        self.assertEqual(ps, ls, f"{path}: status (legacy {ls}, service {ps})")
        self.assertEqual(pb, lb, f"{path}\nlegacy : {lb[:300]!r}\nservice: {pb[:300]!r}")
        if ls is not None:
            self.assertEqual(ph.get("content-type"), lh.get("content-type"), path)
            self.assertEqual(ph.get("cache-control"), lh.get("cache-control"), path)
            self.assertEqual(ph.get("x-served-by"), "scte35-service")
        return ls, lb

    def q(self, **params):
        return urlencode({k: v for k, v in params.items() if v is not None})


@unittest.skipUnless(PG_URL, "SC_TEST_DB_URL is not set (PostgreSQL needed)")
class Matrix(ParityCase):
    @classmethod
    def setUpClass(cls):
        cls.base = float(int(time.time()) - 5000)
        cls.events = seed_events(cls.base)
        cls.pair = Pair(cls.events)
        cls.window = {"since": cls.base - 1, "until": cls.base + 3000}
        cls.rows = cls.pair.rows
        cls.present_event_ids = sorted({r[4] for r in cls.rows if r[4] is not None})

    @classmethod
    def tearDownClass(cls):
        cls.pair.close()
        print(f"\n[parity] {Matrix.compared} request pairs compared")

    # ------------------------------------------------------------------ single filters
    def test_no_filter_defaults(self):
        for query in ("", "limit=2000", "limit=10000"):
            self.same("/api/scte35" + ("?" + query if query else ""))

    def test_windows(self):
        b = self.base
        for since, until in [(b - 1, None), (None, b + 100), (b + 50, b + 200), (b + 50, b + 50), (b + 200, b + 50), (b, b),
                             (b + 7, b + 7), (b + 7.25, b + 7.25), (0, None), (None, 0), ("-1", None), (None, "1e12"),
                             ("1e308", None), ("-1e308", None), ("inf", None), ("-inf", None), (None, "inf"), (None, "-inf"),
                             ("nan", None), (None, "nan"), ("NaN", "nan"), ("1e400", None), (None, "1e400"), ("-1e400", "1e400"),
                             (" 5 ", None), ("0x10", None), ("1_000", None), ("", ""), ("abc", None), (None, "abc"), ("1,5", None),
                             ("0", "0"), ("0.0", None), ("-0", None), (".5", None), ("5.", None), ("1e3", None), ("٣", None)]:
            for extra in ({}, {"limit": "5"}):
                with self.subTest(since=since, until=until, extra=extra):
                    self.same("/api/scte35?" + self.q(since=since, until=until, **extra))

    def test_stream_and_command(self):
        w = self.window
        for stream in STREAMS + ["nonexistent", "HALLMARK", "hallmark ", "", "file:", "file:SCTE35_CDL.ts", "é", "%", "a'b", 'a"b']:
            with self.subTest(stream=stream):
                self.same("/api/scte35?" + self.q(**w, stream_id=stream))
                self.same("/api/scte35?" + self.q(stream_id=stream))
                self.same("/api/scte35?" + self.q(**w, stream_id=stream, limit=3))
        for command in ["time_signal", "splice_insert", "splice_null", "TIME_SIGNAL", "nope", "", "time_signal "]:
            with self.subTest(command=command):
                self.same("/api/scte35?" + self.q(**w, command=command))
                self.same("/api/scte35?" + self.q(command=command, limit=7))

    def test_event_id(self):
        w = self.window
        values = [str(v) for v in self.present_event_ids] + ["0", "-1", "1", "7", "4242", str(1 << 33), str(2 ** 63 - 1), str(-2 ** 63),
                                                            " 7", "+7", "7 ", "0x7", "7.0", "abc", "1_0", "", "٧"]
        for value in values:
            with self.subTest(event_id=value):
                self.same("/api/scte35?" + self.q(**w, event_id=value))
                self.same("/api/scte35?" + self.q(event_id=value, stream_id="hallmark"))

    def test_event_id_overflow_drops_the_connection_on_both_sides(self):
        for value in (str(2 ** 63), str(-2 ** 63 - 1), "99999999999999999999", str(10 ** 40)):
            for extra in ({}, {"since": "nan"}, {"pid": "x"}):
                with self.subTest(value=value, extra=extra):
                    (ls, _, _), (ps, _, _) = self.both("GET", "/api/scte35?" + self.q(event_id=value, **extra))
                    self.assertIsNone(ls, "the monolith drops the connection (OverflowError is not caught)")
                    self.assertIsNone(ps)

    def test_pid_post_filter(self):
        w = self.window
        for pid in ["1010", "1011", "500", "0", "-1", "99999", " 1010", "1010 ", "+1010", "1_010", "1010.0", "abc", "", "0x3F2", "٣"]:
            with self.subTest(pid=pid):
                self.same("/api/scte35?" + self.q(**w, pid=pid))
                self.same("/api/scte35?" + self.q(**w, pid=pid, limit=4))
                self.same("/api/scte35?" + self.q(pid=pid, stream_id="hallmark", command="splice_insert"))

    def test_pid_garbage_is_400_only_when_a_candidate_row_exists(self):
        far = self.base + 10 ** 6
        self.same("/api/scte35?" + self.q(since=far, pid="abc"))                      # no candidate: []
        status, _ = self.same("/api/scte35?" + self.q(since=self.base - 1, pid="abc"))
        self.assertEqual(status, 400)

    def test_flags(self):
        w = self.window
        for key in ("immediate", "out_of_network"):
            for value in ("1", "0", "x", "", "true", "01", " 1", "2", "-1"):
                with self.subTest(**{key: value}):
                    self.same("/api/scte35?" + self.q(**w, **{key: value}))
                    self.same("/api/scte35?" + self.q(**w, **{key: value}, limit=3))
        for value in ("1", "0", "x", "", "true", "01", " 1", "2"):
            with self.subTest(crc_bad=value):
                self.same("/api/scte35?" + self.q(**w, crc_bad=value))
                self.same("/api/scte35?" + self.q(crc_bad=value, stream_id="hallmark"))

    def test_segmentation(self):
        w = self.window
        for value in ["0x34", "0x35", "provider", "PROVIDER", "Provider Placement", "provider placement opportunity start", "end", "End",
                      " ", "  start", "0x", "x34", "nope", "é", "%", "_", "\\", "Opportunity  Start", "0X34", "ProViDeR aDvErTiSeMeNt",
                      "İ", "ß", "K"]:
            with self.subTest(segmentation=value):
                self.same("/api/scte35?" + self.q(**w, segmentation=value))
                self.same("/api/scte35?" + self.q(**w, segmentation=value, limit=2))

    def test_q_like(self):
        w = self.window
        values = ["CUEI", "cuei", "CuEi", "Provider Placement", "provider placement", "time_signal", "TIME_SIGNAL", "%", "_", "\\", "\\\\",
                  "50%", "off_100", "50% off_100", "50% off_100 \\", "a%b", "\"", "\"quoted\"", "é", "É", "K", "K", "İ", "i",
                  "0x34", "pid", "1010", "tag", "avail", "descriptors", ":", ", ", "{", "}", "[", "]", "'", "--", ";", "(", ")",
                  "x" * 10, "x" * 300, "%%", "__", "%_", "\\%", "\\_", "é", "\U0001f600", "\\u00e9", "\\u", "NaN", "null", "true"]
        for value in values:
            with self.subTest(q=value):
                self.same("/api/scte35?" + self.q(**w, q=value))
                self.same("/api/scte35?" + self.q(q=value, limit=5))
                self.same("/api/scte35?" + self.q(**w, q=value, stream_id="hallmark", pid="1010"))

    def test_q_nul_and_long_patterns(self):
        w = self.window
        for value in ("%00", "a%00b", "%00%00", "CUEI%00"):
            with self.subTest(q=value):
                self.same("/api/scte35?" + "q=" + value + "&" + self.q(**w))
        for n in (49990, 50000, 50001):
            with self.subTest(n=n):
                self.same("/api/scte35?" + self.q(q="a" * (n - 2)))      # the pattern is q + the two %, so the limit sits at len(q) = 49998

    def test_nul_in_other_strings(self):
        w = self.window
        for key in ("stream_id", "command", "segmentation"):
            with self.subTest(key=key):
                self.same(f"/api/scte35?{key}=a%00b&" + self.q(**w))
                self.same(f"/api/scte35?{key}=%00&" + self.q(**w))

    def test_limits_plain_and_post_mode(self):
        w = self.window
        for limit in ("-1", "-2", "0", "1", "2", "7", "50", "2000", "10000", "10001", "99999", "abc", "", " 5", "5.0", "-0", "+3",
                      str(-2 ** 63), str(-2 ** 63 - 1), str(2 ** 63), "99999999999999999999", "-99999999999999999999"):
            for extra in ({}, {"pid": "1010"}, {"immediate": "1"}, {"out_of_network": "0"}, {"segmentation": "start"}, {"crc_bad": "1"},
                          {"stream_id": "hallmark"}, {"q": "CUEI"}, {"immediate": "x"}, {"pid": ""}):
                with self.subTest(limit=limit, extra=extra):
                    self.same("/api/scte35?" + self.q(**w, limit=limit, **extra))

    def test_post_mode_limit_zero_returns_one_row(self):
        status, body = self.same("/api/scte35?" + self.q(**self.window, pid="1010", limit="0"))
        self.assertEqual(len(json.loads(body)), 1)

    def test_ties_equal_ts(self):
        b = self.base
        # groups of 4 events: two with ts b + 7k, two with b + 7k + 0.5
        for k in range(6):
            self.same("/api/scte35?" + self.q(since=b + 7 * k, until=b + 7 * k))
            self.same("/api/scte35?" + self.q(since=b + 7 * k - 0.1, until=b + 7 * k + 1, limit=2))
            self.same("/api/scte35?" + self.q(since=b + 7 * k - 0.1, until=b + 7 * k + 1, limit=3, stream_id="hallmark"))
            self.same("/api/scte35?" + self.q(since=b + 7 * k - 0.1, until=b + 7 * k + 1, pid="1010", limit=2))

    def test_random_combinations(self):
        rng = random.Random(2024)
        pools = {
            "since": [None, self.base - 1, self.base + 100, self.base + 700, "0"],
            "until": [None, self.base + 300, self.base + 3000, self.base + 700],
            "stream_id": [None, None, "hallmark", "Hallmark", "file:SCTE35_cdl.ts", "SPORTS1_HD", "sports1_hd", "nonexistent"],
            "command": [None, None, "time_signal", "splice_insert", "splice_null"],
            "event_id": [None, None, None, "7", "4242", str(1 << 33), "0"],
            "pid": [None, None, "1010", "1011", "500", "99"],
            "immediate": [None, None, "1", "0", "x"],
            "out_of_network": [None, None, "1", "0"],
            "segmentation": [None, None, "0x34", "end", "provider advertisement", "Start"],
            "q": [None, None, None, "CUEI", "cuei", "Provider", "50%", "_100", "time"],
            "crc_bad": [None, None, None, "1", "0"],
            "limit": [None, None, "1", "3", "10", "50", "-1", "0", "10000"],
        }
        for _ in range(450):
            params = {k: rng.choice(v) for k, v in pools.items()}
            with self.subTest(params={k: v for k, v in params.items() if v is not None}):
                self.same("/api/scte35?" + self.q(**params))

    # ------------------------------------------------------------------ facets
    def test_facets(self):
        self.same("/api/scte35/facets")
        self.same("/api/scte35/facets?since=1&until=2&limit=3&stream_id=hallmark&q=x")        # every parameter is ignored
        self.same("/api/scte35/facets?since=nan")

    def test_facets_ties_on_equal_counts(self):
        events = [(s, sample_event(self.base + i, random.Random(i), command=c))
                  for i, (s, c) in enumerate([("b", "x"), ("a", "y"), ("c", "x"), ("B", "y"), ("A", "x"), ("c", "y"), ("a", "x"),
                                              ("b", "y"), ("B", "x"), ("A", "y"), ("é", "x"), ("é", "y"), ("Z", "z"), ("z", "z")])]
        pair = Pair(events)
        try:
            (ls, _, lb), (ps, _, pb) = (http_call(pair.lport, "GET", "/api/scte35/facets"), http_call(pair.pport, "GET", "/api/scte35/facets"))
            self.assertEqual((ps, pb), (ls, lb), f"legacy {lb!r}\nservice {pb!r}")
            self.assertGreater(len(json.loads(lb)["streams"]), 4)
        finally:
            pair.close()

    # ------------------------------------------------------------------ the rest of the surface
    def test_head_matches_get(self):
        for path in ("/api/scte35?" + self.q(**self.window), "/api/scte35/facets"):
            (ls, lh, lb), (ps, ph, pb) = self.both("HEAD", path)
            self.assertEqual((ps, pb, ph.get("content-length")), (ls, lb, lh.get("content-length")), path)

    def test_errors(self):
        for path in ["/api/scte35?since=x", "/api/scte35?until=y", "/api/scte35?event_id=x", "/api/scte35?limit=x",
                     "/api/scte35?since=1&limit=x", "/api/scte35?since=x&limit=y", "/api/scte35?" + self.q(**self.window, pid="x"),
                     "/api/scte35?since=%ff", "/api/scte35?q=%ff&limit=2", "/api/scte35?since=1&since=2", "/api/scte35?limit=1&limit=x"]:
            with self.subTest(path=path):
                self.same(path)

    def test_unknown_get_subpaths(self):
        for path in ["/api/scte35/", "/api/scte35/x", "/api/scte35/facets/", "/api/scte35/facets/x", "/api/scte35//", "/api/scte35/../x",
                     "/api/scte35/%2e%2e/x", "/api/scte35/events", "/api/scte35/index.html"]:
            with self.subTest(path=path):
                (ls, _, _), (ps, _, _) = self.both("GET", path)
                self.assertEqual(ps, ls, path)
                self.assertEqual(ls, 404)

    def test_post_and_delete_are_404_json(self):
        for method in ("POST", "DELETE"):
            for path in ("/api/scte35", "/api/scte35/facets", "/api/scte35/x", "/api/scte35?limit=1"):
                with self.subTest(method=method, path=path):
                    status, body = self.same(path, method, body={})
                    self.assertEqual((status, body), (404, b'{"error":"not found"}'))

    def test_other_methods_are_refused_like_legacy(self):
        # ApiHandler has do_PUT / do_PATCH / do_OPTIONS for other features; for this path they answer 404, on both sides
        for method in ("PUT", "PATCH", "OPTIONS"):
            (ls, _, _), (ps, _, _) = self.both(method, "/api/scte35")
            self.assertEqual((ps, ls), (404, 404))

    # ------------------------------------------------------------------ cycle 23 W3: summary rows, one event, incremental since, gzip
    def test_summary_fields(self):
        w = self.window
        for extra in ({}, {"limit": 7}, {"pid": "1010"}, {"out_of_network": "1"}, {"out_of_network": "0"}, {"segmentation": "start"},
                      {"stream_id": "hallmark", "limit": 3}, {"crc_bad": "1"}, {"q": "CUEI"}, {"fields": ""}, {"fields": "full"},
                      {"fields": "SUMMARY"}):
            with self.subTest(extra=extra):
                self.same("/api/scte35?" + self.q(**w, **{"fields": "summary", **extra}))
        status, body = self.same("/api/scte35?" + self.q(**w, fields="summary", limit=50))
        rows = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(rows and all(set(r) <= SUMMARY_KEYS for r in rows))

    def test_incremental_since(self):
        newest = max(r[1] for r in self.rows)
        for since in (newest, newest - 7, newest - 30, newest + 1):
            with self.subTest(since=since):
                self.same("/api/scte35?" + self.q(since=since, fields="summary"))
                self.same("/api/scte35?" + self.q(since=since))

    def test_one_event_by_id(self):
        some = [r[0] for r in self.rows[:5]] + [r[0] for r in self.rows[-3:]]
        for row_id in some + [0, 999999999, 10 ** 17]:
            with self.subTest(id=row_id):
                self.same(f"/api/scte35/{row_id}")
        status, body = self.same(f"/api/scte35/{some[0]}")
        self.assertEqual((status, list(json.loads(body))), (200, ["id", "ts", "stream_id", "command", "event_id", "pts_time", "data"]))
        self.assertEqual(self.same("/api/scte35/999999999")[0], 404)

    def test_gzip_when_accepted(self):
        path = "/api/scte35?" + self.q(**self.window)
        for accept in ("gzip", "gzip, deflate, br", "br;q=1, gzip;q=0.5", "gzip;q=0", "identity", "deflate"):
            with self.subTest(accept=accept):
                (ls, lh, lb), (ps, ph, pb) = self.both("GET", path, headers={"Accept-Encoding": accept})
                self.assertEqual((ps, ph.get("content-encoding"), ph.get("vary")), (ls, lh.get("content-encoding"), lh.get("vary")))
                self.assertEqual(gzip.decompress(pb) if ph.get("content-encoding") else pb,
                                 gzip.decompress(lb) if lh.get("content-encoding") else lb)
        (_, lh, lb), _ = self.both("GET", path, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(lh.get("content-encoding"), "gzip")

    def test_truncation_header(self):
        from streamscope.store import Store as LegacyStore
        from scte35_service import store as svc_store
        old = (LegacyStore.SCTE_CANDIDATES, svc_store.POST_CANDIDATES)
        LegacyStore.SCTE_CANDIDATES = svc_store.POST_CANDIDATES = 40
        try:
            for extra in ({"pid": "500"}, {"pid": "1010", "limit": 3}, {"out_of_network": "1", "limit": 5000}):
                with self.subTest(extra=extra):
                    (ls, lh, lb), (ps, ph, pb) = self.both("GET", "/api/scte35?" + self.q(**self.window, **extra))
                    self.assertEqual((ps, pb, ph.get("x-si-truncated")), (ls, lb, lh.get("x-si-truncated")))
            (_, lh, _), _ = self.both("GET", "/api/scte35?" + self.q(**self.window, out_of_network="1", limit=5000))
            self.assertEqual(lh.get("x-si-truncated"), "1")
        finally:
            LegacyStore.SCTE_CANDIDATES, svc_store.POST_CANDIDATES = old

    def test_returned_rows_have_the_legacy_shape(self):
        status, body = self.same("/api/scte35?" + self.q(**self.window, limit=5))
        row = json.loads(body)[0]
        self.assertEqual(list(row), ["id", "ts", "stream_id", "command", "event_id", "pts_time", "data"])
        self.assertIsInstance(row["data"], dict)


@unittest.skipUnless(PG_URL, "SC_TEST_DB_URL is not set (PostgreSQL needed)")
class OddData(ParityCase):
    """Rows the analyzer does not normally produce but the table can hold: facets and filters must still agree (or drop together)."""

    def run_pair(self, events, extra=None, paths=("/api/scte35/facets", "/api/scte35?limit=100", "/api/scte35?pid=1010",
                                                  "/api/scte35?segmentation=start", "/api/scte35?crc_bad=1", "/api/scte35?immediate=1")):
        type(self).pair = Pair(events, extra)
        try:
            for path in paths:
                with self.subTest(path=path):
                    self.same(path)
        finally:
            self.pair.close()

    def base_events(self):
        base = float(int(time.time()) - 1000)
        return [("S", sample_event(base + i, random.Random(i))) for i in range(12)]

    def test_float_and_string_pids(self):
        events = self.base_events()
        events[3][1]["pid"] = 1010.0
        events[5][1]["pid"] = "1010"                 # sorted() mixes str and int keys: TypeError in the monolith, a dropped connection
        self.run_pair(events)

    def test_float_pid_only(self):
        events = self.base_events()
        events[3][1]["pid"] = 1010.0
        events[4][1]["pid"] = True
        events[5][1]["pid"] = 2 ** 40
        self.run_pair(events)

    def test_non_dict_descriptor_breaks_facets_on_both_sides(self):
        events = self.base_events()
        events[2][1]["descriptors"] = ["oops"]
        self.run_pair(events)

    def test_descriptor_edge_cases(self):
        events = self.base_events()
        events[1][1]["descriptors"] = [{"tag": 2}, {"tag": 2, "segmentation_type_hex": "0x01"}, {"tag": 2, "segmentation_type": "only text"},
                                       {"tag": "2", "segmentation_type": "string tag"}, {"tag": 2, "segmentation_type_hex": 5, "segmentation_type": None}]
        events[2][1]["descriptors"] = None
        events[3][1]["descriptors"] = {}
        events[4][1].pop("descriptors")
        events[6][1]["descriptors"] = [{"tag": 2, "segmentation_type_hex": "0x34", "segmentation_type": "Dup"}] * 3
        events[7][1]["detail"] = None
        events[8][1]["detail"] = {"splice_immediate": "yes", "out_of_network": 0}
        self.run_pair(events)

    def test_detail_that_is_not_a_dict_breaks_the_flag_filters_on_both_sides(self):
        events = self.base_events()
        events[2][1]["detail"] = [1]
        self.run_pair(events, paths=("/api/scte35/facets", "/api/scte35?immediate=1", "/api/scte35?out_of_network=0", "/api/scte35?limit=50"))

    def test_nul_in_a_label(self):
        events = self.base_events()
        events[2][1]["descriptors"] = [{"tag": 2, "segmentation_type_hex": "0x34", "segmentation_type": "a\u0000b"}]
        self.run_pair(events)

    def test_unicode_everywhere(self):
        events = self.base_events()
        events[2][1]["descriptors"] = [{"tag": 2, "segmentation_type_hex": "0x34", "segmentation_type": "Début é   \U0001f600"}]
        events[3][1]["note"] = "ü \u0000 end"
        self.run_pair(events, paths=("/api/scte35/facets", "/api/scte35?segmentation=d%C3%A9but", "/api/scte35?q=%C3%BC", "/api/scte35?q=u0000",
                                     "/api/scte35?q=%5Cu00fc"))

    def test_sqlite_affinity_in_columns(self):
        base = float(int(time.time()) - 1000)
        events = self.base_events()
        extra = [(base + 100, "S", "time_signal", 7.0, "12", "{}"),                 # REAL 7.0 -> INTEGER 7, '12' -> 12
                 (base + 101, "S", "time_signal", None, None, json.dumps(sample_event(base + 101))),
                 (base + 102, "S", "splice_insert", 1 << 40, 5, json.dumps(sample_event(base + 102))),
                 (base + 103, "S", "5", 3, 4, json.dumps(sample_event(base + 103))),
                 (base + 104, "S", "e", 1, 2, json.dumps({"timestamp": base + 104}))]
        self.run_pair(events, extra, paths=("/api/scte35?limit=100", "/api/scte35?event_id=7", "/api/scte35?command=5", "/api/scte35/facets"))


if __name__ == "__main__":
    unittest.main()
