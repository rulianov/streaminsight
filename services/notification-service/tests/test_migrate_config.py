"""Additive migrations (cycle 9 lesson), configuration validation, NATS outage behaviour of the dispatcher, metrics text."""
from __future__ import annotations

import unittest
import uuid

from notification_service import schema as S
from notification_service.config import Config
from notification_service.store import PgStore

from .helpers import DB_URL, Harness, needs_db, settings


@needs_db
class MigrateTests(unittest.TestCase):
    def setUp(self):
        self.schema = f"nt_mig_{uuid.uuid4().hex[:8]}"
        self.store = PgStore(DB_URL, self.schema)
        self.addCleanup(lambda: (self.store.drop_schema(), self.store.close()))

    def tables(self):
        return {r[0] for r in self.store.q("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (self.schema,))}

    def test_migrate_is_idempotent_and_creates_the_defaults(self):
        self.assertEqual(self.store.migrate(), 6)
        self.assertEqual(self.store.migrate(), 6)
        for t in ("settings", "leader", "ingest_state", "seen", "inputs", "names", "windows", "active", "pending", "sent_times", "deliveries", "channel_stats",
                  "heartbeat", "meta", "dead_letter", "runtime_status", "runtime_settings", "schema_version", "mutes", "webhooks",
                  "webhook_trackers", "webhook_events", "webhook_status", "incident_settings", "incident_sent"):
            self.assertIn(t, self.tables())
        cfg = self.store.get_settings()
        self.assertEqual((cfg["revision"], cfg["cfg"]["enabled"], cfg["cfg"]["channels"]), ("", False, []))
        self.assertEqual(self.store.cursors(), {"alarm": 0, "health": 0})
        self.assertEqual(self.store.leader_info()["epoch"], 0)

    def test_a_step_that_was_stamped_but_never_completed_is_repaired(self):
        """The version table is bookkeeping, not a guard: the 1.0.1 defect class of metrics-service (a guarded step skipped on a half-migrated database)."""
        self.store.migrate()
        self.store.x("DROP TABLE dead_letter")
        self.store.x("DROP TABLE runtime_status")
        self.assertEqual(self.store.q("SELECT max(v) FROM schema_version")[0][0], 6)       # still stamped
        self.store.migrate()
        self.assertTrue({"dead_letter", "runtime_status"} <= self.tables())
        self.assertEqual(self.store.q("SELECT count(*) FROM dead_letter"), [(0,)])

    def test_a_later_additive_step_runs_and_the_old_release_still_works(self):
        self.store.migrate()
        self.store.x("INSERT INTO deliveries (kind, channel_id, idem_key, body, title, count, item_keys, state, created_at) "
                     "VALUES ('notify','c','k','{}','t',1,'{}','sent',1)")
        old = list(S.MIGRATIONS)
        S.MIGRATIONS.append((7, "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS priority int; CREATE TABLE IF NOT EXISTS extra (k text PRIMARY KEY);"))
        try:
            self.assertEqual(self.store.migrate(), 7)
            self.assertEqual(self.store.migrate(), 7)
        finally:
            S.MIGRATIONS[:] = old
        self.assertIn("extra", self.tables())
        self.assertEqual(self.store.migrate(), 7)                                              # the previous code on the newer schema: no error, nothing dropped
        self.assertIn("extra", self.tables())
        self.assertEqual(self.store.q("SELECT count(*), max(priority) FROM deliveries")[0], (1, None))

    def test_no_destructive_statement_in_any_step(self):
        for _version, sql in S.MIGRATIONS:
            for word in ("DROP ", "TRUNCATE", "DELETE FROM", "RENAME", "ALTER COLUMN", "DROP COLUMN"):
                self.assertNotIn(word, sql.upper())
            for line in sql.upper().split(";"):
                if "CREATE TABLE" in line or "CREATE INDEX" in line:
                    self.assertIn("IF NOT EXISTS", line)
                if "ADD COLUMN" in line:
                    self.assertIn("IF NOT EXISTS", line)

    def test_concurrent_migrations_serialise(self):
        import threading
        errors = []

        def run():
            try:
                s = PgStore(DB_URL, self.schema, pool_max=3, pool_api=1)
                s.migrate()
                s.close()
            except Exception as exc:                                                           # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=run) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])


class ConfigTests(unittest.TestCase):
    def test_defaults_and_timezone(self):
        c = Config.from_env({"NT_DB_URL": "x"})
        self.assertEqual((c.server_timezone, c.indoubt_policy, c.retry, c.max_alarm_age_s, c.default_instance, c.secret_name, c.lease_name),
                         ("America/New_York", "resend", "parity", 3600.0, "localhost.localdomain", "si-notify-webhooks", "notification-service"))
        self.assertEqual(Config.from_env({"NT_SERVER_TIMEZONE": "Europe/Paris"}).server_timezone, "Europe/Paris")
        with self.assertRaises(Exception):
            Config.from_env({"NT_SERVER_TIMEZONE": "Mars/Olympus"})

    def test_test_redirect_is_refused_outside_test_mode(self):
        with self.assertRaises(ValueError):
            Config.from_env({"NT_TEST_REDIRECT": "http://mock:8080"})
        c = Config.from_env({"NT_TEST_MODE": "true", "NT_TEST_REDIRECT": "http://mock:8080/"})
        self.assertEqual(c.test_redirect, "http://mock:8080")

    def test_invalid_values(self):
        for env in ({"NT_INDOUBT_POLICY": "maybe"}, {"NT_RETRY": "forever"}, {"NT_DB_SCHEMA": "No Good"}):
            with self.assertRaises(ValueError):
                Config.from_env(env)


@needs_db
class DispatcherOutageTests(unittest.TestCase):
    def test_nats_down_at_start_and_back_later(self):
        h = Harness(start=False)
        self.addCleanup(h.close)
        h.notifier.save(settings())
        h.alarms.fail_start = True
        h.health.fail_start = True
        h.dispatcher.takeover()
        h.sender = h.dispatcher.sender
        h.alarm()
        h.tick(1)
        self.assertEqual(h.sent, [])
        self.assertEqual(h.dispatcher.subscribed, set())
        h.alarms.fail_start = h.health.fail_start = False
        h.tick(1)
        self.assertEqual(len(h.sent), 1)                                                       # the alarm waited in the stream, nothing lost
        self.assertEqual(h.metrics.get("notify_ingest_errors_total", consumer="alarm"), 1)

    def test_nats_read_failure_resubscribes_from_the_cursor(self):
        h = Harness()
        self.addCleanup(h.close)
        h.notifier.save(settings())
        h.alarm(stream="one")
        h.tick(1)
        real = h.alarms.get_batch
        h.alarms.get_batch = lambda *a: (_ for _ in ()).throw(RuntimeError("connection closed"))
        h.alarm(stream="two")
        h.tick(1)
        h.alarms.get_batch = real
        h.tick(1)
        self.assertEqual(h.alarms.started_from[-1], 2)
        self.assertEqual(len(h.sent), 2)

    def test_database_outage_then_recovery_without_loss_or_duplicate(self):
        import psycopg
        from notification_service import store as store_mod
        h = Harness()
        self.addCleanup(h.close)
        h.notifier.save(settings())
        h.alarm(stream="a")
        h.tick(1)
        h.alarm(stream="b")
        real = store_mod.TickTxn.__enter__

        def down(self):
            raise psycopg.OperationalError("server closed the connection")
        store_mod.TickTxn.__enter__ = down
        try:
            for _ in range(3):
                with self.assertRaises(psycopg.OperationalError):
                    h.tick(1)
        finally:
            store_mod.TickTxn.__enter__ = real
        h.tick(1)
        h.tick(1)
        self.assertEqual(len(h.sent), 2)
        self.assertEqual([p["text"] for _, p in h.sent].count(h.sent[0][1]["text"]), 1)


class MetricsText(unittest.TestCase):
    def test_labels_render(self):
        from notification_service.metrics import Metrics
        m = Metrics()
        m.inc("notify_events_total", kind="alarm", outcome="matched")
        m.set("notify_leader", 1)
        text = m.render()
        self.assertIn('notify_events_total{kind="alarm",outcome="matched"} 1', text)
        self.assertIn("notify_leader 1", text)


if __name__ == "__main__":
    unittest.main()
