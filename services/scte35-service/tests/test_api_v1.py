"""The additive /v1 API, the admin endpoints, health/metrics, and the DB-down behaviour (fallback to legacy-core, 503)."""
from __future__ import annotations

import json
import random
import time
import unittest
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlencode

from scte35_service.api import decode_cursor, encode_cursor, make_context, make_handler
from scte35_service.config import Config
from scte35_service.ingest import Delivered, decode
from scte35_service.store import PgStore

from .helpers import PG_URL, analysis_event_env, http_call, legacy_event_env, make_store, needs_pg, probe_event_env, sample_event, serve

EV = "si.v1.scte35.event"


class Cursor(unittest.TestCase):
    def test_round_trip(self):
        for ts in (0.0, 1.5, 1793776888.75, 1e-9, -3.0):
            self.assertEqual(decode_cursor(encode_cursor(ts, 42)), (ts, 42))

    def test_garbage(self):
        for bad in ("", "x", "!!!", encode_cursor(1.0, 1)[:-3] + "~~~", "bmFuOjE"):
            with self.assertRaises(ValueError):
                decode_cursor(bad)


@needs_pg
class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = make_store()
        cls.t = time.time() - 600
        rng = random.Random(6)
        envs = [legacy_event_env(i, cls.t + i, "hallmark" if i % 2 else "file:clip.ts", sample_event(cls.t + i, rng)) for i in range(1, 31)]
        envs.append(analysis_event_env(1000007, 0, sample_event(cls.t + 40, rng), ts=cls.t + 40))
        envs.append(probe_event_env(sample_event(cls.t + 41, rng), stream_id="probe-1"))
        cls.store.apply_batch([decode(Delivered(EV, i + 1, e), time.time(), 1e12) for i, e in enumerate(envs)], len(envs))
        cfg = Config.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": ""})
        cls.httpd, cls.port = serve(make_handler(make_context(cfg, cls.store)))

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.store.drop()

    def get(self, path):
        status, headers, body = http_call(self.port, "GET", path)
        return status, headers, json.loads(body) if body[:1] in (b"{", b"[") else body

    def test_health_ready_metrics(self):
        self.assertEqual(self.get("/healthz")[::2], (200, {"status": "ok"}))
        self.assertEqual(self.get("/readyz")[::2], (200, {"status": "ready"}))
        status, headers, body = self.get("/metrics")
        self.assertEqual((status, headers["content-type"]), (200, "text/plain; version=0.0.4"))
        self.assertIn(b"scte35_api_http_requests_total", body)

    def test_served_by_everywhere(self):
        for method, path in (("GET", "/v1/scte35/stats"), ("GET", "/healthz"), ("POST", "/v1/admin/resync"), ("GET", "/v1/scte35/nope"),
                             ("DELETE", "/v1/scte35/events")):
            self.assertEqual(http_call(self.port, method, path)[1].get("x-served-by"), "scte35-service", (method, path))

    def test_events_default_and_shape(self):
        status, _, body = self.get("/v1/scte35/events")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["items"]), 32)
        self.assertIsNone(body["next"])
        item = body["items"][0]
        self.assertEqual(list(item), ["id", "ts", "stream_id", "command", "event_id", "pts_time", "data", "origin", "kind", "analysis_id"])
        origins = {i["origin"] for i in body["items"]}
        self.assertEqual(origins, {"legacy", "analysis", "probe"})

    def test_paging_walks_every_row_once(self):
        seen, before = [], None
        for _ in range(20):
            status, _, body = self.get("/v1/scte35/events?" + urlencode({"limit": 7, **({"before": before} if before else {})}))
            self.assertEqual(status, 200)
            seen += [i["id"] for i in body["items"]]
            before = body["next"]
            if not before:
                break
        self.assertEqual(len(seen), 32)
        self.assertEqual(len(set(seen)), 32)

    def test_filters(self):
        ids = lambda q: [i["id"] for i in self.get("/v1/scte35/events?" + q)[2]["items"]]
        self.assertEqual(len(ids("origin=legacy")), 30)
        self.assertEqual(len(ids("origin=analysis")), 1)
        self.assertEqual(len(ids("kind=file")), 16)
        self.assertEqual(len(ids("analysis_id=1000007")), 1)
        self.assertEqual(len(ids("stream_id=probe-1")), 1)
        self.assertEqual(len(ids(urlencode({"since": self.t + 20, "until": self.t + 25}))), 6)
        self.assertEqual(ids("stream_id=nonexistent"), [])

    def test_strict_validation(self):
        for q in ("since=x", "until=y", "since=nan", "until=inf", "event_id=x", "event_id=1.5", "pid=x", "pid=99999999999", "immediate=x",
                  "out_of_network=2", "crc_bad=true", "limit=0", "limit=10001", "limit=x", "limit=-1", "origin=other", "kind=other",
                  "analysis_id=x", "before=garbage", "stream_id=a%00b", "q=%00"):
            with self.subTest(q=q):
                status, _, body = self.get("/v1/scte35/events?" + q)
                self.assertEqual(status, 400, body)
                self.assertIn("error", body)

    def test_event_by_id(self):
        status, _, body = self.get("/v1/scte35/events/1")
        self.assertEqual((status, body["id"], body["origin"]), (200, 1, "legacy"))
        self.assertEqual(self.get("/v1/scte35/events/999")[0:3:2], (404, {"error": "not found"}))
        self.assertEqual(self.get("/v1/scte35/events/x")[0], 400)

    def test_facets_window(self):
        status, _, body = self.get("/v1/scte35/facets")
        self.assertEqual(status, 200)
        self.assertEqual(sum(s["count"] for s in body["streams"]), 32)
        status, _, narrow = self.get("/v1/scte35/facets?" + urlencode({"since": self.t + 20, "until": self.t + 25}))
        self.assertEqual(sum(s["count"] for s in narrow["streams"]), 6)
        self.assertEqual(self.get("/v1/scte35/facets?since=x")[0], 400)

    def test_stats(self):
        self.store.set_meta("window_start_ts", "123.5")
        self.store.set_meta("ingest_status", json.dumps({"stream_last_seq": 40, "ingest_lag_messages": 0, "ingest_lag_s": 0.0,
                                                          "updated": time.time(), "mismatched_blocks": 0, "native_gap_messages": 3}))
        status, _, body = self.get("/v1/scte35/stats")
        self.assertEqual(status, 200)
        self.assertEqual((body["rows"], body["legacy_rows"], body["native_rows"], body["window_start_ts"], body["last_seq"],
                          body["stream_last_seq"], body["native_gap_messages"], body["ingest_status_stale"]),
                         (32, 30, 2, 123.5, 32, 40, 3, False))

    def test_stats_lag_grows_while_the_ingest_status_is_stale(self):
        """F3: the ingest cannot write its status while PostgreSQL is unreachable for it; the reported lag must not stay frozen."""
        self.store.set_meta("ingest_status", json.dumps({"stream_last_seq": 40, "ingest_lag_messages": 0, "ingest_lag_s": 0.5,
                                                          "updated": time.time() - 70, "mismatched_blocks": 0}))
        _, _, body = self.get("/v1/scte35/stats")
        self.assertTrue(body["ingest_status_stale"])
        self.assertGreater(body["ingest_lag_s"], 60)
        self.store.set_meta("ingest_status", json.dumps({"stream_last_seq": 40, "ingest_lag_messages": 0, "ingest_lag_s": 0.5,
                                                          "updated": time.time() - 2, "mismatched_blocks": 0}))
        self.assertEqual(self.get("/v1/scte35/stats")[2]["ingest_lag_s"], 0.5)           # fresh status: untouched

    def test_admin_resync_sets_the_flag(self):
        status, _, body = http_call(self.port, "POST", "/v1/admin/resync")
        self.assertEqual(status, 202)
        self.assertTrue(self.store.get_meta("resync_requested"))

    def test_unknown_paths(self):
        for method, path in (("GET", "/v1/scte35/nope"), ("GET", "/v1/other"), ("POST", "/v1/scte35/events"), ("POST", "/api/scte35"),
                             ("DELETE", "/v1/scte35/events"), ("DELETE", "/api/scte35")):
            status, _, body = http_call(self.port, method, path, body={} if method == "POST" else None)
            self.assertEqual((status, body), (404, b'{"error":"not found"}'), (method, path))
        self.assertEqual(http_call(self.port, "GET", "/nope")[0], 404)


@needs_pg
class Purge(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        t = time.time() - 600
        rng = random.Random(7)
        envs = [legacy_event_env(1, t, "S", sample_event(t, rng)),
                analysis_event_env(1000007, 0, sample_event(t + 1, rng), ts=t + 1, stream_id="file:a.ts"),
                analysis_event_env(1000008, 0, sample_event(t + 2, rng), ts=t + 2, stream_id="file:b.ts"),
                probe_event_env(sample_event(t + 3, rng), stream_id="probe-1")]
        self.store.apply_batch([decode(Delivered(EV, i + 1, e), time.time(), 1e12) for i, e in enumerate(envs)], 4)
        cfg = Config.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": ""})
        self.httpd, self.port = serve(make_handler(make_context(cfg, self.store)))
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.t = t

    def purge(self, body):
        status, _, raw = http_call(self.port, "POST", "/v1/admin/purge", body=body)
        return status, json.loads(raw)

    def test_requires_confirmation_and_valid_scope(self):
        for body in ({}, {"scope": "all"}, {"confirmation": "delete", "scope": "all"}, {"confirmation": "DELETE"},
                     {"confirmation": "DELETE", "scope": "everything"}, {"confirmation": "DELETE", "scope": "stream"},
                     {"confirmation": "DELETE", "scope": "stream", "stream_id": ""}, {"confirmation": "DELETE", "scope": "analysis"},
                     {"confirmation": "DELETE", "scope": "analysis", "analysis_id": "x"}, {"confirmation": "DELETE", "scope": "all", "before_ts": "x"},
                     {"confirmation": "DELETE", "scope": "all", "before_ts": True}):
            with self.subTest(body=body):
                self.assertEqual(self.purge(body)[0], 400)
        self.assertEqual(self.store.stats()["rows"], 4)

    def test_scopes_delete_native_rows_only(self):
        status, body = self.purge({"confirmation": "DELETE", "scope": "analysis", "analysis_id": 1000007})
        self.assertEqual((status, body["deleted"]), (200, {"scte35": 1}))
        self.assertIn("legacy", body["note"])
        self.assertEqual(self.purge({"confirmation": "DELETE", "scope": "stream", "stream_id": "S"})[1]["deleted"], {"scte35": 0})   # legacy row stays
        self.assertEqual(self.purge({"confirmation": "DELETE", "scope": "stream", "stream_id": "probe-1"})[1]["deleted"], {"scte35": 1})
        self.assertEqual(self.purge({"confirmation": "DELETE", "scope": "all", "before_ts": self.t})[1]["deleted"], {"scte35": 0})
        self.assertEqual(self.purge({"confirmation": "DELETE", "scope": "all", "before_ts": self.t + 100})[1]["deleted"], {"scte35": 1})
        self.assertEqual(self.purge({"confirmation": "DELETE", "scope": "all"})[1]["deleted"], {"scte35": 0})
        self.assertEqual(self.store.stats()["rows"], 1)        # the legacy row mirrors legacy-core

    def test_idempotent_all(self):
        self.assertEqual(self.purge({"confirmation": "DELETE", "scope": "all"})[1]["deleted"], {"scte35": 3})
        self.assertEqual(self.purge({"confirmation": "DELETE", "scope": "all"})[1]["deleted"], {"scte35": 0})


class LegacyStub(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'[{"id":1,"from":"legacy"}]'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET


@unittest.skipUnless(PG_URL, "SC_TEST_DB_URL is not set (PostgreSQL needed)")
class DbDown(unittest.TestCase):
    """A PgStore pointing at a closed port stands for 'the database is down'."""

    def start(self, fallback: bool, legacy_url: str | None):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", "public", connect_timeout=1)
        env = {"SC_DB_URL": "x", "SC_LEGACY_FALLBACK": "true" if fallback else "false"}
        if legacy_url is not None:
            env["SC_LEGACY_URL"] = legacy_url
        httpd, port = serve(make_handler(make_context(Config.from_env(env), store)))
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return port

    def setUp(self):
        self.legacy, self.legacy_port = serve(LegacyStub)
        self.addCleanup(self.legacy.server_close)
        self.addCleanup(self.legacy.shutdown)

    def test_fallback_forwards_to_legacy_core_with_the_marker_headers(self):
        port = self.start(True, f"http://127.0.0.1:{self.legacy_port}")
        for path in ("/api/scte35", "/api/scte35?limit=3", "/api/scte35/facets"):
            status, headers, body = http_call(port, "GET", path)
            self.assertEqual((status, body), (200, b'[{"id":1,"from":"legacy"}]'), path)
            self.assertEqual((headers["x-si-upstream"], headers["x-si-partial"], headers["x-served-by"]),
                             ("legacy-core", "scte35-native", "scte35-service"))
            self.assertEqual(headers["content-type"], "application/json")
        status, headers, body = http_call(port, "HEAD", "/api/scte35")
        self.assertEqual((status, headers["x-si-partial"], headers["content-length"], body), (200, "scte35-native", "26", b""))

    def test_without_fallback_the_answer_is_503(self):
        port = self.start(False, f"http://127.0.0.1:{self.legacy_port}")
        status, headers, body = http_call(port, "GET", "/api/scte35")
        self.assertEqual((status, body), (503, b'{"error":"database unavailable"}'))
        self.assertNotIn("x-si-upstream", headers)

    def test_empty_legacy_url_disables_the_fallback(self):
        port = self.start(True, "")
        self.assertEqual(http_call(port, "GET", "/api/scte35")[0], 503)

    def test_v1_never_falls_back(self):
        port = self.start(True, f"http://127.0.0.1:{self.legacy_port}")
        for path in ("/v1/scte35/events", "/v1/scte35/stats", "/v1/scte35/facets"):
            status, headers, body = http_call(port, "GET", path)
            self.assertEqual((status, body), (503, b'{"error":"database unavailable"}'), path)
            self.assertNotIn("x-si-upstream", headers)
        self.assertEqual(http_call(port, "POST", "/v1/admin/resync")[0], 503)

    def test_legacy_down_too_gives_503(self):
        port = self.start(True, "http://127.0.0.1:1")
        self.assertEqual(http_call(port, "GET", "/api/scte35")[0], 503)

    def test_healthz_stays_up_and_readyz_reports_the_database(self):
        port = self.start(True, "")
        self.assertEqual(http_call(port, "GET", "/healthz")[0], 200)
        self.assertEqual(http_call(port, "GET", "/readyz")[0], 503)


if __name__ == "__main__":
    unittest.main()
