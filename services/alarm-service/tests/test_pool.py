"""Cycle 14 (1.1.0): hard PostgreSQL connection cap. 1,000 requests at 40 concurrency through the REAL ThreadingHTTPServer; the SERVER side
(pg_stat_activity by application_name) is the witness. Also: 503 + Retry-After on a full pool, the in-flight limit, unpooled default."""
from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg

from alarm_service.api import make_context, make_handler
from alarm_service.config import Config
from alarm_service.store import PgStore

from .helpers import PG_URL, http_call, needs_pg, serve


def server_connections(app: str) -> int:
    with psycopg.connect(PG_URL, autocommit=True) as c:
        return c.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s", (app,)).fetchone()[0]


def pooled_store(cap: int, timeout: float = 5.0) -> tuple[PgStore, str]:
    schema = "test_" + uuid.uuid4().hex[:10]
    app = "al-test-" + uuid.uuid4().hex[:8]
    plain = PgStore(PG_URL, schema)
    plain.migrate()
    store = PgStore(PG_URL, schema, pool_max=cap, pool_timeout_s=timeout, app_name=app)
    return store, app


def drop(store: PgStore) -> None:
    schema = store.schema
    store.close()
    with psycopg.connect(PG_URL, autocommit=True) as c:
        c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


class Config1_1(unittest.TestCase):
    def test_defaults_keep_the_old_behaviour(self):
        cfg = Config.from_env({"AL_DB_URL": "x"})
        self.assertEqual((cfg.db_pool_max, cfg.db_pool_timeout_s, cfg.http_max_inflight), (0, 5.0, 32))
        cfg = Config.from_env({"AL_DB_URL": "x", "AL_DB_POOL_MAX": "3", "AL_DB_POOL_TIMEOUT_S": "2", "AL_HTTP_MAX_INFLIGHT": "7"})
        self.assertEqual((cfg.db_pool_max, cfg.db_pool_timeout_s, cfg.http_max_inflight), (3, 2.0, 7))

    def test_unpooled_store_has_no_pool(self):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none")
        self.assertIsNone(store.pool)
        self.assertEqual(store.pool_stats()["max"], 0)
        store.close()


@needs_pg
class PoolCap(unittest.TestCase):
    def setUp(self):
        self.cap = 3
        self.store, self.app = pooled_store(self.cap)
        cfg = Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": "", "AL_NATS_URL": "", "AL_HTTP_MAX_INFLIGHT": "0"})
        self.ctx = make_context(cfg, self.store)
        self.httpd, self.port = serve(make_handler(self.ctx))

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
        paths = ["/readyz", "/api/alarms/facets", "/v1/alarms/stats", f"/v1/alarms?since={now - 100}&until={now}", "/api/alarms",
                 f"/api/alarms/summary?since={now - 100}&until={now}", "/metrics"]
        with ThreadPoolExecutor(max_workers=40) as ex:
            codes = list(ex.map(lambda i: http_call(self.port, "GET", paths[i % len(paths)])[0], range(1000)))
        stop.set()
        mon.join()
        self.assertTrue(set(codes) <= {200, 503}, {c: codes.count(c) for c in set(codes)})
        self.assertGreater(codes.count(200), 900)
        self.assertGreaterEqual(peak[0], 1)
        self.assertLessEqual(peak[0], self.cap, f"server saw {peak[0]} connections for a cap of {self.cap}")
        s = self.store.pool_stats()
        self.assertEqual(s["in_use"], 0)
        self.assertLessEqual(s["size"], self.cap)

    def test_full_pool_answers_503_with_retry_after_within_the_timeout(self):
        drop(self.store)
        self.store, self.app = pooled_store(1, timeout=0.3)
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
        status, headers, body = http_call(self.port, "GET", "/v1/alarms/stats")
        elapsed = time.time() - started
        release.set()
        t.join()
        self.assertEqual(status, 503)
        self.assertEqual(headers["retry-after"], "1")
        self.assertEqual(json.loads(body), {"error": "database busy; try again"})
        self.assertLess(elapsed, 2.0)
        self.assertGreaterEqual(self.store.timeouts, 1)
        self.assertEqual(http_call(self.port, "GET", "/v1/alarms/stats")[0], 200)          # recovers
        self.assertIn(b"alarms_api_db_pool_timeouts_total", http_call(self.port, "GET", "/metrics")[2])

    def test_idle_connections_do_not_grow_past_the_cap_across_bursts(self):
        for _ in range(3):
            with ThreadPoolExecutor(max_workers=20) as ex:
                list(ex.map(lambda i: http_call(self.port, "GET", "/api/alarms/facets")[0], range(60)))
            self.assertLessEqual(server_connections(self.app), self.cap)


@needs_pg
class InflightLimit(unittest.TestCase):
    def test_above_the_limit_503_at_once_and_health_stays_open(self):
        store, app = pooled_store(2)
        self.addCleanup(drop, store)
        cfg = Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": "", "AL_NATS_URL": "", "AL_HTTP_MAX_INFLIGHT": "1"})
        ctx = make_context(cfg, store)
        gate, entered = threading.Event(), threading.Event()
        real = store.alarm_facets

        def slow(since=None):
            entered.set()
            gate.wait(10)
            return real(since)
        store.alarm_facets = slow                                     # type: ignore[method-assign]
        httpd, port = serve(make_handler(ctx))
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        results: list[int] = []
        t = threading.Thread(target=lambda: results.append(http_call(port, "GET", "/api/alarms/facets")[0]))
        t.start()
        self.assertTrue(entered.wait(5))
        status, headers, body = http_call(port, "GET", "/v1/alarms/stats")
        self.assertEqual((status, headers["retry-after"]), (503, "1"))
        self.assertEqual(http_call(port, "GET", "/healthz")[0], 200)
        self.assertEqual(http_call(port, "GET", "/metrics")[0], 200)
        gate.set()
        t.join()
        self.assertEqual(results, [200])
        self.assertEqual(http_call(port, "GET", "/v1/alarms/stats")[0], 200)
        self.assertIn(b"alarms_api_http_rejected_inflight_total", http_call(port, "GET", "/metrics")[2])


@needs_pg
class Readiness(unittest.TestCase):
    """D4: a busy pool is not an unready pod; a database that is down is."""

    def _serve(self, store):
        cfg = Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": "", "AL_NATS_URL": "", "AL_HTTP_MAX_INFLIGHT": "0"})
        httpd, port = serve(make_handler(make_context(cfg, store)))
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        return port

    def test_readyz_is_200_and_prompt_while_every_connection_is_borrowed(self):
        store, app = pooled_store(1, timeout=5.0)
        self.addCleanup(drop, store)
        port = self._serve(store)
        self.assertEqual(http_call(port, "GET", "/readyz")[0], 200)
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
        status, _, body = http_call(port, "GET", "/readyz")
        elapsed = time.time() - started
        timeouts = store.timeouts
        release.set()
        t.join()
        self.assertEqual((status, json.loads(body)), (200, {"status": "ready"}))
        self.assertLess(elapsed, 1.0)                                     # no 5 s wait on the pool, no PoolTimeout counted
        self.assertEqual(timeouts, 0)

    def test_readyz_is_503_when_the_database_does_not_answer(self):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_max=2, pool_timeout_s=1.0, connect_timeout=1)
        self.addCleanup(store.close)
        port = self._serve(store)
        self.assertEqual(http_call(port, "GET", "/readyz")[0], 503)
        self.assertFalse(store.timeouts)


if __name__ == "__main__":
    unittest.main()
