"""1.1.2: every 503 is counted and timed by reason, the handler reports its own time in headers, the wait budget starts at accept()."""
from __future__ import annotations

import threading
import unittest

from alarm_service import httpserver
from alarm_service.api import make_context, make_handler
from alarm_service.config import Config

from .helpers import http_call, needs_pg, serve
from .test_fix_tg10 import FakePool, fake_store
from .test_pool import drop, pooled_store


@needs_pg
class Every503(unittest.TestCase):
    def test_pool_503_is_counted_by_reason_and_the_headers_are_sent(self):
        store, _ = pooled_store(1, timeout=0.3)
        self.addCleanup(drop, store)
        ctx = make_context(Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": "", "AL_NATS_URL": ""}), store)
        httpd, port = serve(make_handler(ctx))
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        hold, release = threading.Event(), threading.Event()

        def hog():
            with store._conn() as c:
                c.execute("SELECT 1")
                hold.set()
                release.wait(10)
        t = threading.Thread(target=hog)
        t.start()
        self.assertTrue(hold.wait(5))
        status, headers, _ = http_call(port, "GET", "/v1/alarms/stats")
        release.set()
        t.join()
        self.assertEqual(status, 503)
        lower = {k.lower() for k in headers}
        self.assertTrue({"x-si-handler-ms", "x-si-accept-delay-ms"} <= lower, lower)
        c = ctx.metrics.counters
        self.assertEqual((c['http_503_by_reason_total{reason="pool"}'], c["http_503_total"]), (1, 1))
        self.assertGreaterEqual(ctx.metrics.timings["http_503_seconds"][2], 0.25)

    def test_busy_pool_is_not_unready_between_handoffs(self):
        store, _ = pooled_store(1, timeout=0.3)
        self.addCleanup(drop, store)
        stats = store.pool.get_stats
        store.borrowed = 1
        store.pool.get_stats = lambda: {**stats(), "pool_available": 0}
        try:
            self.assertTrue(store._pool_exhausted())
        finally:
            store.pool.get_stats = stats
            store.borrowed = 0
        self.assertFalse(store._pool_exhausted())


class AcceptDelay(unittest.TestCase):
    def test_taken_once_and_charged_to_the_budget(self):
        httpserver._tl.delay = 0.4
        self.assertEqual(httpserver.take_accept_delay(), 0.4)
        self.assertEqual(httpserver.take_accept_delay(), 0.0)
        pool = FakePool()
        store = fake_store(pool, 1.0)
        store.begin_request(0.4)
        with store._conn():
            pass
        self.assertAlmostEqual(pool.timeouts[0], 0.6, delta=0.05)
        store.begin_request(9.0)
        with store._conn():
            pass
        self.assertEqual(pool.timeouts[1], store.MIN_WAIT_S)


if __name__ == "__main__":
    unittest.main()
