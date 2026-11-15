"""1.1.1 (cycle 14 fix round): per-request wait budget, listen backlog, pool shrink, batched sources statements, applier synchronous_commit,
housekeeping off the ingest thread, writer telemetry. The pieces that need PostgreSQL skip without MS_TEST_DB_URL."""
from __future__ import annotations

import json
import threading
import time
import unittest
from contextlib import contextmanager

import psycopg
import psycopg_pool

from metrics_service import log as ms_log
from metrics_service.applier import Applier
from metrics_service.config import Config
from metrics_service.httpserver import make_server
from metrics_service.ingest import Delivered, Ingest
from metrics_service.metrics import Metrics
from metrics_service.store import PgStore

from .helpers import PG_URL, partitions_for, scratch_store
from .test_ingest_loop import FakeSource, probe_sample
from .test_pool import capped_store, drop, make_ctx, serve

ms_log.QUIET = True
needs_pg = unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set (PostgreSQL needed)")
NOW = time.time()


class FakePool:
    """Records the `timeout` of every connection() call and makes each one wait `wait_s` first (a busy pool)."""

    def __init__(self, wait_s: float = 0.0, fail_after: int | None = None) -> None:
        self.timeouts: list[float] = []
        self.wait_s, self.fail_after = wait_s, fail_after

    @contextmanager
    def connection(self, timeout: float):
        self.timeouts.append(timeout)
        time.sleep(self.wait_s)
        if self.fail_after is not None and len(self.timeouts) > self.fail_after:
            raise psycopg_pool.PoolTimeout("couldn't get a connection")
        yield object()


def fake_store(pool: FakePool, timeout: float) -> PgStore:
    store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_size=0, pool_timeout_s=timeout)
    store.pool_max, store.hard_pool = 3, pool
    return store


class Config111(unittest.TestCase):
    def test_new_defaults(self):
        cfg = Config.from_env({"MS_DB_URL": "x"})
        self.assertEqual((cfg.pool_max_idle_s, cfg.http_backlog, cfg.writer_sync_commit, cfg.housekeeping_thread), (30.0, 128, "off", True))

    def test_overrides_and_validation(self):
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_DB_POOL_MAX_IDLE_S": "45", "MS_HTTP_BACKLOG": "256", "MS_WRITER_SYNC_COMMIT": "ON",
                               "MS_HOUSEKEEPING_THREAD": "false"})
        self.assertEqual((cfg.pool_max_idle_s, cfg.http_backlog, cfg.writer_sync_commit, cfg.housekeeping_thread), (45.0, 256, "on", False))
        self.assertEqual(Config.from_env({"MS_DB_URL": "x", "MS_HTTP_BACKLOG": "1"}).http_backlog, 5)
        with self.assertRaises(ValueError):
            Config.from_env({"MS_DB_URL": "x", "MS_WRITER_SYNC_COMMIT": "remote_apply; DROP TABLE x"})

    def test_applier_refuses_an_unknown_synchronous_commit(self):
        with self.assertRaises(ValueError):
            Applier(object(), object(), sync_commit="off; select 1")


class WaitBudget(unittest.TestCase):
    """G10 (a): the pool timeout is applied per getconn by psycopg_pool; a request that needs several connections must not wait it several times."""

    def test_each_acquisition_gets_only_what_is_left(self):
        pool = FakePool(wait_s=0.3)
        store = fake_store(pool, timeout=1.0)
        store.begin_request()
        for _ in range(4):
            with store._conn():
                pass
        self.assertEqual(pool.timeouts[0], 1.0)
        self.assertAlmostEqual(pool.timeouts[1], 0.7, delta=0.1)
        self.assertAlmostEqual(pool.timeouts[2], 0.4, delta=0.1)
        self.assertAlmostEqual(pool.timeouts[3], 0.1, delta=0.1)
        with store._conn():                                           # spent: a 10 ms try (psycopg_pool refuses 0 even for an idle connection)
            pass
        self.assertEqual(pool.timeouts[4], store.MIN_WAIT_S)

    def test_working_time_does_not_spend_the_budget(self):
        pool = FakePool(wait_s=0.0)
        store = fake_store(pool, timeout=1.0)
        store.begin_request()
        for _ in range(3):
            with store._conn():
                time.sleep(0.2)                                        # a slow query on a borrowed connection
        self.assertTrue(all(t >= 0.99 for t in pool.timeouts), pool.timeouts)

    def test_no_budget_outside_a_request_and_after_end_request(self):
        pool = FakePool(wait_s=0.2)
        store = fake_store(pool, timeout=1.0)
        with store._conn():
            pass
        with store._conn():
            pass
        self.assertEqual(pool.timeouts, [1.0, 1.0])                    # writer / CronJob threads: always the full timeout
        store.begin_request()
        with store._conn():
            pass
        store.end_request()
        with store._conn():
            pass
        self.assertEqual(pool.timeouts[2], 1.0)
        self.assertEqual(pool.timeouts[3], 1.0)

    def test_budget_is_per_thread(self):
        pool = FakePool(wait_s=0.3)
        store = fake_store(pool, timeout=1.0)
        store.begin_request()
        with store._conn():
            pass
        seen: list[float] = []
        t = threading.Thread(target=lambda: (store.begin_request(), store._conn().__enter__(), seen.append(pool.timeouts[-1])))
        t.start()
        t.join()
        self.assertEqual(seen, [1.0])

    @needs_pg
    def test_a_request_behind_a_busy_pool_gets_its_503_at_the_pool_timeout_not_at_a_multiple_of_it(self):
        timeout = 1.0
        store, _ = capped_store(1, timeout=timeout)
        self.addCleanup(drop, store)
        release1, release2 = threading.Event(), threading.Event()
        got1, got2 = threading.Event(), threading.Event()

        def hold(got: threading.Event, release: threading.Event) -> None:
            with store._conn() as c:
                c.execute("SELECT 1")
                got.set()
                release.wait(15)
        h1 = threading.Thread(target=hold, args=(got1, release1))
        h1.start()
        self.assertTrue(got1.wait(5))
        outcome: dict = {}

        def request() -> None:
            started = time.monotonic()
            store.begin_request()
            try:
                store.read(lambda cur: cur.execute("SELECT pg_sleep(0.3)"))        # waits ~0.6 s for the pool, then works 0.3 s
                outcome["first_done"] = time.monotonic() - started
                store.read(lambda cur: cur.execute("SELECT 1"))                     # queued behind h2: needs the REST of the budget
                outcome["result"] = "served"
            except psycopg_pool.PoolTimeout:
                outcome["result"] = "503"
            finally:
                store.end_request()
                outcome["elapsed"] = time.monotonic() - started
        r = threading.Thread(target=request)
        r.start()
        time.sleep(0.6)
        release1.set()                                                   # the request gets its first connection after 0.6 s
        time.sleep(0.1)
        h2 = threading.Thread(target=hold, args=(got2, release2))        # queues for the connection while the request is working
        h2.start()
        r.join(10)
        release2.set()
        h1.join(5)
        h2.join(5)
        self.assertEqual(outcome["result"], "503")
        self.assertGreater(outcome["first_done"], 0.5)
        # 0.6 s wait + 0.3 s work + the 0.4 s left of the budget = 1.3 s; per-getconn timeouts would have made it 0.6 + 0.3 + 1.0 = 1.9 s
        self.assertLess(outcome["elapsed"], timeout + 0.45, outcome)

    @needs_pg
    def test_the_503_is_timed_on_the_server_side(self):
        store, _ = capped_store(1, timeout=0.3)
        self.addCleanup(drop, store)
        ctx = make_ctx(store)
        httpd, port = serve(ctx)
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
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        c.request("GET", "/api/metrics")
        self.assertEqual(c.getresponse().status, 503)
        c.close()
        release.set()
        t.join()
        t503 = ctx.metrics.timings["busy_503_seconds"]
        self.assertEqual(t503[0], 1)
        self.assertGreaterEqual(t503[2], 0.25)
        self.assertLess(t503[2], 1.3)
        self.assertIsNone(getattr(store.tl, "waited", None))           # end_request ran


class Backlog(unittest.TestCase):
    def test_listen_backlog_is_configurable(self):
        from http.server import BaseHTTPRequestHandler
        httpd = make_server(("127.0.0.1", 0), BaseHTTPRequestHandler, 200)
        try:
            self.assertEqual(httpd.request_queue_size, 200)
            self.assertTrue(httpd.daemon_threads)
        finally:
            httpd.server_close()
        httpd = make_server(("127.0.0.1", 0), BaseHTTPRequestHandler, 1)
        try:
            self.assertEqual(httpd.request_queue_size, 5)               # never below the stdlib default
        finally:
            httpd.server_close()


class PoolShrink(unittest.TestCase):
    """G10 (b): psycopg_pool closes ONE idle connection per max_idle tick, and only if some connection was unused during the whole tick."""

    def test_pool_gets_the_configured_max_idle(self):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", pool_size=0, pool_max=3, pool_max_idle_s=30.0, connect_timeout=1)
        try:
            self.assertEqual((store.hard_pool.max_idle, store.hard_pool.min_size, store.hard_pool.max_size), (30.0, 1, 3))
        finally:
            store.close_pool()

    @needs_pg
    def test_pool_returns_to_min_size_within_three_ticks(self):
        max_idle = 0.6
        schema = "test_shrink"
        app = "ms-shrink-" + str(int(time.time()))
        store = PgStore(PG_URL, schema, pool_size=0, pool_max=3, pool_max_idle_s=max_idle, app_name=app)
        self.addCleanup(store.close_pool)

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


@needs_pg
class ApplierStatements(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()

    def tearDown(self):
        self.store.close_pool()
        self.store.drop_schema()

    def test_synchronous_commit_is_set_on_the_applier_session_only(self):
        ap = Applier(self.store, partitions_for(self.store), sync_commit="off")
        try:
            self.assertEqual(ap._conn().execute("SHOW synchronous_commit").fetchone()[0], "off")
            with self.store._conn() as other:
                self.assertEqual(other.execute("SHOW synchronous_commit").fetchone()[0], "on")
        finally:
            ap.reset()
        ap2 = Applier(self.store, partitions_for(self.store))
        try:
            self.assertEqual(ap2._conn().execute("SHOW synchronous_commit").fetchone()[0], "on")      # unset = the server default
        finally:
            ap2.reset()

    def test_many_sources_one_batch_get_keys_and_their_state_in_single_statements(self):
        ap = Applier(self.store, partitions_for(self.store), sync_commit="off")
        ts = float(int(time.time()))
        row = {"bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0}
        ops = [{"op": "sample", "seq": i + 1, "source_id": f"S{i:03d}", "origin": 2 if i % 2 else 1, "ts": ts + i / 100, "row": row, "srt": None,
                "active": True, "boot": f"boot{i}"} for i in range(300)]
        try:
            res = ap.apply_batch(ops, 300)
            self.assertEqual((res.samples, res.last_seq), (300, 300))
            with self.store._conn() as c:
                n, distinct = c.execute("SELECT count(*), count(DISTINCT source_key) FROM sources").fetchone()
                self.assertEqual((n, distinct), (300, 300))
                got = {r[0]: r[1:] for r in c.execute("SELECT source_id, record_origin, record_ts, last_boot FROM sources").fetchall()}
            for i in (0, 1, 150, 299):
                self.assertEqual(got[f"S{i:03d}"], (2 if i % 2 else 1, ts + i / 100, f"boot{i}" if i % 2 else got[f"S{i:03d}"][2]))
            # probe sources keep their boot; legacy ones have none to store (empty string from the decoder is stored as is)
            self.assertEqual(got["S001"][2], "boot1")
            # a second batch updates the same rows
            ops2 = [{**op, "seq": 300 + i + 1, "ts": ts + 10 + i / 100} for i, op in enumerate(ops)]
            ap.apply_batch(ops2, 600)
            with self.store._conn() as c:
                ts2 = {r[0]: r[1] for r in c.execute("SELECT source_id, record_ts FROM sources").fetchall()}
            self.assertAlmostEqual(ts2["S007"], ts + 10 + 7 / 100)
            self.assertEqual(len(ts2), 300)
        finally:
            ap.reset()

    def test_idempotency_and_noop_counter_still_hold(self):
        ap = Applier(self.store, partitions_for(self.store), sync_commit="off")
        ts = float(int(time.time()))
        row = {"bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0}
        ops = [{"op": "sample", "seq": i + 1, "source_id": f"S{i}", "origin": 2, "ts": ts, "row": row, "srt": None, "active": True, "boot": "b"} for i in range(5)]
        try:
            self.assertEqual(ap.apply_batch(ops, 5).samples, 5)
            again = [{**op, "seq": 100 + op["seq"]} for op in ops]                   # same (source, ts) under new sequence numbers: ON CONFLICT DO NOTHING
            res = ap.apply_batch(again, 105)
            self.assertEqual((res.samples, res.samples_conflict), (0, 5))
        finally:
            ap.reset()


@needs_pg
class HousekeepingThread(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()

    def tearDown(self):
        self.store.close_pool()
        self.store.drop_schema()

    def rows(self) -> int:
        with self.store._conn() as c:
            return c.execute("SELECT count(*) FROM samples_1s").fetchone()[0]

    def test_a_blocked_anti_entropy_request_does_not_hold_the_ingest_loop(self):
        entered, release = threading.Event(), threading.Event()

        class SlowReplySource(FakeSource):
            def request(self, subject, payload, timeout):
                entered.set()
                release.wait(20)                                          # a bridge that does not answer for a long time
                return super().request(subject, payload, timeout)
        msgs = [probe_sample(i, NOW - 100 + i) for i in range(1, 61)]
        src = SlowReplySource(msgs)
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_ANTI_ENTROPY_S": "0.01", "MS_ANTI_ENTROPY_ALL_S": "0", "MS_HOUSEKEEPING_THREAD": "true"})
        ing = Ingest(cfg, self.store, Applier(self.store, partitions_for(self.store)), src, Metrics("t_"))
        stop = threading.Event()
        t = threading.Thread(target=ing.run_forever, args=(stop,))
        t.start()
        try:
            self.assertTrue(entered.wait(10), "housekeeping never reached the anti-entropy request")
            deadline = time.time() + 10
            while time.time() < deadline and self.rows() < 60:
                time.sleep(0.05)
            self.assertEqual(self.rows(), 60)                             # ingest finished while the request is STILL blocked
            self.assertFalse(release.is_set())
        finally:
            release.set()
            stop.set()
            t.join(15)
        self.assertFalse(t.is_alive())

    def test_without_the_thread_housekeeping_runs_inline(self):
        calls: list[str] = []
        msgs = [probe_sample(i, NOW - 100 + i) for i in range(1, 6)]
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_ANTI_ENTROPY_S": "0", "MS_ANTI_ENTROPY_ALL_S": "0", "MS_HOUSEKEEPING_THREAD": "false"})
        ing = Ingest(cfg, self.store, Applier(self.store, partitions_for(self.store)), FakeSource(msgs), Metrics("t_"))
        ing.housekeeping = lambda: (calls.append(threading.current_thread().name), None)[1]       # type: ignore[method-assign]
        stop = threading.Event()
        t = threading.Thread(target=ing.run_forever, args=(stop,), name="ingest-main")
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and not calls:
            time.sleep(0.02)
        stop.set()
        t.join(10)
        self.assertTrue(calls and set(calls) == {"ingest-main"}, calls)

    def test_a_housekeeping_error_is_counted_and_does_not_stop_ingest(self):
        msgs = [probe_sample(i, NOW - 100 + i) for i in range(1, 11)]
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_ANTI_ENTROPY_S": "0", "MS_ANTI_ENTROPY_ALL_S": "0"})
        ing = Ingest(cfg, self.store, Applier(self.store, partitions_for(self.store)), FakeSource(msgs), Metrics("t_"))

        def boom() -> None:
            raise RuntimeError("housekeeping broke")
        ing.housekeeping = boom                                           # type: ignore[method-assign]
        stop = threading.Event()
        t = threading.Thread(target=ing.run_forever, args=(stop,))
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and (self.rows() < 10 or not ing.metrics.counters.get("housekeeping_errors_total")):
            time.sleep(0.05)
        stop.set()
        t.join(15)
        self.assertEqual(self.rows(), 10)
        self.assertGreaterEqual(ing.metrics.counters.get("housekeeping_errors_total", 0), 1)

    def test_batch_telemetry(self):
        class QSource(FakeSource):
            def queue_size(self):
                return 7
        msgs = [probe_sample(i, NOW - 100 + i) for i in range(1, 31)]
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_ANTI_ENTROPY_S": "0", "MS_ANTI_ENTROPY_ALL_S": "0"})
        ing = Ingest(cfg, self.store, Applier(self.store, partitions_for(self.store)), QSource(msgs), Metrics("t_"))
        ing.step(0.01)
        text = ing.metrics.render()
        self.assertIn("t_batch_messages_count 1", text)
        self.assertIn('t_batch_messages_bucket{le="50"} 1', text)
        self.assertIn('t_batch_messages_bucket{le="10"} 0', text)
        self.assertIn("t_apply_seconds_count 1", text)
        self.assertIn("t_queue_depth 7", text)
        # the lag histogram keeps its metric name and now resolves 10..30 s
        ing.metrics.observe_many("lag_seconds", [12.0, 25.0])
        text = ing.metrics.render()
        self.assertIn('t_lag_seconds_bucket{le="15"} 1', text)
        self.assertIn('t_lag_seconds_bucket{le="30"} 2', text)


class MetricsBuckets(unittest.TestCase):
    def test_custom_buckets_are_fixed_by_the_first_observation(self):
        m = Metrics("x_")
        m.observe_many("sizes", [3.0, 70.0], (1.0, 10.0, 100.0))
        m.observe_many("sizes", [5.0])
        text = m.render()
        self.assertIn('x_sizes_bucket{le="10"} 2', text)
        self.assertIn('x_sizes_bucket{le="100"} 3', text)
        self.assertIn('x_sizes_bucket{le="+Inf"} 3', text)
        self.assertNotIn('le="120"', text)
        self.assertIn("x_sizes_max 70", text)


if __name__ == "__main__":
    unittest.main()
