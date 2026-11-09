"""PostgreSQL connection discipline (1.0.3). 1.0.2 kept one connection per thread forever: the ThreadingHTTPServer exhausted si-pg's max_connections=100 on the cluster.
These tests run 1,000 requests through the REAL ThreadingHTTPServer against PostgreSQL and read the SERVER side (pg_stat_activity by application_name)."""
from __future__ import annotations

import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection

import psycopg

from notification_service.api import Context, serve_http
from notification_service.config import Config
from notification_service.store import PgStore

from .helpers import DB_URL, Harness, needs_db, settings


def serve(h: Harness):
    server = serve_http(0, Context(h.svc, h.store, h.metrics, lambda: []))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def get(port: int, path: str, timeout: float = 15.0) -> tuple[int, bytes]:
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def server_connections(app: str) -> int:
    with psycopg.connect(DB_URL, autocommit=True) as c:
        return c.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE %s", (app + "%",)).fetchone()[0]


@needs_db
class ConnectionCap(unittest.TestCase):
    def test_a_thousand_requests_never_exceed_the_cap_on_the_server_side(self):
        cap = 5
        h = Harness(store_kwargs={"pool_max": cap, "pool_api": 2})
        self.addCleanup(h.close)
        h.notifier.save(settings())
        server = serve(h)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        app = f"nt-test-{h.schema}"
        peak, stop = [0], threading.Event()

        def monitor():
            while not stop.is_set():
                peak[0] = max(peak[0], server_connections(app))
                time.sleep(0.01)
        mon = threading.Thread(target=monitor, daemon=True)
        mon.start()
        paths = ["/readyz", "/healthz", "/api/notifications", "/v1/notifications/status", "/v1/notifications/settings", "/v1/notifications/dead-letter", "/metrics",
                 "/v1/notifications/deliveries", "/v1/notifications/inputs"]
        with ThreadPoolExecutor(max_workers=40) as ex:
            results = list(ex.map(lambda i: get(server.server_port, paths[i % len(paths)])[0], range(1000)))
        stop.set()
        mon.join()
        self.assertEqual(results.count(200), 1000, {s: results.count(s) for s in set(results)})
        self.assertGreaterEqual(peak[0], 1)
        self.assertLessEqual(peak[0], cap, f"server saw {peak[0]} connections for a cap of {cap}")
        self.assertLessEqual(server_connections(app), cap)
        self.assertEqual(h.store.pool_stats()["api"]["in_use"], 0)                  # everything was given back
        s = h.store.pool_stats()
        self.assertLessEqual(s["api"]["size"], 2)
        self.assertLessEqual(s["bg"]["size"], cap - 2)

    def test_the_server_connection_count_does_not_grow_with_more_requests(self):
        h = Harness(store_kwargs={"pool_max": 4, "pool_api": 2})
        self.addCleanup(h.close)
        server = serve(h)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        app = f"nt-test-{h.schema}"
        counts = []
        for _ in range(3):
            with ThreadPoolExecutor(max_workers=30) as ex:
                list(ex.map(lambda i: get(server.server_port, "/api/notifications")[0], range(200)))
            counts.append(server_connections(app))
        self.assertLessEqual(max(counts), 4)
        self.assertLessEqual(counts[-1], counts[0] + 0)                             # no growth between rounds

    def test_application_names_identify_the_pools(self):
        h = Harness(store_kwargs={"pool_max": 4, "pool_api": 2})
        self.addCleanup(h.close)
        h.store.q("SELECT 1")
        with h.store.api_scope():
            h.store.q("SELECT 1")
        with psycopg.connect(DB_URL, autocommit=True) as c:
            names = {r[0] for r in c.execute("SELECT application_name FROM pg_stat_activity WHERE application_name LIKE %s", (f"nt-test-{h.schema}%",)).fetchall()}
        self.assertEqual(names, {f"nt-test-{h.schema}-bg", f"nt-test-{h.schema}-api"})

    def test_search_path_is_set_on_every_pooled_connection(self):
        h = Harness(store_kwargs={"pool_max": 4, "pool_api": 2})
        self.addCleanup(h.close)
        for scope in (False, True):
            if scope:
                with h.store.api_scope():
                    self.assertIn(h.schema, h.store.q("SHOW search_path")[0][0])
            else:
                self.assertIn(h.schema, h.store.q("SHOW search_path")[0][0])

    def test_pool_metrics_are_exposed(self):
        h = Harness(store_kwargs={"pool_max": 5, "pool_api": 2})
        self.addCleanup(h.close)
        server = serve(h)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        get(server.server_port, "/readyz")
        text = get(server.server_port, "/metrics")[1].decode()
        for needle in ('pg_pool_max{pool="api"} 2', 'pg_pool_max{pool="bg"} 3', 'pg_pool_in_use{pool="api"}', 'pg_pool_size{pool="bg"}', 'pg_pool_waiting{pool="api"}'):
            self.assertIn(needle, text)


@needs_db
class Exhaustion(unittest.TestCase):
    def test_requests_time_out_cleanly_with_503_and_the_leader_is_never_starved(self):
        h = Harness(store_kwargs={"pool_max": 3, "pool_api": 1, "timeout_s": 1.0})
        self.addCleanup(h.close)
        h.notifier.save(settings())
        server = serve(h)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        hold, release = threading.Event(), threading.Event()

        def hog():                                                           # an API thread that keeps the only api connection
            with h.store.api_scope():
                with h.store.conn():
                    hold.set()
                    release.wait(15)
        t = threading.Thread(target=hog, daemon=True)
        t.start()
        self.assertTrue(hold.wait(5))
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=10) as ex:
            futures = [ex.submit(get, server.server_port, "/api/notifications") for _ in range(10)]
            # the leader works while the api pool is exhausted
            ticks = []
            for i in range(5):
                h.alarm(stream=f"s{i}")
                t0 = time.monotonic()
                h.tick(1)
                ticks.append(time.monotonic() - t0)
            results = [f.result() for f in futures]
        elapsed = time.monotonic() - started
        self.assertEqual({s for s, _ in results}, {503})
        self.assertEqual(json.loads(results[0][1]), {"error": "database unavailable"})
        self.assertLess(max(ticks), 0.9, ticks)                              # the dispatcher never waited for the api pool
        self.assertEqual(len(h.sent), 5)
        self.assertLess(elapsed, 8.0)                                        # each request waited about the 1 s timeout, then failed (not hung)
        self.assertGreaterEqual(h.metrics.get("pg_pool_wait_timeouts_total"), 10)
        self.assertGreaterEqual(h.store.timeouts, 10)
        self.assertEqual(get(server.server_port, "/healthz")[0], 200)        # the liveness probe does not touch the database
        release.set()
        t.join(5)
        self.assertEqual(get(server.server_port, "/readyz")[0], 200)         # recovered at once
        self.assertEqual(h.store.pool_stats()["api"]["in_use"], 0)

    def test_the_background_pool_exhausted_backs_off_and_recovers(self):
        h = Harness(store_kwargs={"pool_max": 3, "pool_api": 1, "timeout_s": 0.5})
        self.addCleanup(h.close)
        h.notifier.save(settings())
        holds = [h.store.bg.getconn() for _ in range(2)]                     # both background connections are taken
        try:
            with self.assertRaises(psycopg.OperationalError):
                h.tick(1)
        finally:
            for c in holds:
                h.store.bg.putconn(c)
        h.alarm()
        h.tick(1)
        h.tick(1)
        self.assertEqual(len(h.sent), 1)


class Config_(unittest.TestCase):
    def test_pool_settings(self):
        c = Config.from_env({})
        self.assertEqual((c.db_pool_max, c.db_pool_api, c.db_pool_timeout_s), (5, 2, 5.0))
        c = Config.from_env({"NT_DB_POOL_MAX": "8", "NT_DB_POOL_API": "3", "NT_DB_POOL_TIMEOUT_S": "2"})
        self.assertEqual((c.db_pool_max, c.db_pool_api, c.db_pool_timeout_s), (8, 3, 2.0))
        for env in ({"NT_DB_POOL_MAX": "1"}, {"NT_DB_POOL_API": "5"}, {"NT_DB_POOL_API": "0"}):
            with self.assertRaises(ValueError):
                Config.from_env(env)
        with self.assertRaises(ValueError):
            PgStore("postgresql://x/y", pool_max=2, pool_api=2)


if __name__ == "__main__":
    unittest.main()
