"""1.1.2: every 503 the API sends is counted and timed (by reason), the handler reports its own time in headers, the wait budget starts at accept(),
/readyz is ready while the pool is busy, the handler-thread start delay is measured. Needs MS_TEST_DB_URL for the PostgreSQL pieces."""
from __future__ import annotations

import http.client
import threading
import unittest

from metrics_service import httpserver
from metrics_service.httpserver import make_server

from .helpers import PG_URL
from .test_fix_tg10 import FakePool, fake_store
from .test_pool import capped_store, drop, make_ctx, serve

needs_pg = unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set (PostgreSQL needed)")


@needs_pg
class Every503(unittest.TestCase):
    def setUp(self):
        self.store, _ = capped_store(1, timeout=0.3)
        self.ctx = make_ctx(self.store, inflight="1")
        self.httpd, self.port = serve(self.ctx)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        drop(self.store)

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        c.request("GET", path)
        r = c.getresponse()
        r.read()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()})
        c.close()
        return out

    def test_inflight_503_is_counted_with_reason_and_duration_and_carries_the_handler_headers(self):
        hold, release = threading.Event(), threading.Event()
        real = self.store.rows

        def slow(*a, **k):
            hold.set()
            release.wait(10)
            return real(*a, **k)
        self.store.rows = slow
        t = threading.Thread(target=lambda: self.get("/api/metrics"))
        t.start()
        self.assertTrue(hold.wait(5))
        status, headers = self.get("/api/metrics")                     # in-flight limit 1: shed at once
        self.assertEqual(status, 503)
        self.assertIn("x-si-handler-ms", headers)
        self.assertIn("x-si-accept-delay-ms", headers)
        release.set()
        t.join()
        c = self.ctx.metrics.counters
        self.assertEqual(c['http_503_by_reason_total{reason="inflight"}'], 1)
        self.assertEqual(c["http_503_total"], 1)
        self.assertEqual(self.ctx.metrics.timings["http_503_seconds"][0], 1)
        self.assertLess(self.ctx.metrics.timings["http_503_seconds"][2], 0.5)

    def test_pool_503_is_counted_by_reason(self):
        hold, release = threading.Event(), threading.Event()

        def hog():
            with self.store._conn() as c:
                c.execute("SELECT 1")
                hold.set()
                release.wait(10)
        t = threading.Thread(target=hog)
        t.start()
        self.assertTrue(hold.wait(5))
        self.assertEqual(self.get("/v1/metrics/stats")[0], 503)
        release.set()
        t.join()
        c = self.ctx.metrics.counters
        self.assertEqual((c['http_503_by_reason_total{reason="pool"}'], c["http_503_total"]), (1, 1))
        self.assertGreaterEqual(self.ctx.metrics.timings["http_503_seconds"][2], 0.25)

    def test_busy_pool_is_not_unready_even_between_handoffs(self):
        stats = self.store.hard_pool.get_stats
        self.store.borrowed = 1
        self.store.hard_pool.get_stats = lambda: {**stats(), "pool_available": 0}
        try:
            self.assertTrue(self.store._pool_exhausted())              # somebody holds one, none free, but borrowed < cap
        finally:
            self.store.hard_pool.get_stats = stats
            self.store.borrowed = 0
        self.assertFalse(self.store._pool_exhausted())                  # nobody holds one: a pool that cannot connect is not "busy"


class AcceptDelay(unittest.TestCase):
    def test_accept_delay_is_taken_once_per_connection_and_counts_against_the_budget(self):
        httpserver._tl.delay = 0.4
        self.assertEqual(httpserver.take_accept_delay(), 0.4)
        self.assertEqual(httpserver.take_accept_delay(), 0.0)            # a keep-alive follow-up is not charged again
        pool = FakePool()
        store = fake_store(pool, 1.0)
        store.begin_request(0.4)
        with store._conn():
            pass
        self.assertAlmostEqual(pool.timeouts[0], 0.6, delta=0.05)
        store.begin_request(7.0)                                         # started 7 s late: the pool is only tried for the minimum
        with store._conn():
            pass
        self.assertEqual(pool.timeouts[1], store.MIN_WAIT_S)

    def test_handler_thread_start_delay_is_measured_by_the_server(self):
        from http.server import BaseHTTPRequestHandler
        seen: list[float] = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append(httpserver.take_accept_delay())
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
        httpd = make_server(("127.0.0.1", 0), H, 16)
        threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            c.request("GET", "/")
            c.getresponse().read()
            c.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(len(seen), 1)
        self.assertTrue(0.0 <= seen[0] < 1.0)


if __name__ == "__main__":
    unittest.main()
