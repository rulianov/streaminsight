import json
import stat
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope.notify import DeliveryError, Notifier, render
from streamscope.store import Store

TEAMS = "https://prod-12.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?sig=SECRETSIG"
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"


class Harness:
    def __init__(self, directory, streams=None, fail=None):
        self.now = 1_000_000.0
        self.sent = []
        self.fail = list(fail or [])
        self.streams = streams if streams is not None else []
        self.notifier = Notifier(Path(directory) / "n.json", lambda: self.streams,
                                 send=self.send, clock=lambda: self.now, threaded=False)

    def send(self, url, payload):
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append((url, payload))
        return "ok"

    def tick(self, seconds=0.0):
        self.now += seconds
        self.notifier.tick()

    def alarm(self, stream="hbo", priority=1, code="CC_ERROR", message="CC discontinuity", pid=256):
        self.notifier.submit("alarm", {"ts": self.now, "stream_id": stream, "priority": priority, "code": code,
                                       "message": message, "pid": pid, "value": None})

    def texts(self):
        return [p["attachments"][0]["blocks"][0]["text"]["text"] for _, p in self.sent]


def settings(**rule):
    base = {"name": "Ops", "channels": ["aaaaaaaa"], "priorities": [1], "repeat_window_s": 0,
            "input_state": False, "health": False}
    return {"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
            "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
            "rules": [{**base, **rule}]}


class SettingsTests(unittest.TestCase):
    def test_validation_secrets_and_file_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            saved = h.notifier.save({"channels": [
                {"type": "teams", "name": "Teams", "url": TEAMS},
                {"type": "slack", "name": "Slack", "url": SLACK},
                {"type": "telegram", "name": "TG", "bot_token": TOKEN, "chat_id": "-1001234567890", "thread_id": "7"},
            ]})
            text = json.dumps(saved)
            for secret in ("SECRETSIG", "XXXXXXXXXXXXXXXXXXXXXXXX", TOKEN):
                self.assertNotIn(secret, text)
            self.assertEqual(stat.S_IMODE((Path(d) / "n.json").stat().st_mode), 0o600)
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
            reloaded = Notifier(Path(d) / "n.json", list, threaded=False)
            self.assertEqual(len(reloaded.settings["channels"]), 3)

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


class RoutingTests(unittest.TestCase):
    def test_priority_type_and_input_filters(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings(codes=["BITRATE"], inputs=["hbo"]))
            for args in ({}, {"priority": 2, "code": "PTS_ERROR"}, {"priority": 3, "code": "BITRATE", "message": "Bitrate low"}, {"stream": "sports1"}):
                h.alarm(**args)
                h.tick(1)
            texts = h.texts()
            self.assertEqual(len(texts), 2)
            self.assertIn("Packets missing or out of order", texts[0])
            self.assertIn("Data rate out of range", texts[1])

    def test_repeats_are_suppressed_with_one_summary(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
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
                h.alarm(code="PAT_ERROR")
            h.tick(400)
            self.assertEqual(len(h.sent), 3)

    def test_bursts_are_grouped_and_rate_limited(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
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
        with tempfile.TemporaryDirectory() as d:
            stream = {"id": "hbo", "name": "HBO East", "enabled": True, "status": "running", "last_packet_at": None}
            h = Harness(d, [stream])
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
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings(alarms=False, priorities=[], health=True, health_min_severity="warning"))
            event = lambda sev, code, msg: h.notifier.submit("event", {"ts": h.now, "severity": sev, "source": "disk", "code": code, "message": msg})  # noqa: E731
            event("info", "SERVICE_START", "started")
            event("info", "HIGH_CPU_OK", "Recovered")
            event("warning", "DISK_LOW", "Captures volume: 8% free")
            h.tick()
            event("info", "DISK_LOW_OK", "Recovered: 13% free")
            h.tick()
            texts = h.texts()
            self.assertEqual(len(texts), 2)
            self.assertIn("Disk space low", texts[0])
            self.assertIn("Disk space low — recovered", texts[1])

    def test_retry_failure_log_redacts_token_and_disabled_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d, fail=[DeliveryError("HTTP 500", retry=True)])
            h.notifier.save(settings())
            h.alarm()
            h.tick()
            self.assertEqual(len(h.sent), 1)
            self.assertEqual(h.notifier.log[-1]["attempts"], 2)
            h.notifier.save({**settings(), "channels": [{"id": "aaaaaaaa", "type": "telegram", "name": "TG",
                                                          "bot_token": TOKEN, "chat_id": "-100"}]}, h.notifier.revision)
            h.fail = [DeliveryError(f"bad {TOKEN}", retry=False)]
            h.alarm(code="PAT_ERROR")
            h.tick()
            self.assertEqual(h.notifier.log[-1]["status"], "failed")
            self.assertNotIn(TOKEN, json.dumps(h.notifier.public()))
            h.notifier.save({**h.notifier.public()["settings"], "enabled": False}, h.notifier.revision)
            h.alarm(code="PMT_ERROR")
            h.tick()
            self.assertEqual(len(h.sent), 1)


class IntegrationTests(unittest.TestCase):
    def test_store_listener_and_json_only_api(self):
        from streamscope.app import ApiHandler
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings())
            store = Store(Path(d) / "s.db")
            store.listeners.append(h.notifier.submit)
            store.alarm("hbo", 1, "CC_ERROR", "CC", pid=256)
            h.tick()
            self.assertEqual(len(h.sent), 1)

            class Manager:
                notifier = h.notifier
                settings = {}

            class Handler(ApiHandler):
                manager = Manager()

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.request("GET", "/api/notifications")
                body = conn.getresponse().read().decode()
                self.assertNotIn("XXXXXXXXXXXXXXXXXXXXXXXX", body)
                data = json.loads(body)
                conn.request("POST", "/api/notifications", json.dumps({"settings": data["settings"]}),
                             {"Content-Type": "text/plain"})
                response = conn.getresponse()
                self.assertEqual(response.status, 400)
                response.read()
                conn.request("POST", "/api/notifications/test", json.dumps({"channel": {"id": "aaaaaaaa", "type": "slack", "name": "NOC"}}),
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, 200, response.read())
                self.assertEqual(len(h.sent), 2)
            finally:
                server.shutdown()
                server.server_close()
                store.db.close()


class EmailDestinationTests(unittest.TestCase):
    EMAIL = {"type": "email", "name": "NOC email", "host": "smtp.example.com", "username": "alerts@example.com",
             "password": "pw-from-the-test", "to": "ops@example.com"}

    def test_saved_redacted_routed_and_sent_through_the_email_transport(self):
        with tempfile.TemporaryDirectory() as d:
            mails = []
            notifier = Notifier(Path(d) / "n.json", list, send=lambda url, payload: "ok",
                                send_email=lambda channel, payload: mails.append((channel, payload)) or "ok",
                                clock=lambda: 1_000_000.0, threaded=False)
            saved = notifier.save({**settings(), "channels": [{**self.EMAIL, "id": "aaaaaaaa"}]})
            channel = saved["settings"]["channels"][0]
            self.assertNotIn("pw-from-the-test", json.dumps(saved))
            self.assertEqual((channel["type"], channel["transport"], channel["port"], channel["hint"], channel["configured"]), ("email", "smtp", 587, "", True))
            self.assertEqual(stat.S_IMODE((Path(d) / "n.json").stat().st_mode), 0o600)
            notifier.submit("alarm", {"ts": 1_000_000.0, "stream_id": "hbo", "priority": 1, "code": "CC_ERROR", "message": "CC", "pid": 256, "value": None})
            notifier.tick()
            self.assertEqual(len(mails), 1)
            self.assertEqual(mails[0][0]["password"], "pw-from-the-test")
            self.assertIn("Packets missing or out of order", mails[0][1]["text"])


if __name__ == "__main__":
    unittest.main()
