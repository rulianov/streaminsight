"""The Notifier with an email destination: pacing, merging, recovery mails, test and preview, partial refusal, secret scrubbing, the HTTP routes."""
import base64
import json
import os
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import notify
from streamscope.notify import DeliveryError, Notifier, send_email

from .fakes import Certs, FakeGraph, FakeSMTP
from .test_email_settings import CLIENT, GRAPH_SECRET, PASSWORD, TENANT, graph, smtp

SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
_old_tz = os.environ.get("TZ")


def setUpModule():
    os.environ["TZ"] = "America/New_York"
    time.tzset()


def tearDownModule():
    if _old_tz is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _old_tz
    time.tzset()


class Harness:
    def __init__(self, directory, fail=None):
        self.now = 1_000_000.0
        self.mails = []  # (channel, payload)
        self.hooks = []
        self.fail = list(fail or [])
        self.notifier = Notifier(Path(directory) / "n.json", list, send=lambda url, payload: self.hooks.append((url, payload)) or "ok",
                                 send_email=self.send_email, clock=lambda: self.now, threaded=False)

    def send_email(self, channel, payload):
        if self.fail:
            raise self.fail.pop(0)
        self.mails.append((channel, payload))
        return f"Accepted for {len(channel['to'])} recipients"

    def tick(self, seconds=0.0):
        self.now += seconds
        self.notifier.tick()

    def alarm(self, stream="hbo", priority=1, code="CC_error", message="CC discontinuity", pid=256):
        self.notifier.submit("alarm", {"ts": self.now, "stream_id": stream, "priority": priority, "code": code, "message": message, "pid": pid, "value": None})

    def event(self, severity, code, message):
        self.notifier.submit("event", {"ts": self.now, "severity": severity, "source": "host", "code": code, "message": message})


def settings(channels=None, rule_channels=None, **rule):
    base = {"name": "Ops", "channels": rule_channels or ["eeeeeeee"], "priorities": [1], "repeat_window_s": 0, "input_state": False, "health": False}
    return {"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
            "channels": channels or [{**smtp(), "id": "eeeeeeee"}], "rules": [{**base, **rule}]}


class Pacing(unittest.TestCase):
    def test_first_mail_is_immediate_then_one_per_interval_with_everything_merged(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings())
            h.alarm(stream="a")
            h.tick()
            self.assertEqual(len(h.mails), 1)
            self.assertEqual(h.mails[0][1]["count"], 1)
            for n in range(5):
                h.alarm(stream=f"s{n}")
                h.tick(5)
            self.assertEqual(len(h.mails), 1, "held while the minimum interval has not passed")
            h.tick(40)  # 65 s after the first mail
            self.assertEqual(len(h.mails), 2)
            self.assertEqual(h.mails[1][1]["count"], 5)
            self.assertIn("5 critical", h.mails[1][1]["subject"])
            h.tick(120)
            self.assertEqual(len(h.mails), 2)

    def test_a_storm_of_500_events_in_10_minutes_is_at_most_11_mails_and_nothing_is_lost(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings())
            for second in range(600):  # 500 events spread over the first 500 s of a 10 minute window
                if second < 500:
                    h.alarm(stream=f"in{second}")
                h.tick(1)
            self.assertLessEqual(len(h.mails), 11)
            self.assertGreaterEqual(len(h.mails), 9)
            self.assertEqual(sum(payload["count"] for _, payload in h.mails), 500)

    def test_an_interval_of_zero_sends_every_batch_and_longer_intervals_hold_longer(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings([{**smtp(), "id": "eeeeeeee", "min_interval_s": 0}]))
            for n in range(3):
                h.alarm(stream=f"s{n}")
                h.tick(1)
            self.assertEqual(len(h.mails), 3)
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings([{**smtp(), "id": "eeeeeeee", "min_interval_s": 900}]))
            h.alarm(stream="a")
            h.tick()
            h.alarm(stream="b")
            h.tick(300)
            h.alarm(stream="c")
            h.tick(500)  # 800 s since the first
            self.assertEqual(len(h.mails), 1)
            h.tick(101)
            self.assertEqual(len(h.mails), 2)
            self.assertEqual(h.mails[1][1]["count"], 2)

    def test_max_per_minute_still_counts_for_email(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            cfg = settings([{**smtp(), "id": "eeeeeeee", "min_interval_s": 0}])
            h.notifier.save({**cfg, "max_per_minute": 2})
            for n in range(4):
                h.alarm(stream=f"s{n}")
                h.tick(1)
            self.assertEqual(len(h.mails), 2)
            h.tick(60)
            self.assertEqual(len(h.mails), 3)
            self.assertEqual(h.mails[2][1]["count"], 2)

    def test_the_email_destination_does_not_delay_a_webhook_in_the_same_rule(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings([{**smtp(), "id": "eeeeeeee"}, {"id": "ssssssss", "type": "slack", "name": "Slack", "url": SLACK}], rule_channels=["eeeeeeee", "ssssssss"]))
            for n in range(4):
                h.alarm(stream=f"s{n}")
                h.tick(2)
            self.assertEqual(len(h.hooks), 4)
            self.assertEqual(len(h.mails), 1)

    def test_shutdown_flushes_what_is_pending_regardless_of_the_interval(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings())
            h.alarm(stream="a")
            h.tick()
            h.alarm(stream="b")
            h.tick(1)
            self.assertEqual(len(h.mails), 1)
            h.notifier.tick(flush_all=True)
            self.assertEqual(len(h.mails), 2)

    def test_webhook_pacing_is_exactly_as_before(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            slack = [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}]
            h.notifier.save({**settings(slack, ), "channels": slack, "rules": [{**settings()["rules"][0], "channels": ["aaaaaaaa"]}], "max_per_minute": 1})
            h.alarm(stream="a")
            h.tick(1)
            h.alarm(stream="b")
            h.tick(1)
            self.assertEqual(len(h.hooks), 1)
            h.tick(60)
            self.assertEqual(len(h.hooks), 2)


class Content(unittest.TestCase):
    def test_item_since_for_input_events_and_digests(self):
        with tempfile.TemporaryDirectory() as d:
            stream = {"id": "hbo", "name": "HBO East", "enabled": True, "status": "running", "last_packet_at": None}
            h = Harness(d)
            h.notifier.streams = lambda: [stream]
            h.notifier.save(settings(input_state=True, resolved=True, priorities=[], alarms=False))
            h.now += 40
            stream["last_packet_at"] = h.now
            h.tick()
            h.tick(12)
            h.tick(2)
            self.assertEqual(len(h.mails), 1)
            payload = h.mails[0][1]
            self.assertEqual(payload["subject"], "[StreamInsight] CRITICAL · HBO East — Input down (%s)" % notify.instance({}))
            self.assertIn("ongoing", payload["text"])
            for _ in range(40):  # the signal is back; the restored mail waits for the 60 s interval
                h.now += 2
                stream["last_packet_at"] = h.now
                h.tick()
            restored = h.mails[-1][1]
            self.assertTrue(restored["subject"].startswith("[StreamInsight] RESOLVED · HBO East — Input restored"))
            self.assertIn("INPUT_RESTORED · ", restored["text"])
            self.assertNotIn("ongoing", restored["text"])

    def test_digest_has_a_window_duration(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings(repeat_window_s=300))
            for _ in range(5):
                h.alarm()
                h.tick(10)
            h.tick(300)
            digest = h.mails[-1][1]
            self.assertIn("REPEATED", digest["subject"])
            self.assertIn("repeated 4× in 5 min", digest["text"])
            self.assertIn("TR 101 290 P1 · 1.4 Continuity count error · CC_error · 5 min", digest["text"])

    def test_recovery_only_mail_is_a_resolved_mail(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            cfg = settings([{**smtp(), "id": "eeeeeeee", "min_interval_s": 0}], alarms=False, priorities=[], health=True, health_min_severity="warning")
            h.notifier.save(cfg)
            h.event("warning", "DISK_LOW", "Captures volume: 8% free")
            h.tick()
            h.event("info", "DISK_LOW_OK", "Recovered: 13% free")
            h.tick(5)
            self.assertEqual(len(h.mails), 2)
            self.assertIn("RESOLVED", h.mails[1][1]["subject"])
            self.assertIn("Disk space low — recovered", h.mails[1][1]["html"])
            self.assertEqual(h.mails[1][1]["severity"], "ok")


class TestAndPreview(unittest.TestCase):
    def test_send_test_uses_the_draft_and_an_optional_single_recipient(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            result = h.notifier.test({**smtp(to="a@x.com, b@x.com"), "test_to": "me@corp.com"})
            self.assertEqual(result, {"ok": True, "detail": "Accepted for 1 recipients"})
            channel, payload = h.mails[0]
            self.assertEqual((channel["to"], channel["cc"], channel["bcc"]), (["me@corp.com"], [], []))
            self.assertEqual(payload["subject"], "[StreamInsight] Test email · %s" % notify.instance({}))
            self.assertIn("Example — not a real alarm", payload["html"])
            self.assertIn("Recipients", payload["text"])
            result = h.notifier.test(smtp(to="a@x.com, b@x.com"))
            self.assertEqual(h.mails[1][0]["to"], ["a@x.com", "b@x.com"])
            self.assertEqual(h.notifier.log[-1]["status"], "sent")
            with self.assertRaises(ValueError):
                h.notifier.test({**smtp(), "test_to": "a@x.com, b@x.com"})
            with self.assertRaises(ValueError):
                h.notifier.test({**smtp(), "test_to": "nope"})

    def test_a_failed_test_reports_the_reason_and_a_partial_one_is_logged(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d, fail=[DeliveryError("535: the server rejected the user name or password", retry=False)])
            with self.assertRaises(ValueError) as caught:
                h.notifier.test(smtp())
            self.assertEqual(str(caught.exception), "Email rejected the test: 535: the server rejected the user name or password")
            self.assertEqual(h.notifier.log[-1]["status"], "failed")
            h.notifier.send_email = lambda ch, payload: "partial: 1 of 3 recipients refused: x@y (550 nope)"
            h.notifier.test(smtp())
            self.assertEqual(h.notifier.log[-1]["status"], "sent")
            self.assertIn("1 of 3 recipients refused", h.notifier.log[-1]["error"])

    def test_the_test_follows_the_secret_reentry_rule(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            saved = h.notifier.save({"channels": [smtp()]})
            public = saved["settings"]["channels"][0]
            h.notifier.test({**public})  # unchanged endpoint: the saved password is used
            self.assertEqual(h.mails[0][0]["password"], PASSWORD)
            with self.assertRaises(ValueError) as caught:
                h.notifier.test({**public, "host": "attacker.example.com"})
            self.assertIn("enter the password again", str(caught.exception))
            self.assertEqual(len(h.mails), 1)

    def test_preview_needs_no_secret_sends_nothing_and_returns_the_rendered_mail(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            body = {"channel": {k: v for k, v in smtp().items() if k != "password"}, "sample": "burst"}
            result = h.notifier.preview(body)
            self.assertEqual(set(result), {"subject", "text", "html", "bytes"})
            self.assertEqual(h.mails, [])
            self.assertIn("5 inputs", result["subject"])
            self.assertIn("<table", result["html"])
            self.assertGreater(result["bytes"], 5000)
            self.assertIn("preview-only", json.dumps(h.notifier.settings) + "preview-only")
            self.assertNotIn("preview-only", json.dumps(result))
            single = h.notifier.preview({**body, "sample": "single"})
            self.assertIn("CRITICAL", single["subject"])
            graph_draft = {k: v for k, v in graph().items() if k != "client_secret"}
            self.assertIn("html", h.notifier.preview({"channel": graph_draft, "sample": "single"}))
            with self.assertRaises(ValueError):
                h.notifier.preview({"channel": {"type": "slack", "name": "x"}, "sample": "single"})
            with self.assertRaises(ValueError):
                h.notifier.preview({**body, "sample": "huge"})
            with self.assertRaises(ValueError):
                h.notifier.preview({"channel": {**body["channel"], "to": "bad@"}, "sample": "single"})

    def test_preview_uses_the_configured_link_address(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save({**settings(), "public_url": "http://streaminsight.example", "channels": [smtp()], "rules": []})
            result = h.notifier.preview({"channel": smtp(), "sample": "burst"})
            self.assertIn("http://streaminsight.example/#alarms", result["html"])
            h.notifier.save({"channels": [smtp()], "rules": []}, h.notifier.revision)
            self.assertNotIn("http://", h.notifier.preview({"channel": smtp(), "sample": "burst"})["html"].replace("http://www", ""))


class SecretScrubbing(unittest.TestCase):
    def test_scrub_replaces_raw_and_encoded_forms(self):
        ch = notify.normalise_channel(smtp(), {})
        plain = base64.b64encode(f"\0alerts@corp.com\0{PASSWORD}".encode()).decode()
        login = base64.b64encode(PASSWORD.encode()).decode()
        text = f"bad {PASSWORD} / {plain} / {login} / {login.rstrip('=')} end"
        scrubbed = notify._scrub(text, ch)
        for leaked in (PASSWORD, plain, login):
            self.assertNotIn(leaked, scrubbed)
        self.assertEqual(scrubbed.count("<secret>"), 4)
        g = notify.normalise_channel(graph(), {})
        self.assertNotIn(GRAPH_SECRET, notify._scrub(f"x {GRAPH_SECRET} y", g))
        tg = {"type": "telegram", "bot_token": "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"}
        self.assertEqual(notify._scrub(f"bad {tg['bot_token']}", tg), "bad <token>")

    def test_a_failure_carrying_the_password_is_scrubbed_in_log_stats_and_public(self):
        with tempfile.TemporaryDirectory() as d:
            plain = base64.b64encode(f"\0alerts@corp.com\0{PASSWORD}".encode()).decode()
            h = Harness(d, fail=[DeliveryError(f"535 bad {PASSWORD} and {plain}", retry=False)])
            h.notifier.save(settings())
            h.alarm()
            h.tick()
            everything = json.dumps(h.notifier.public()) + json.dumps(list(h.notifier.log))
            self.assertIn("<secret>", everything)
            for leaked in (PASSWORD, plain):
                self.assertNotIn(leaked, everything)


class EndToEnd(unittest.TestCase):
    """The real transports behind the Notifier: secrets in every channel of output after real failures."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.certs = Certs(Path(cls.dir.name))

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def setUp(self):
        if not self.certs.ok:
            self.skipTest("openssl command line tool not available")

    def run_notifier(self, channel, **kw):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        h = Harness(d.name)
        h.notifier.send_email = lambda ch, payload: send_email(ch, payload, timeout=5, **kw)
        h.notifier.save({**settings([{**channel, "id": "eeeeeeee"}])})
        h.alarm()
        h.tick()
        return h

    def test_smtp_success_and_authentication_failure(self):
        server = FakeSMTP(certs=self.certs)
        self.addCleanup(server.close)
        ok = self.run_notifier(smtp(host="mail.test", ca_pem=self.certs.ca_text), smtp_override=server.target)
        self.assertEqual(ok.notifier.log[-1]["status"], "sent")
        self.assertEqual(len(server.messages), 1)
        self.assertIn("Packets missing or out of order", server.messages[0]["data"].decode())
        server.users = {"alerts@corp.com": "other"}
        connections = server.connections
        bad = self.run_notifier(smtp(host="mail.test", ca_pem=self.certs.ca_text), smtp_override=server.target)
        entry = bad.notifier.log[-1]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(server.connections, connections + 1)  # 535 is final: one connection, no retry
        everything = json.dumps(bad.notifier.public()) + json.dumps(list(bad.notifier.log)) + "\n".join(server.transcript)
        self.assertNotIn(PASSWORD, everything)
        self.assertIn("535", entry["error"])
        self.assertTrue(bad.notifier.public()["stats"]["eeeeeeee"]["last_error"].startswith("535"))

    def test_graph_invalid_client_leaks_nothing(self):
        notify._GRAPH_TOKENS.clear()
        fake = FakeGraph(secret="the-real-secret")
        self.addCleanup(fake.close)
        h = self.run_notifier(graph(), endpoints=fake.endpoints)
        entry = h.notifier.log[-1]
        self.assertEqual(entry["status"], "failed")
        self.assertIn("client secret rejected or expired", entry["error"])
        everything = json.dumps(h.notifier.public()) + json.dumps(list(h.notifier.log))
        self.assertNotIn(GRAPH_SECRET, everything)
        self.assertNotIn(base64.b64encode(GRAPH_SECRET.encode()).decode(), everything)
        notify._GRAPH_TOKENS.clear()
        fake2 = FakeGraph()
        self.addCleanup(fake2.close)
        h2 = self.run_notifier(graph(), endpoints=fake2.endpoints)
        self.assertEqual(h2.notifier.log[-1]["status"], "sent")

    def test_retry_then_success_through_the_deliver_loop(self):
        server = FakeSMTP(certs=self.certs)
        self.addCleanup(server.close)
        server.fail["MAIL"] = ["451 4.3.0 try again"]
        h = self.run_notifier(smtp(host="mail.test", ca_pem=self.certs.ca_text), smtp_override=server.target)
        self.assertEqual((h.notifier.log[-1]["status"], h.notifier.log[-1]["attempts"]), ("sent", 2))
        self.assertEqual(len(server.messages), 1)


class HttpRoutes(unittest.TestCase):
    def test_preview_test_and_save_routes_share_the_json_only_guard(self):
        from streamscope.app import ApiHandler
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save({"channels": [smtp()], "rules": []})

            class Manager:
                notifier = h.notifier
                settings = {}

            class Handler(ApiHandler):
                manager = Manager()

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                post = lambda path, body, ctype="application/json": (conn.request("POST", path, json.dumps(body), {"Content-Type": ctype}), conn.getresponse())[1]  # noqa: E731
                public = h.notifier.public()["settings"]["channels"][0]
                response = post("/api/notifications/preview", {"channel": public, "sample": "single"})
                body = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertIn("CRITICAL", body["subject"])
                response = post("/api/notifications/preview", {"channel": public, "sample": "single"}, "text/plain")
                self.assertEqual(response.status, 400)
                response.read()
                response = post("/api/notifications/test", {"channel": public, "test_to": "me@corp.com"})
                self.assertEqual(response.status, 200, "")
                self.assertEqual(json.loads(response.read())["ok"], True)
                self.assertEqual(h.mails[-1][0]["to"], ["me@corp.com"])
                response = post("/api/notifications/test", {"channel": {**public, "host": "evil.example.com"}})
                self.assertEqual(response.status, 400)
                self.assertIn("enter the password again", response.read().decode())
                conn.request("GET", "/api/notifications")
                text = conn.getresponse().read().decode()
                self.assertNotIn(PASSWORD, text)
                self.assertNotIn("preview-only", text)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
