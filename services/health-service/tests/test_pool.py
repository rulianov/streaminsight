"""PostgreSQL connection discipline (gate G13 logic): 1,000 requests, 40 concurrent, mixed routes, through the REAL ThreadingHTTPServer against PostgreSQL;
the SERVER side (pg_stat_activity by application_name) never sees more than the cap of 5 per pod, pool exhaustion answers 503 while the tick keeps running."""
from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection

import psycopg

from health_service.api import serve_http
from health_service.store import PgStore

from .fakes import cr, node_obj, node_value
from .helpers import DB_URL, T0, Stack, needs_db


def get(port, path, timeout=15.0):
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def server_connections(app):
    with psycopg.connect(DB_URL, autocommit=True) as c:
        return c.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE %s", (app + "%",)).fetchone()[0]


def stack_with_server(**store_kw):
    s = Stack(pod="pool")
    if store_kw:
        s.store.close()
        s.store = PgStore(DB_URL, s.schema, pool_max=store_kw.get("pool_max", 5), pool_api=store_kw.get("pool_api", 2), timeout_s=store_kw.get("timeout_s", 2.0),
                          app_name="hs-test-pool")
        s.runtime.store = s.store
    s.activate()
    s.kube.nodes = [node_obj("tsanalyzer", True, {"streaminsight.io/multicast": "true"})]
    s.kube.livesources = [cr("ls-a", "A")]
    s.sync_kube()
    for i in range(5):
        s.sample(node_value("tsanalyzer", s.clock() - 50 + 5 * i, i + 1))
    server = serve_http(0, s.context())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return s, server


@needs_db
class ConnectionCap(unittest.TestCase):
    def test_a_thousand_requests_never_exceed_the_cap_while_the_tick_keeps_running(self):
        s, server = stack_with_server()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), s.close()))
        peak, stop = [0], threading.Event()
        app = "hs-test-pool"

        def monitor():
            while not stop.is_set():
                peak[0] = max(peak[0], server_connections(app))
                time.sleep(0.01)
        mon = threading.Thread(target=monitor, daemon=True)
        mon.start()

        def ticker():
            i = 100
            while not stop.is_set():
                i += 1
                s.sample(node_value("tsanalyzer", s.clock() + i, i))
                time.sleep(0.02)
        tk = threading.Thread(target=ticker, daemon=True)
        tk.start()
        paths = ["/readyz", "/healthz", "/api/health", "/api/status", "/api/interfaces", "/v1/health", "/v1/health/nodes", "/v1/health/events", "/v1/health/settings",
                 "/v1/maintenance/runs", "/metrics", "/v1/status"]
        with ThreadPoolExecutor(max_workers=40) as ex:
            results = list(ex.map(lambda i: get(server.server_port, paths[i % len(paths)])[0], range(1000)))
        stop.set()
        mon.join()
        tk.join()
        ok = results.count(200)
        self.assertGreaterEqual(ok, 950, {x: results.count(x) for x in set(results)})              # a few 503s are allowed by design (api pool of 2, wait 2 s)
        self.assertTrue(all(r in (200, 503) for r in results))
        self.assertGreaterEqual(peak[0], 1)
        self.assertLessEqual(peak[0], 5, f"server saw {peak[0]} connections for a cap of 5")
        self.assertLessEqual(server_connections(app), 5)
        self.assertEqual(s.store.pool_stats()["api"]["in_use"], 0)
        self.assertGreater(s.metrics.get("health_samples_total"), 5)                                # the tick made progress throughout

    def test_exhausting_the_api_pool_answers_503_and_never_starves_the_tick(self):
        s, server = stack_with_server(pool_max=3, pool_api=1, timeout_s=1.0)
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), s.close()))
        hold, release = threading.Event(), threading.Event()

        def hog():
            with s.store.api_scope():
                with s.store.conn():
                    hold.set()
                    release.wait(15)
        t = threading.Thread(target=hog, daemon=True)
        t.start()
        self.assertTrue(hold.wait(5))
        with ThreadPoolExecutor(max_workers=5) as ex:
            futures = [ex.submit(get, server.server_port, "/v1/maintenance/runs") for _ in range(5)]
            before = s.metrics.get("health_samples_total")
            self.assertTrue(s.sample(node_value("tsanalyzer", s.clock() + 500, 500)))                  # the leader's bg pool is separate
            self.assertGreater(s.metrics.get("health_samples_total"), before)
            statuses = [f.result()[0] for f in futures]
        self.assertEqual(statuses, [503] * 5)
        self.assertEqual(get(server.server_port, "/healthz")[0], 200)
        self.assertEqual(get(server.server_port, "/api/status")[0], 200)                           # memory-only routes keep working
        release.set()
        t.join(5)
        self.assertEqual(get(server.server_port, "/v1/maintenance/runs")[0], 200)                  # and the service recovers at once
        self.assertGreaterEqual(s.metrics.get("pg_pool_wait_timeouts_total"), 5)


if __name__ == "__main__":
    unittest.main()
