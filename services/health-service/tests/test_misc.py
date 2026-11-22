"""Config, schema (additive only), timezone, Lease release, signals, metrics."""
from __future__ import annotations

import re
import signal
import threading
import time
import unittest

from health_service import schema as S
from health_service.config import Config
from health_service.leader import LeaderElector
from .sigprobe import needs_self_signals
from health_service.shutdown import Shutdown
from health_service.tz import TimezoneProvider

from .fakes import FakeKube


class ConfigTests(unittest.TestCase):
    def test_defaults_and_pool_hard_cap(self):
        c = Config.from_env({})
        self.assertEqual((c.db_pool_max, c.db_pool_api, c.initial_event_subject, c.server_timezone, c.retention_days), (5, 2, "shadow", "America/New_York", 30))
        self.assertEqual(c.owners[0]["name"], "legacy-core")
        self.assertEqual([o["name"] for o in c.owners], ["legacy-core", "ts-analysis", "alarm-service", "scte35-service", "metrics-service"])
        with self.assertRaises(ValueError):
            Config.from_env({"HS_DB_POOL_MAX": "6"})                # hard cap 5 per pod
        with self.assertRaises(ValueError):
            Config.from_env({"HS_DB_POOL_MAX": "3", "HS_DB_POOL_API": "3"})

    def test_validation(self):
        for env in ({"HS_DB_SCHEMA": "Bad-Name"}, {"HS_EVENT_SUBJECT": "x"}, {"HS_NODE_IN_MESSAGE": "x"}, {"HS_SERVER_TIMEZONE": "Not/AZone"}, {"HS_OWNERS": '[{"name":"a"}]'}):
            with self.subTest(env):
                with self.assertRaises(Exception):
                    Config.from_env(env)

    def test_owner_and_disk_overrides(self):
        c = Config.from_env({"HS_OWNERS": '[{"name":"ts-analysis","url":"http://x","kind":"purge","map":{"analyses":"analyses"}}]', "HS_DISKS": "[]"})
        self.assertEqual(len(c.owners), 1)
        self.assertEqual(c.disks, ())


class Schema(unittest.TestCase):
    def test_every_step_is_additive_and_idempotent(self):
        for step, sql in S.MIGRATIONS:
            for stmt in [x.strip() for x in sql.split(";") if x.strip()]:
                with self.subTest(step=step, stmt=stmt[:50]):
                    self.assertRegex(stmt, r"^CREATE (TABLE|INDEX) IF NOT EXISTS ")
                    for word in S.DESTRUCTIVE:
                        self.assertNotIn(word, stmt.upper())

    def test_metric_columns_are_double_precision_not_real(self):
        sql = " ".join(s for _, s in S.MIGRATIONS)
        self.assertNotRegex(sql, r"\breal\b")
        self.assertIn("host_samples", sql)


class Timezone(unittest.TestCase):
    def provider(self, answers, **kw):
        t = [1000.0]
        calls = []

        def fetch(base, path, timeout):
            calls.append(path)
            a = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(a, Exception):
                raise a
            return a
        p = TimezoneProvider("http://n", "America/New_York", clock=lambda: t[0], fetch=fetch, **kw)
        return p, t, calls

    def test_follows_the_notifier_then_keeps_the_last_known_when_it_is_down(self):
        from health_service.httpc import Unavailable
        p, t, calls = self.provider([{"timezone": {"effective": "UTC"}}, Unavailable("down")])
        self.assertEqual(p.zone().key, "UTC")
        t[0] += 61
        self.assertEqual(p.zone().key, "UTC")                       # notifier down: last known zone
        self.assertEqual(len(calls), 2)

    def test_notifier_never_reachable_uses_the_server_zone_and_garbage_falls_back(self):
        from health_service.httpc import Unavailable
        p, _, _ = self.provider([Unavailable("down")])
        self.assertEqual(p.zone().key, "America/New_York")
        p, _, _ = self.provider([{"timezone": {"effective": "Not/AZone"}}])
        self.assertEqual(p.zone().key, "America/New_York")
        p, _, _ = self.provider([{"nonsense": 1}])
        self.assertEqual(p.zone().key, "America/New_York")

    def test_switching_the_notifier_zone_changes_the_next_text(self):
        p, t, _ = self.provider([{"timezone": {"effective": "America/New_York"}}, {"timezone": {"effective": "UTC"}}])
        self.assertEqual(p.zone().key, "America/New_York")
        t[0] += 61
        self.assertEqual(p.zone().key, "UTC")

    def test_one_attempt_per_ttl_even_when_it_fails(self):
        from health_service.httpc import Unavailable
        p, t, calls = self.provider([Unavailable("down")])
        for _ in range(5):
            p.zone()
        self.assertEqual(len(calls), 1)


class Lease(unittest.TestCase):
    def test_release_hands_the_lease_back_at_once_and_never_renews_again(self):
        kube = FakeKube()
        a = LeaderElector(kube, "ns", "health-service", "pod-a")
        b = LeaderElector(kube, "ns", "health-service", "pod-b")
        self.assertTrue(a.try_acquire_or_renew())
        self.assertFalse(b.try_acquire_or_renew())
        a.release()
        self.assertFalse(a.try_acquire_or_renew())                  # a stopped elector never reacquires
        self.assertIsNone(kube.get_lease("ns", "health-service")["spec"]["holderIdentity"])
        self.assertTrue(b.try_acquire_or_renew())                   # the standby takes over on its next attempt, without waiting for the 15 s expiry


@needs_self_signals
class Signals(unittest.TestCase):
    def test_replaced_handler_is_detected_and_repaired_and_trigger_is_idempotent(self):
        stop = threading.Event()
        drained = []
        sd = Shutdown(stop, lambda: drained.append(1))
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            sd.install()
            self.assertTrue(sd.handlers_intact())
            signal.signal(signal.SIGTERM, lambda *a: None)          # what kopf's add_signal_handler did to source-controller 1.0.3
            self.assertFalse(sd.handlers_intact())
            self.assertTrue(sd.install())
            self.assertTrue(sd.handlers_intact())
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGTERM)
            self.assertTrue(sd.done.wait(2))
            self.assertEqual(drained, [1])
            self.assertTrue(stop.is_set())
        finally:
            for s, h in old.items():
                signal.signal(s, h)


if __name__ == "__main__":
    unittest.main()
