"""Gate G1: the nine tests of the monolith's tests/test_notifications.py, ported 1:1 to the service stack (PostgreSQL state, ordered-consumer messages,
outbox senders, Secret). What changes is only the plumbing:
* `Harness.alarm` / `event` publish `si.v1.alarm.recorded` / `si.v1.health.event` envelopes instead of `Notifier.submit`;
* the settings file (mode 0600) is the Secret `si-notify-webhooks` plus a PostgreSQL row without secrets;
* the Store listener test becomes the API test (`POST /api/notifications` JSON-only guard and `/test`) over the real handler."""
from __future__ import annotations

import json
import threading
import unittest
from http.client import HTTPConnection

from notification_service.api import Context, make_handler, serve_http
from notification_service.notify_vendored import DeliveryError, render
from notification_service.service import DependencyError

from .helpers import SLACK, TEAMS, TOKEN, Harness, needs_db, settings


@needs_db
class SettingsTests(unittest.TestCase):
    def test_validation_secrets_and_storage(self):
        h = Harness()
        self.addCleanup(h.close)
        saved = h.notifier.save({"channels": [
            {"type": "teams", "name": "Teams", "url": TEAMS},
            {"type": "slack", "name": "Slack", "url": SLACK},
            {"type": "telegram", "name": "TG", "bot_token": TOKEN, "chat_id": "-1001234567890", "thread_id": "7"},
        ]})
        text = json.dumps(saved)
        for secret in ("SECRETSIG", "XXXXXXXXXXXXXXXXXXXXXXXX", TOKEN):
            self.assertNotIn(secret, text)
        # the monolith's 0600 file is the Secret here: the values are there, and nowhere in PostgreSQL
        values = set(h.webhooks.read()[0].values())
        self.assertEqual(values, {TEAMS, SLACK, TOKEN})
        dump = json.dumps(h.store.get_settings(), default=str) + json.dumps(h.store.q("SELECT * FROM deliveries"), default=str)
        for secret in ("SECRETSIG", "XXXXXXXXXXXXXXXXXXXXXXXX", TOKEN):
            self.assertNotIn(secret, dump)
        channels = saved["settings"]["channels"]
        self.assertTrue(all(c["configured"] for c in channels))
        # Blank secrets keep the stored values when the destination is edited.
        again = h.notifier.save({"channels": [{**c, "name": c["name"] + "!"} for c in channels]}, saved["revision"])
        self.assertEqual(h.notifier.settings["channels"][0]["url"], TEAMS)
        self.assertEqual(h.notifier.settings["channels"][2]["bot_token"], TOKEN)
        self.assertEqual(h.notifier.settings["channels"][2]["thread_id"], 7)
        with self.assertRaises(ValueError):
            h.notifier.save({}, saved["revision"])
        for bad in ({"type": "teams", "name": "x", "url": "https://evil.example.com/hook"},
                    {"type": "slack", "name": "x", "url": "http://hooks.slack.com/services/a"},
                    {"type": "telegram", "name": "x", "bot_token": "nope", "chat_id": "1"},
                    {"type": "telegram", "name": "x", "bot_token": TOKEN, "chat_id": "abc"}):
            with self.assertRaises(ValueError):
                h.notifier.save({"channels": [bad]}, again["revision"])
        with self.assertRaises(ValueError):
            h.notifier.save({**settings(), "rules": [{"name": "r", "channels": ["aaaaaaaa"], "alarms": True}]})
        # "reloaded" = a second replica reading the same database and Secret
        from notification_service.service import SettingsService
        other = SettingsService(h.cfg, h.store, h.webhooks)
        self.assertEqual(len(other.public()["settings"]["channels"]), 3)

    def test_rendered_payloads_are_compact_and_escaped(self):
        item = {"severity": "critical", "subject": "HBO <East>", "title": "No signal", "text": "No packets & more",
                "meta": ["P1 · NO_SIGNAL", "Oct 29 14:03:21 UTC"], "ts": 0, "link": "http://10.0.0.1/#alarms/hbo"}
        cfg = {"public_url": "http://10.0.0.1", "instance_name": "probe"}
        url, slack = render({"type": "slack", "url": SLACK}, [item], cfg)
        self.assertEqual(url, SLACK)
        attachment = slack["attachments"][0]
        self.assertEqual(attachment["color"], "#c33d32")
        self.assertIn("*🔴 HBO &lt;East&gt; — No signal*", attachment["blocks"][0]["text"]["text"])
        self.assertIn("<http://10.0.0.1/#alarms/hbo|Open in StreamInsight>", attachment["blocks"][1]["elements"][0]["text"])
        _, teams = render({"type": "teams", "url": TEAMS}, [item], cfg)
        card = teams["attachments"][0]["content"]
        self.assertEqual(teams["attachments"][0]["contentType"], "application/vnd.microsoft.card.adaptive")
        self.assertEqual(card["body"][0]["style"], "attention")
        self.assertEqual(card["actions"][0]["url"], item["link"])
        tg_url, tg = render({"type": "telegram", "bot_token": TOKEN, "chat_id": "-100", "thread_id": 3}, [item], cfg)
        self.assertTrue(tg_url.endswith("/sendMessage"))
        self.assertIn("<b>🔴 HBO &lt;East&gt; — No signal</b>", tg["text"])
        self.assertEqual((tg["parse_mode"], tg["message_thread_id"]), ("HTML", 3))
        many = [{**item, "subject": f"in{i}"} for i in range(11)]
        _, group = render({"type": "slack", "url": SLACK}, many, cfg)
        body = group["attachments"][0]["blocks"][0]["text"]["text"]
        self.assertIn("11 notifications · 11 sources", body)
        self.assertIn("+3 more", body)


@needs_db
class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_priority_type_and_input_filters(self):
        h = self.h
        h.notifier.save(settings(codes=["BITRATE"], inputs=["hbo"]))
        for args in ({}, {"priority": 2, "code": "PTS_error"}, {"priority": 3, "code": "BITRATE", "message": "Bitrate low"}, {"stream": "sports1"}):
            h.alarm(**args)
            h.tick(1)
        texts = h.texts()
        self.assertEqual(len(texts), 2)
        self.assertIn("Packets missing or out of order", texts[0])
        self.assertIn("Data rate out of range", texts[1])

    def test_repeats_are_suppressed_with_one_summary(self):
        h = self.h
        h.notifier.save(settings(repeat_window_s=300))
        for _ in range(5):
            h.alarm()
            h.tick(10)
        self.assertEqual(len(h.sent), 1)
        h.tick(300)
        self.assertEqual(len(h.sent), 2)
        self.assertIn("Packets missing or out of order repeated 4× in 5 min", h.texts()[1])
        h.tick(400)
        self.assertEqual(len(h.sent), 2)
        h.notifier.save(settings(repeat_window_s=300, repeat_digest=False), h.notifier.revision)
        h.tick(400)
        for _ in range(3):
            h.alarm(code="PAT_error")
        h.tick(400)
        self.assertEqual(len(h.sent), 3)

    def test_bursts_are_grouped_and_rate_limited(self):
        h = self.h
        h.notifier.save({**settings(), "group_window_s": 5, "max_per_minute": 1})
        for stream in ("a", "b", "c"):
            h.alarm(stream=stream)
        h.tick(1)
        self.assertEqual(h.sent, [])
        h.tick(5)
        self.assertEqual(len(h.sent), 1)
        self.assertIn("3 notifications · 3 sources", h.texts()[0])
        h.alarm(stream="d")
        h.tick(6)
        h.alarm(stream="e")
        h.tick(6)
        self.assertEqual(len(h.sent), 1)
        h.tick(60)
        self.assertEqual(len(h.sent), 2)
        self.assertIn("2 notifications", h.texts()[1])

    def test_input_down_and_restored(self):
        stream = {"id": "hbo", "name": "HBO East", "enabled": True, "status": "running", "last_packet_at": None}
        h = Harness(streams=[stream])
        self.addCleanup(h.close)
        h.notifier.save(settings(input_state=True, resolved=True))
        h.now += 40
        stream["last_packet_at"] = h.now
        h.tick()
        h.alarm(code="NO_SIGNAL", message="No input packets")
        h.tick(12)
        h.tick(2)
        self.assertEqual(len(h.sent), 1)
        self.assertIn("HBO East — Input down", h.texts()[0])
        self.assertIn("No packets for 12 s", h.texts()[0])
        stream["last_packet_at"] = h.now + 30
        for _ in range(5):
            h.now += 2
            stream["last_packet_at"] = h.now
            h.tick()
        self.assertEqual(len(h.sent), 2)
        self.assertIn("HBO East — Input restored", h.texts()[1])
        stream.update(enabled=False, status="disabled")
        h.tick(60)
        self.assertEqual(len(h.sent), 2)

    def test_health_severity_and_recovery(self):
        h = self.h
        h.notifier.save(settings(alarms=False, priorities=[], health=True, health_min_severity="warning"))
        h.event("info", "SERVICE_START", "started")
        h.event("info", "HIGH_CPU_OK", "Recovered")
        h.event("warning", "DISK_LOW", "Captures volume: 8% free")
        h.tick()
        h.event("info", "DISK_LOW_OK", "Recovered: 13% free")
        h.tick()
        texts = h.texts()
        self.assertEqual(len(texts), 2)
        self.assertIn("Disk space low", texts[0])
        self.assertIn("Disk space low — recovered", texts[1])

    def test_retry_failure_log_redacts_token_and_disabled_sends_nothing(self):
        h = Harness(fail=[DeliveryError("HTTP 500", retry=True)])
        self.addCleanup(h.close)
        h.notifier.save(settings())
        h.alarm()
        h.tick()
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(h.notifier.log[-1]["attempts"], 2)
        h.notifier.save({**settings(), "channels": [{"id": "aaaaaaaa", "type": "telegram", "name": "TG", "bot_token": TOKEN, "chat_id": "-100"}]},
                        h.notifier.revision)
        h.fail = [DeliveryError(f"bad {TOKEN}", retry=False)]
        h.alarm(code="PAT_error")
        h.tick()
        self.assertEqual(h.notifier.log[-1]["status"], "failed")
        self.assertNotIn(TOKEN, json.dumps(h.notifier.public()))
        h.notifier.save({**h.notifier.public()["settings"], "enabled": False}, h.notifier.revision)
        h.alarm(code="PMT_error")
        h.tick()
        self.assertEqual(len(h.sent), 1)


@needs_db
class IntegrationTests(unittest.TestCase):
    def test_alarm_message_and_json_only_api(self):
        h = Harness()
        self.addCleanup(h.close)
        h.notifier.save(settings())
        h.alarm()
        h.tick()
        self.assertEqual(len(h.sent), 1)
        server = serve_http(0, Context(h.svc, h.store, h.metrics, lambda: []))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            conn.request("GET", "/api/notifications")
            body = conn.getresponse().read().decode()
            self.assertNotIn("XXXXXXXXXXXXXXXXXXXXXXXX", body)
            data = json.loads(body)
            conn.request("POST", "/api/notifications", json.dumps({"settings": data["settings"]}), {"Content-Type": "text/plain"})
            response = conn.getresponse()
            self.assertEqual(response.status, 400)
            self.assertEqual(json.loads(response.read()), {"error": "send settings as application/json"})
            conn.request("POST", "/api/notifications/test", json.dumps({"channel": {"id": "aaaaaaaa", "type": "slack", "name": "NOC"}}),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200, response.read())
            self.assertEqual(len(h.sent), 2)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
