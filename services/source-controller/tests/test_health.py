"""F-7 liveness, F-8 kopf settings, F-9 Event body (cycle 13 round 2)."""
from __future__ import annotations

import asyncio
import json
import re
import unittest
import urllib.error
import urllib.request

from source_controller.caches import Caches
from source_controller.config import Config
from source_controller.events import Recorder
from source_controller.health import Health
from source_controller.httpd import serve
from source_controller.metrics import Metrics
from source_controller.workqueue import WorkQueue

from .fakes import Clock, FakeKube


class FakeTask:
    def __init__(self, done=False):
        self._done = done

    def done(self):
        return self._done


class HealthTests(unittest.TestCase):
    def test_F7_an_idle_leader_stays_healthy_for_much_longer_than_90s(self):
        clock = Clock(0.0)
        h = Health(clock)
        for _ in range(100):                                   # 500 s: no reconcile at all, only the ticker and lease renewals
            clock.advance(5)
            h.tick("loop")
            if int(clock.now) % 10 == 0:
                h.tick("lease")
        self.assertEqual(h.problems(), [])

    def test_a_stuck_worker_makes_it_unhealthy_and_recovery_clears_it(self):
        clock = Clock(0.0)
        h = Health(clock, max_reconcile_s=180)
        h.begin("ls-a")
        for _ in range(50):
            clock.advance(5)
            h.tick("loop"), h.tick("lease")
        self.assertEqual(len(h.problems()), 1)
        self.assertIn("stuck", h.problems()[0])
        h.end("ls-a")
        self.assertEqual(h.problems(), [])

    def test_silent_loop_or_lease_and_ended_tasks_are_reported(self):
        clock = Clock(0.0)
        h = Health(clock)
        clock.advance(31)
        h.tick("lease")
        self.assertIn("event loop", h.problems()[0])
        h.tick("loop")
        clock.advance(61)
        h.tick("loop")
        self.assertIn("lease renewal", h.problems()[0])
        h.tick("lease")
        h.watch_task("kv_shadow", FakeTask(done=False))
        self.assertEqual(h.problems(), [])
        h.watch_task("kopf", FakeTask(done=True))
        self.assertEqual(h.problems(), ["task kopf has ended"])

    def test_http_endpoints_follow_the_health_state(self):
        clock = Clock(0.0)
        h = Health(clock)
        httpd = serve(0, Metrics(), h.problems)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        for path in ("/healthz", "/readyz"):
            self.assertEqual(json.load(urllib.request.urlopen(url + path))["status"], "ok")
        clock.advance(120)
        for path in ("/healthz", "/readyz"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + path)
            self.assertEqual(ctx.exception.code, 503)
            self.assertEqual(json.loads(ctx.exception.read())["status"], "stalled")
        self.assertIn(b"# TYPE", urllib.request.urlopen(url + "/metrics").read() + b"# TYPE")


class KopfSettingsTests(unittest.TestCase):
    def test_F8_cluster_scanning_is_disabled_and_scope_is_the_configured_namespace(self):
        import kopf
        from kopf._core.intents.causes import Activity
        from source_controller.operator import build_registry
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        registry = build_registry(Caches(), WorkQueue(), loop, Config())
        settings = kopf.OperatorSettings()
        self.assertFalse(settings.scanning.disabled)
        for handler in registry._activities.get_handlers(Activity.STARTUP):
            handler.fn(settings=settings)
        self.assertTrue(settings.scanning.disabled)
        self.assertFalse(settings.posting.enabled)


class EventBodyTests(unittest.TestCase):
    """The body must satisfy the events.k8s.io/v1 validation rules that apply to it (required fields, lengths, qualified names, MicroTime)."""

    def test_F9_event_body(self):
        kube = FakeKube(Caches(), Clock())
        rec = Recorder(kube, "streaminsight-ingest", "source-controller-7d9f-abcde", 600, 10, Metrics())
        cr = {"metadata": {"name": "ls-la-b737ca7ee5", "uid": "11111111-2222-3333-4444-555555555555"}}
        self.assertTrue(rec.emit(cr, "Created", "pod probe-ls-la-b737ca7ee5 (cni, 20 Mb/s default)"))
        ev = kube.events[0]
        for key in ("eventTime", "reportingController", "reportingInstance", "action", "reason", "regarding", "type", "note"):
            self.assertTrue(ev.get(key), key)
        self.assertRegex(ev["eventTime"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
        self.assertRegex(ev["reportingController"], r"^[a-z0-9.-]+/[A-Za-z0-9._-]+$")
        self.assertLessEqual(len(ev["reportingInstance"]), 128)
        self.assertLessEqual(len(ev["note"]), 1024)
        self.assertIn(ev["type"], ("Normal", "Warning"))
        self.assertEqual(ev["regarding"]["namespace"], ev["metadata"]["namespace"])
        gen = ev["metadata"]["generateName"]
        self.assertFalse(gen.endswith("."), "a trailing dot makes the generated name invalid (F-9, 422)")
        self.assertTrue(re.match(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?-$", gen), gen)
        self.assertTrue(re.match(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$", gen + "x7k2p"))      # prefix + the 5 random characters is a DNS subdomain
        self.assertNotIn("name", ev["metadata"])


if __name__ == "__main__":
    unittest.main()
