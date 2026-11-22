"""PostgreSQL store (needs HS_TEST_DB_URL): additive migrations under concurrency, atomic commits and fencing, history byte parity with the monolith's
SQLite `Store.host_series` (gate G2b logic), maintenance lock, application names."""
from __future__ import annotations

import json
import random
import socket
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

import psycopg

from health_service.store import Busy, FencedError, PgStore, envelope_uuid

from .helpers import DB_URL, T0, Stack, needs_db

ROOT = Path(__file__).resolve().parents[3]


def ev(ts, code="C", node="n1"):
    return {"ts": ts, "node": node, "severity": "info", "source": "x", "code": code, "message": "m"}


@needs_db
class Migrations(unittest.TestCase):
    def test_idempotent_concurrent_and_the_leader_row_and_default_subject_exist(self):
        s = Stack()
        try:
            errs = []

            def mig():
                try:
                    s.store.migrate("live")
                except Exception as exc:                            # noqa: BLE001
                    errs.append(exc)
            ts = [threading.Thread(target=mig) for _ in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(errs, [])
            self.assertEqual(s.store.migrate(), 2)                                         # cycle 19: storage_report
            self.assertEqual(s.store.leader_info()["epoch"], 0)
            self.assertEqual(s.store.get_setting("event_subject"), "shadow")             # first start seeds the setting; a later migrate never overrides it
        finally:
            s.close()

    def test_a_row_written_before_a_later_migration_survives_it(self):
        s = Stack()
        try:
            s.store.set_setting("event_subject", "live", "x")
            s.store.migrate("shadow")
            self.assertEqual(s.store.get_setting("event_subject"), "live")
        finally:
            s.close()


@needs_db
class Commit(unittest.TestCase):
    def setUp(self):
        self.s = Stack()
        self.epoch = self.s.store.become_leader("a")

    def tearDown(self):
        self.s.close()

    def test_a_stale_epoch_writes_nothing_at_all(self):
        self.s.store.become_leader("b")
        with self.assertRaises(FencedError):
            self.s.store.commit(self.epoch, "n1", [ev(1.0)], {"x": 1}, "subj", 1.0, 1.0, 1, {"t": 1.0, "cpu": 1, "app_cpu": 1, "memory": 1, "app_memory": 1, "swap": 0, "load1": 1})
        for table in ("events", "outbox", "host_samples", "nodes", "rule_state"):
            self.assertEqual(self.s.store.q(f"SELECT count(*) FROM {table}")[0][0], 0, table)

    def test_events_get_unique_uuid5_envelope_ids_and_an_outbox_row_with_the_subject(self):
        ids = self.s.store.commit(self.epoch, "n1", [ev(1.0, "A"), ev(2.0, "B")], {}, "si.v1.health.event")
        rows = self.s.store.qd("SELECT e.id, e.envelope_id::text AS env, o.subject FROM events e JOIN outbox o ON o.event_id = e.id ORDER BY e.id")
        self.assertEqual([r["id"] for r in rows], ids)
        self.assertEqual([r["env"] for r in rows], [envelope_uuid(i) for i in ids])
        self.assertEqual({r["subject"] for r in rows}, {"si.v1.health.event"})

    def test_a_failure_inside_the_transaction_rolls_everything_back(self):
        bad = ev(1.0)
        bad["severity"] = None                                       # NOT NULL violation after the host sample and the node row were written
        with self.assertRaises(psycopg.Error):
            self.s.store.commit(self.epoch, "n1", [ev(1.0, "A"), bad], {}, "s", 1.0, 1.0, 1, {"t": 1.0, "cpu": 1, "app_cpu": 1, "memory": 1, "app_memory": 1, "swap": 0, "load1": 1})
        for table in ("events", "outbox", "host_samples", "nodes", "rule_state"):
            self.assertEqual(self.s.store.q(f"SELECT count(*) FROM {table}")[0][0], 0, table)

    def test_the_same_host_sample_ts_is_stored_once(self):
        row = {"t": 5.0, "cpu": 1.0, "app_cpu": 1.0, "memory": 1.0, "app_memory": 1.0, "swap": 0.0, "load1": 1.0}
        for _ in range(2):
            self.s.store.commit(self.epoch, "n1", [], {}, "s", None, 5.0, 1, row)
        self.assertEqual(self.s.store.q("SELECT count(*) FROM host_samples")[0][0], 1)

    def test_a_leader_taking_over_waits_for_the_running_transaction(self):
        """`become_leader` updates the leader row; the tick transaction holds it FOR SHARE until commit."""
        entered, release, done = threading.Event(), threading.Event(), []

        def tx():
            with self.s.store.tx() as c:
                c.execute("SELECT epoch FROM leader WHERE id = 1 FOR SHARE")
                entered.set()
                release.wait(5)
        t = threading.Thread(target=tx)
        t.start()
        entered.wait(5)
        taker = threading.Thread(target=lambda: done.append(self.s.store.become_leader("b")))
        taker.start()
        taker.join(0.5)
        self.assertTrue(taker.is_alive())                            # blocked by the share lock
        release.set()
        t.join(5)
        taker.join(5)
        self.assertEqual(done, [self.epoch + 1])


@needs_db
class HistoryParity(unittest.TestCase):
    """G2b: the same rows in a baseline SQLite Store and in `host_samples`: `host_series` vs the service query, byte-identical JSON for 12 ranges."""

    def test_twelve_ranges_byte_identical(self):
        try:
            from streamscope.store import Store
        except Exception as exc:                                     # noqa: BLE001
            self.skipTest(f"streamscope is not importable: {exc}")
        s = Stack()
        try:
            rng = random.Random(7)
            now = T0 + 3 * 86400
            lite = Store(Path(tempfile.mkdtemp()) / "legacy.db")
            rows = []
            t = now - 2 * 86400 - 3
            while t < now:
                sample = {"t": t, "cpu": rng.uniform(0, 100), "app_cpu": rng.uniform(0, 5), "memory": rng.uniform(10, 90), "app_memory": rng.uniform(1, 8),
                          "swap": rng.choice([0.0, rng.uniform(0, 3)]), "load1": rng.uniform(0, 10)}
                rows.append(sample)
                lite.host_metric(sample)
                t += rng.choice([5.0, 5.0, 5.0, 5.01, 4.99, 5.37])
            with s.store.conn() as c:                                   # bulk load in ts order (what the leader does one row at a time)
                c.cursor().executemany("INSERT INTO host_samples (node, ts, cpu, app_cpu, memory, app_memory, swap, load1) VALUES ('n1', %(t)s, %(cpu)s, %(app_cpu)s, "
                                       "%(memory)s, %(app_memory)s, %(swap)s, %(load1)s)", rows)
            ranges = [300, 600, 900, 1800, 3600, 7200, 21600, 43200, 86400, 129600, 172800, 100000]
            self.assertEqual(len(ranges), 12)
            # SQLite >= 3.43 sums AVG() with Kahan-Babuska-Neumaier compensation, PostgreSQL (and SQLite < 3.43, e.g. Debian bookworm's 3.40) accumulate plainly:
            # on a new SQLite the AVG columns of buckets with several rows can differ in the LAST digit. MIN/MAX columns and the structure are always identical.
            exact = sqlite3.sqlite_version_info < (3, 43, 0)
            for rng_s in ranges:
                since, bucket = now - rng_s, max(5.0, rng_s / 360)
                with self.subTest(range=rng_s, sqlite=sqlite3.sqlite_version):
                    la, pa = lite.host_series(since, bucket), s.store.host_series("n1", since, bucket)
                    self.assertEqual(len(la), len(pa))
                    self.assertGreater(len(la), 10)
                    if exact:
                        self.assertEqual(json.dumps(la, separators=(",", ":")), json.dumps(pa, separators=(",", ":")))
                    for x, y in zip(la, pa):
                        self.assertEqual(list(x), list(y))                      # column order = legacy key order
                        for k in x:
                            if k in ("cpu", "app_cpu", "load1") and not exact:
                                self.assertAlmostEqual(x[k], y[k], delta=abs(x[k]) * 1e-12)
                            else:
                                self.assertEqual(x[k], y[k], k)
        finally:
            s.close()


@needs_db
class Maintenance(unittest.TestCase):
    def test_one_clean_at_a_time_across_pods_and_the_audit_rows(self):
        s = Stack()
        try:
            with s.store.maintenance() as m:
                run_id = m.start("all", {"scope": "all"})
                other = PgStore(DB_URL, s.schema, pool_max=3, pool_api=1, timeout_s=2.0)
                try:
                    with self.assertRaises(Busy):
                        with other.maintenance():
                            pass
                finally:
                    other.close()
                m.finish(run_id, 200, {"deleted": {}}, [{"name": "legacy-core", "status": 200, "deleted": {}}])
            with s.store.maintenance() as m:                         # the lock was released
                pass
            run = s.store.run(run_id)
            self.assertEqual((run["scope"], run["status"], run["owners"][0]["name"]), ("all", 200, "legacy-core"))
            self.assertEqual(len(s.store.runs()), 1)
        finally:
            s.close()


@needs_db
class Names(unittest.TestCase):
    def test_application_names_and_search_path_on_every_pooled_connection(self):
        s = Stack(pod="pod-z")
        try:
            s.store.q("SELECT 1")
            with s.store.api_scope():
                self.assertIn(s.schema, s.store.q("SHOW search_path")[0][0])
            with psycopg.connect(DB_URL, autocommit=True) as c:
                names = {r[0] for r in c.execute("SELECT application_name FROM pg_stat_activity WHERE application_name LIKE %s", ("hs-test-pod-z%",)).fetchall()}
            self.assertEqual(names, {"hs-test-pod-z-bg", "hs-test-pod-z-api"})
            with self.assertRaises(ValueError):
                PgStore(DB_URL, s.schema, pool_max=6, pool_api=2)             # the hard cap of 5 per pod
        finally:
            s.close()


class _Proxy:
    """A loopback TCP forwarder in front of PostgreSQL that can drop every established connection (what a failing network path or a restarting server does)."""

    def __init__(self, target: tuple[str, int]) -> None:
        import socket
        self.target, self.conns, self.lock = target, [], threading.Lock()
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.accepting = True
        threading.Thread(target=self._accept, daemon=True).start()

    def _pipe(self, a, b) -> None:
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            for x in (a, b):
                try:
                    x.close()
                except OSError:
                    pass

    def _accept(self) -> None:
        import socket
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            if not self.accepting:
                c.close()
                continue
            try:
                u = socket.create_connection(self.target, timeout=5)
            except OSError:
                c.close()
                continue
            with self.lock:
                self.conns += [c, u]
            threading.Thread(target=self._pipe, args=(c, u), daemon=True).start()
            threading.Thread(target=self._pipe, args=(u, c), daemon=True).start()

    def drop_all(self) -> None:
        with self.lock:
            conns, self.conns = self.conns, []
        for c in conns:
            try:
                # shutdown first: close() alone does not end a connection another thread is blocked in recv() on, so the
                # pooled connection sometimes survived the "drop" and the test saw no error (flaky)
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass

    def close(self) -> None:
        self.srv.close()
        self.drop_all()


@needs_db
class NetworkLoss(unittest.TestCase):
    """D-8: the pooled connections die (or hang) under a request. A request fails fast with a database error (-> 503 / X-SI-Partial: health-db) and the SAME
    process recovers once the path is back. The silent-drop variant (no RST) is covered by the libpq settings below, only observable on Linux (cluster G14)."""

    def test_connection_settings_bound_a_silent_loss(self):
        s = Stack()
        try:
            kw = s.store.net_kwargs
            self.assertLessEqual(kw["tcp_user_timeout"], 10000)
            self.assertEqual(kw["keepalives"], 1)
            self.assertLessEqual(kw["keepalives_idle"] + kw["keepalives_interval"] * kw["keepalives_count"], 30)
            self.assertEqual(s.store.q("SELECT 1")[0][0], 1)                                # libpq accepts every parameter
        finally:
            s.close()

    def test_a_dropped_path_fails_fast_and_recovers_in_the_same_process(self):
        import time
        from urllib.parse import urlsplit
        u = urlsplit(DB_URL)
        proxy = _Proxy((u.hostname or "127.0.0.1", u.port or 5432))
        store = None
        try:
            via = DB_URL.replace(f"{u.hostname}:{u.port}", f"127.0.0.1:{proxy.port}") if u.port else DB_URL
            store = PgStore(via, "public", timeout_s=2.0, app_name="hs-test-netloss")
            self.assertEqual(store.q("SELECT 1")[0][0], 1)
            proxy.accepting = False
            proxy.drop_all()
            started = time.time()
            with self.assertRaises(psycopg.Error):
                store.q("SELECT 1")
            self.assertLess(time.time() - started, 20)
            proxy.accepting = True
            deadline, ok = time.time() + 20, False
            while time.time() < deadline and not ok:
                try:
                    ok = store.q("SELECT 1")[0][0] == 1
                except psycopg.Error:
                    time.sleep(0.5)
            self.assertTrue(ok, "the pool did not recover")
        finally:
            if store:
                store.close()
            proxy.close()


if __name__ == "__main__":
    unittest.main()
