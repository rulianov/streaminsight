"""Failure visibility (1.0.2): per-channel results, dead letter list and retry, status ok/degraded/failing, metrics, ERROR log, scrubbed errors, heartbeat stop, and the
monolith GET /api/notifications staying unchanged."""
from __future__ import annotations

import contextlib
import io
import json
import threading
import unittest
import urllib.request

from notification_service import log as logmod
from notification_service.api import Context, serve_http
from notification_service.delivery import alarm_ids, safe_error
from notification_service.notify_vendored import DeliveryError

from .helpers import SLACK, TEAMS, TOKEN, Harness, needs_db, settings
from .test_api import request


def two_channels():
    cfg = settings(channels=["aaaaaaaa", "bbbbbbbb"])
    cfg["channels"].append({"id": "bbbbbbbb", "type": "teams", "name": "Teams", "url": TEAMS})
    return cfg


class Pure(unittest.TestCase):
    def test_safe_error_removes_urls_and_secrets(self):
        logmod.redact(SLACK)
        text = safe_error(f"connection failed: HTTPSConnectionPool(host='hooks.slack.com'): GET {SLACK}?x=1 and https://evil.example/{TOKEN}")
        self.assertNotIn("XXXX", text)
        self.assertNotIn("http", text)
        self.assertNotIn(TOKEN, text)
        self.assertLessEqual(len(safe_error("x" * 1000)), 300)

    def test_alarm_ids(self):
        self.assertEqual(alarm_ids(["a:42:1.5", "h:x", "i:s:down:1.0", "a:7:2.0", "a:bad:1"]), [42, 7])


@needs_db
class Visibility(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: [], self.h.clock if hasattr(self.h, "clock") else (lambda: self.h.now)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.port = self.server.server_port

    def get(self, path):
        return request(self.port, "GET", path)

    def status(self):
        return self.get("/v1/notifications/status")[2]

    def fail_everything(self, n=3):
        self.h.fail = [DeliveryError("HTTP 500 " + SLACK, retry=True)] * (3 * n)

    def test_ok_when_nothing_failed(self):
        h = self.h
        h.notifier.save(settings())
        h.alarm()
        h.tick(1)
        s = self.status()
        self.assertEqual((s["status"], s["status_message"]), ("ok", ""))
        c = s["delivery"]["channels"]["aaaaaaaa"]
        self.assertEqual((c["sent"], c["failed"], c["consecutive_failures"], c["dead_letter"]), (1, 0, 0, {"count": 0, "oldest_at": None}))
        self.assertEqual((c["last_failure_at"], c["last_error"]), (None, ""))
        self.assertIsNotNone(c["last_success_at"])

    def test_dead_letter_makes_it_degraded_and_exposes_details_without_secrets(self):
        h = self.h
        h.notifier.save(two_channels())
        h.alarm()
        h.dispatcher.step()
        orig = h.sender.send

        def send(url, payload, timeout=10):
            if url == SLACK:
                raise DeliveryError(f"connection failed: {url}", retry=True)
            return orig(url, payload)
        h.sender.send = send
        h.drain_outbox()
        s = self.status()
        self.assertEqual(s["status"], "degraded")
        self.assertEqual(s["delivery"]["dead_letter"]["count"], 1)
        self.assertIn("1 notification", s["status_message"])
        a, b = s["delivery"]["channels"]["aaaaaaaa"], s["delivery"]["channels"]["bbbbbbbb"]
        self.assertEqual((a["consecutive_failures"], a["failed"], a["dead_letter"]["count"]), (1, 1, 1))
        self.assertIsNotNone(a["dead_letter"]["oldest_at"])
        self.assertIsNotNone(a["last_failure_at"])
        self.assertEqual((b["consecutive_failures"], b["dead_letter"]["count"], b["sent"]), (0, 0, 1))
        self.assertNotIn("hooks.slack.com", json.dumps(s))
        self.assertNotIn("XXXXXXXX", json.dumps(s))
        self.assertIn("connection failed", a["last_error"])
        settings_view = self.get("/v1/notifications/settings")[2]
        self.assertEqual(settings_view["delivery"]["state"], "degraded")

    def test_failing_when_every_channel_failed_and_the_heartbeat_stops(self):
        h = self.h
        beats = []
        h.dispatcher.heartbeat_fn = beats.append
        h.notifier.save({**settings(), "heartbeat_url": "https://hc.example.com/p", "heartbeat_interval_s": 30})
        h.tick(31)
        self.assertEqual(len(beats), 1)                                       # healthy: pings
        self.fail_everything()
        h.alarm()
        h.tick(1)
        self.assertEqual(self.status()["status"], "failing")
        h.dispatcher.last_status = 0.0
        h.tick(1)                                                             # the status publish notices
        self.assertTrue(h.dispatcher.all_failing)
        h.tick(31)
        h.tick(31)
        self.assertEqual(len(beats), 1)                                       # no further heartbeat while nothing can be delivered
        self.assertEqual(self.status()["status"], "failing")
        self.assertEqual(self.status()["status_message"], "no enabled destination is receiving notifications")

    def test_recovery_clears_consecutive_failures_but_keeps_the_dead_letter_until_retried(self):
        h = self.h
        h.notifier.save(settings())
        self.fail_everything(1)
        h.alarm()
        h.tick(1)
        self.assertEqual(self.status()["status"], "failing")
        h.alarm(stream="two")
        h.tick(1)                                                             # works now
        s = self.status()
        self.assertEqual(s["status"], "degraded")                             # one dead letter still waits
        self.assertEqual(s["delivery"]["channels"]["aaaaaaaa"]["consecutive_failures"], 0)
        self.assertEqual(s["delivery"]["channels"]["aaaaaaaa"]["last_error"], "")
        d = self.get("/v1/notifications/dead-letter")[2]
        self.assertEqual(d["dead_letter"]["count"], 1)
        self.assertEqual(request(self.port, "POST", f"/v1/notifications/dead-letter/{d['items'][0]['id']}/retry", {})[0], 202)
        h.drain_outbox()
        self.assertEqual(self.status()["status"], "ok")

    def test_dead_letter_list_item_retry_and_retry_all(self):
        h = self.h
        h.notifier.save(settings())
        self.fail_everything(3)
        for i in range(3):
            h.alarm(stream=f"s{i}")
            h.tick(1)
        d = self.get("/v1/notifications/dead-letter")[2]
        self.assertEqual(len(d["items"]), 3)
        it = d["items"][0]
        self.assertEqual((it["channel_id"], it["channel"], it["attempts"], it["state"]), ("aaaaaaaa", "NOC", 3, "dead"))
        self.assertEqual(it["alarm_ids"], [h.alarm_id])
        self.assertIsNotNone(it["failed_at"])
        self.assertNotIn("body", it)
        self.assertEqual(len(self.get("/v1/notifications/dead-letter?limit=2")[2]["items"]), 2)
        self.assertEqual(self.get("/v1/notifications/dead-letter?channel=zzzzzzzz")[2]["items"], [])
        self.assertEqual(self.get("/v1/notifications/dead-letter?limit=0")[0], 400)
        self.assertEqual(request(self.port, "POST", "/v1/notifications/dead-letter/999999/retry", {})[0], 409)
        self.assertEqual(request(self.port, "POST", f"/v1/notifications/dead-letter/{it['id']}/retry", {}, ctype="text/plain")[0], 400)
        s, body = request(self.port, "POST", f"/v1/notifications/dead-letter/{it['id']}/retry", {})[0::2]
        self.assertEqual((s, body), (202, {"queued": it["id"]}))
        self.assertEqual(request(self.port, "POST", f"/v1/notifications/dead-letter/{it['id']}/retry", {})[0], 409)      # already queued
        h.drain_outbox()
        self.assertEqual(len(h.sent), 1)
        s, body = request(self.port, "POST", "/v1/notifications/dead-letter/retry-all", {"channel": "zzzzzzzz"})[0::2]
        self.assertEqual(body, {"queued": 0})
        s, body = request(self.port, "POST", "/v1/notifications/dead-letter/retry-all", {})[0::2]
        self.assertEqual((s, body), (202, {"queued": 2}))
        h.drain_outbox()
        self.assertEqual(len(h.sent), 3)
        self.assertEqual(self.get("/v1/notifications/dead-letter")[2]["items"], [])
        self.assertEqual(self.status()["status"], "ok")

    def test_metrics_for_prometheus(self):
        h = self.h
        h.notifier.save(settings())
        h.alarm()
        h.tick(1)
        h.now += 120
        self.fail_everything(1)
        h.alarm(stream="x")
        h.tick(1)
        text = request(self.port, "GET", "/metrics")[2].decode()
        for needle in ("dead_letter_depth 1", 'notifications_failed_total{channel="aaaaaaaa"} 1', 'notifications_consecutive_failures{channel="aaaaaaaa"} 1',
                       "notifications_failing 1", "notifications_degraded 0"):
            self.assertIn(needle, text)
        self.assertRegex(text, r'last_success_age_seconds\{channel="aaaaaaaa"\} \d')
        self.assertRegex(text, r"dead_letter_oldest_age_seconds [0-9.e+-]+")

    def test_one_error_log_line_per_dead_letter(self):
        h = self.h
        h.notifier.save(settings())
        self.fail_everything(1)
        buf = io.StringIO()
        logmod.QUIET = False
        try:
            with contextlib.redirect_stdout(buf):
                h.alarm()
                h.tick(1)
        finally:
            logmod.QUIET = True
        lines = [json.loads(l) for l in buf.getvalue().splitlines() if '"delivery.dead_letter"' in l]
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["level"], lines[0]["channel"], lines[0]["attempts"], lines[0]["alarm_ids"]), ("error", "aaaaaaaa", 3, [h.alarm_id]))
        self.assertNotIn("hooks.slack.com", buf.getvalue())

    def test_monolith_get_shape_is_unchanged(self):
        pub = self.h.notifier.public()
        self.assertEqual(list(pub), ["settings", "revision", "load_error", "path", "default_instance", "catalog", "log", "stats", "heartbeat", "inputs_down", "dropped"])
        self.h.notifier.save(settings())
        self.fail_everything(1)
        self.h.alarm()
        self.h.tick(1)
        stats = self.h.notifier.public()["stats"]["aaaaaaaa"]
        self.assertEqual(set(stats), {"sent", "failed", "last_error", "last_error_at"})        # no consecutive_failures leaked into the legacy view

    def test_channel_without_traffic_is_not_failing_and_disabled_settings_are_ok(self):
        self.assertEqual(self.status()["status"], "ok")
        self.assertEqual(self.status()["delivery"]["channels"], {})
        self.h.notifier.save(settings())
        self.assertEqual(self.status()["delivery"]["channels"]["aaaaaaaa"]["consecutive_failures"], 0)
        self.assertEqual(self.status()["status"], "ok")


if __name__ == "__main__":
    unittest.main()
