"""1.1.1 (cycle 14 fix round): pool shrink back to min_size (max_idle 30 s), per-request wait budget, listen backlog. PostgreSQL pieces skip without AL_TEST_DB_URL."""
from __future__ import annotations

import threading
import time
import unittest
from contextlib import contextmanager

import psycopg
import psycopg_pool

from alarm_service.api import make_context, make_handler
from alarm_service.config import Config
from alarm_service.httpserver import make_server
from alarm_service.store import PgStore

from .helpers import PG_URL, http_call, needs_pg, serve
from .test_pool import drop, pooled_store


class FakePool:
    def __init__(self, wait_s: float = 0.0) -> None:
        self.timeouts: list[float] = []
        self.wait_s = wait_s

    @contextmanager
    def connection(self, timeout: float):
        self.timeouts.append(timeout)
        time.sleep(self.wait_s)
        yield object()


def fake_store(pool: FakePool, timeout: float) -> PgStore:
    store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_timeout_s=timeout)
    store.pool_max, store.pool = 3, pool
    return store


class Config111(unittest.TestCase):
    def test_defaults_and_overrides(self):
        cfg = Config.from_env({"AL_DB_URL": "x"})
        self.assertEqual((cfg.db_pool_max_idle_s, cfg.http_backlog), (30.0, 128))
        cfg = Config.from_env({"AL_DB_URL": "x", "AL_DB_POOL_MAX_IDLE_S": "45", "AL_HTTP_BACKLOG": "1"})
        self.assertEqual((cfg.db_pool_max_idle_s, cfg.http_backlog), (45.0, 5))

    def test_store_default_max_idle_is_30(self):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_max=3, connect_timeout=1)
        try:
            self.assertEqual((store.pool.max_idle, store.pool.min_size, store.pool.max_size), (30.0, 1, 3))
        finally:
            store.close()
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_max=3, connect_timeout=1, max_idle_s=12.0)
        try:
            self.assertEqual(store.pool.max_idle, 12.0)
        finally:
            store.close()


class WaitBudget(unittest.TestCase):
    def test_each_acquisition_gets_only_what_is_left(self):
        pool = FakePool(wait_s=0.3)
        store = fake_store(pool, 1.0)
        store.begin_request()
        for _ in range(4):
            with store._conn():
                pass
        self.assertEqual(pool.timeouts[0], 1.0)
        for got, want in zip(pool.timeouts[1:], (0.7, 0.4, 0.1)):
            self.assertAlmostEqual(got, want, delta=0.1)
        with store._conn():
            pass
        self.assertEqual(pool.timeouts[4], store.MIN_WAIT_S)

    def test_no_budget_outside_a_request(self):
        pool = FakePool(wait_s=0.2)
        store = fake_store(pool, 1.0)
        for _ in range(2):
            with store._conn():
                pass
        store.begin_request()
        with store._conn():
            pass
        store.end_request()
        with store._conn():
            pass
        self.assertEqual(pool.timeouts, [1.0, 1.0, 1.0, 1.0])

    def test_working_time_does_not_spend_the_budget(self):
        pool = FakePool()
        store = fake_store(pool, 1.0)
        store.begin_request()
        for _ in range(3):
            with store._conn():
                time.sleep(0.2)
        self.assertTrue(all(t >= 0.99 for t in pool.timeouts), pool.timeouts)

    @needs_pg
    def test_503_is_timed_on_the_server_side_and_the_budget_is_released(self):
        store, _ = pooled_store(1, timeout=0.3)
        self.addCleanup(drop, store)
        ctx = make_context(Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": "", "AL_NATS_URL": ""}), store)
        httpd, port = serve(make_handler(ctx))
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        hold, release = threading.Event(), threading.Event()

        def hog() -> None:
            with store._conn() as c:
                c.execute("SELECT 1")
                hold.set()
                release.wait(10)
        t = threading.Thread(target=hog)
        t.start()
        self.assertTrue(hold.wait(5))
        self.assertEqual(http_call(port, "GET", "/v1/alarms/stats")[0], 503)
        release.set()
        t.join()
        timing = ctx.metrics.timings["busy_503_seconds"]
        self.assertEqual(timing[0], 1)
        self.assertGreaterEqual(timing[2], 0.25)
        self.assertLess(timing[2], 1.3)
        self.assertIsNone(getattr(store.tl, "waited", None))
        self.assertEqual(http_call(port, "GET", "/v1/alarms/stats")[0], 200)


class Backlog(unittest.TestCase):
    def test_listen_backlog_is_configurable(self):
        from http.server import BaseHTTPRequestHandler
        httpd = make_server(("127.0.0.1", 0), BaseHTTPRequestHandler, 200)
        try:
            self.assertEqual(httpd.request_queue_size, 200)
            self.assertTrue(httpd.daemon_threads)
        finally:
            httpd.server_close()
        httpd = make_server(("127.0.0.1", 0), BaseHTTPRequestHandler, 0)
        try:
            self.assertEqual(httpd.request_queue_size, 5)
        finally:
            httpd.server_close()


@needs_pg
class PoolShrink(unittest.TestCase):
    """psycopg_pool closes ONE idle connection per max_idle tick, and only if a connection was unused during the whole tick: 3 -> 1 takes 2-3 ticks."""

    def test_pool_returns_to_min_size_within_three_ticks(self):
        max_idle = 0.6
        app = "al-shrink-" + str(int(time.time()))
        store = PgStore(PG_URL, "public", pool_max=3, app_name=app, max_idle_s=max_idle)
        self.addCleanup(store.close)

        def server_count() -> int:
            with psycopg.connect(PG_URL, autocommit=True) as c:
                return c.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s", (app,)).fetchone()[0]

        def work() -> None:
            end = time.time() + max_idle * 1.5
            while time.time() < end:
                with store._conn() as c:
                    c.execute("SELECT pg_sleep(0.01)")
        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(server_count(), 3)
        started = time.time()
        while server_count() > 1 and time.time() - started < max_idle * 6:
            time.sleep(0.05)
        took = time.time() - started
        self.assertEqual(server_count(), 1)
        self.assertLess(took, max_idle * 3.6, f"shrinking 3 -> 1 took {took:.2f}s = {took / max_idle:.1f} x max_idle")


if __name__ == "__main__":
    unittest.main()
