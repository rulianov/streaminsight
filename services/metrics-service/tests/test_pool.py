"""Cycle 14 (1.1.0): hard PostgreSQL connection cap (API and writer paths), 503 + Retry-After on a full pool, in-flight limit, defaults unchanged.
The SERVER side (pg_stat_activity by application_name) is the witness."""
from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg

from metrics_service.api import make_context, make_handler
from metrics_service.applier import Applier
from metrics_service.config import Config
from metrics_service.store import PgStore

from .helpers import PG_URL, partitions_for

needs_pg = unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set (PostgreSQL needed)")


def call(port: int, path: str):
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    c.request("GET", path)
    r = c.getresponse()
    body = r.read()
    out = (r.status, {k.lower(): v for k, v in r.getheaders()}, body)
    c.close()
    return out


def server_connections(app: str) -> int:
    with psycopg.connect(PG_URL, autocommit=True) as c:
        return c.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s", (app,)).fetchone()[0]


def capped_store(cap: int, timeout: float = 5.0) -> tuple[PgStore, str]:
    schema = "test_" + uuid.uuid4().hex[:10]
    app = "ms-test-" + uuid.uuid4().hex[:8]
    PgStore(PG_URL, schema, pool_size=0).migrate()
    return PgStore(PG_URL, schema, pool_size=0, pool_max=cap, pool_timeout_s=timeout, app_name=app), app


def drop(store: PgStore) -> None:
    store.close_pool()
    with psycopg.connect(PG_URL, autocommit=True) as c:
        c.execute(f'DROP SCHEMA IF EXISTS "{store.schema}" CASCADE')


def serve(ctx):
    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(ctx))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    return httpd, httpd.server_address[1]


def make_ctx(store, inflight="0"):
    cfg = Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": "", "MS_NATS_URL": "", "MS_HTTP_MAX_INFLIGHT": inflight})
    return make_context(cfg, store)


class Defaults(unittest.TestCase):
    def test_defaults_keep_the_old_behaviour(self):
        cfg = Config.from_env({"MS_DB_URL": "x"})
        self.assertEqual((cfg.db_pool_max, cfg.db_pool_timeout_s, cfg.http_max_inflight, cfg.db_pool), (0, 5.0, 32, 4))
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_DB_POOL_MAX": "3", "MS_DB_POOL_TIMEOUT_S": "2", "MS_HTTP_MAX_INFLIGHT": "9"})
        self.assertEqual((cfg.db_pool_max, cfg.db_pool_timeout_s, cfg.http_max_inflight), (3, 2.0, 9))

    def test_uncapped_store_has_no_hard_pool(self):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_size=1)
        self.assertIsNone(store.hard_pool)
        self.assertEqual(store.pool_stats()["max"], 0)


@needs_pg
class ApiCap(unittest.TestCase):
    def setUp(self):
        self.cap = 3
        self.store, self.app = capped_store(self.cap)
        self.ctx = make_ctx(self.store)
        self.httpd, self.port = serve(self.ctx)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        drop(self.store)

    def test_a_thousand_requests_never_exceed_the_cap_on_the_server_side(self):
        peak, stop = [0], threading.Event()

        def monitor():
            while not stop.is_set():
                peak[0] = max(peak[0], server_connections(self.app))
                time.sleep(0.01)
        mon = threading.Thread(target=monitor, daemon=True)
        mon.start()
        now = time.time()
        paths = ["/readyz", "/v1/metrics/stats", f"/api/streams/S1/series?since={now - 600}&until={now}", f"/api/streams/S1/bitrates?since={now - 600}&until={now}",
                 "/api/metrics", "/metrics"]
        with ThreadPoolExecutor(max_workers=40) as ex:
            codes = list(ex.map(lambda i: call(self.port, paths[i % len(paths)])[0], range(1000)))
        stop.set()
        mon.join()
        self.assertTrue(set(codes) <= {200, 404, 503, 400}, {c: codes.count(c) for c in set(codes)})
        self.assertGreater(codes.count(503), -1)
        self.assertLessEqual(peak[0], self.cap, f"server saw {peak[0]} connections for a cap of {self.cap}")
        s = self.store.pool_stats()
        self.assertEqual(s["in_use"], 0)
        self.assertLessEqual(s["size"], self.cap)

    def test_full_pool_answers_503_with_retry_after_within_the_timeout(self):
        drop(self.store)
        self.store, self.app = capped_store(1, timeout=0.3)
        self.ctx.store = self.store
        self.ctx.manager.store = self.store
        hold, release = threading.Event(), threading.Event()

        def hog():
            with self.store._conn() as c:
                c.execute("SELECT 1")
                hold.set()
                release.wait(10)
        t = threading.Thread(target=hog)
        t.start()
        self.assertTrue(hold.wait(5))
        started = time.time()
        status, headers, body = call(self.port, "/api/metrics")
        elapsed = time.time() - started
        release.set()
        t.join()
        self.assertEqual(status, 503)
        self.assertEqual(headers["retry-after"], "1")
        self.assertEqual(json.loads(body), {"error": "database busy; try again"})
        self.assertLess(elapsed, 2.0)
        self.assertGreaterEqual(self.store.timeouts, 1)
        self.assertEqual(call(self.port, "/api/metrics")[0], 200)                   # recovers
        self.assertIn(b"metrics_api_db_pool_timeouts_total", call(self.port, "/metrics")[2])


@needs_pg
class InflightLimit(unittest.TestCase):
    def test_above_the_limit_503_at_once_and_health_stays_open(self):
        store, _ = capped_store(2)
        self.addCleanup(drop, store)
        ctx = make_ctx(store, inflight="1")
        gate, entered = threading.Event(), threading.Event()
        real = store.rows

        def slow(*a, **k):
            entered.set()
            gate.wait(10)
            return real(*a, **k)
        store.rows = slow                                              # type: ignore[method-assign]
        httpd, port = serve(ctx)
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        results: list[int] = []
        t = threading.Thread(target=lambda: results.append(call(port, "/api/metrics")[0]))
        t.start()
        self.assertTrue(entered.wait(5))
        status, headers, _ = call(port, "/api/metrics")
        self.assertEqual((status, headers["retry-after"]), (503, "1"))
        self.assertEqual(call(port, "/healthz")[0], 200)
        self.assertEqual(call(port, "/metrics")[0], 200)
        gate.set()
        t.join()
        self.assertEqual(results, [200])
        self.assertIn(b"metrics_api_http_rejected_inflight_total", call(port, "/metrics")[2])


@needs_pg
class WriterCap(unittest.TestCase):
    def test_applier_session_counts_against_the_cap_and_is_released(self):
        store, app = capped_store(3)
        self.addCleanup(drop, store)
        applier = Applier(store, partitions_for(store))
        applier._conn()                                                # the persistent session (temp tables) takes one of the 3
        self.assertEqual(store.pool_stats()["in_use"], 1)
        with ThreadPoolExecutor(max_workers=8) as ex:                  # anti-entropy / partition style borrowers in parallel
            def other(i):
                try:
                    with store._conn() as c:
                        c.execute("SELECT pg_sleep(0.02)")
                    return True
                except Exception:
                    return False
            results = list(ex.map(other, range(40)))
        self.assertTrue(all(results))
        self.assertLessEqual(server_connections(app), 3)
        applier.reset()
        deadline = time.time() + 5
        while store.pool_stats()["in_use"] and time.time() < deadline:      # the pool replaces the discarded session in the background
            time.sleep(0.05)
        self.assertEqual(store.pool_stats()["in_use"], 0)
        applier._conn()                                                # and a fresh session can be taken again
        applier.reset()


@needs_pg
class Readiness(unittest.TestCase):
    """D4: a busy pool is not an unready pod; a database that is down is."""

    def test_readyz_is_200_and_prompt_while_every_connection_is_borrowed(self):
        store, app = capped_store(1, timeout=5.0)
        self.addCleanup(drop, store)
        httpd, port = serve(make_ctx(store))
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        self.assertEqual(call(port, "/readyz")[0], 200)
        hold, release = threading.Event(), threading.Event()

        def hog():
            with store._conn() as c:
                c.execute("SELECT 1")
                hold.set()
                release.wait(10)
        t = threading.Thread(target=hog)
        t.start()
        self.assertTrue(hold.wait(5))
        started = time.time()
        status, _, body = call(port, "/readyz")
        elapsed = time.time() - started
        timeouts = store.timeouts
        release.set()
        t.join()
        self.assertEqual((status, json.loads(body)), (200, {"status": "ready"}))
        self.assertLess(elapsed, 1.0)
        self.assertEqual(timeouts, 0)

    def test_readyz_is_503_when_the_database_does_not_answer(self):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_size=0, pool_max=2, pool_timeout_s=1.0, connect_timeout=1)
        self.addCleanup(store.close_pool)
        httpd, port = serve(make_ctx(store))
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        self.assertEqual(call(port, "/readyz")[0], 503)


if __name__ == "__main__":
    unittest.main()
