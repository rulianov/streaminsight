"""Cycle 17: the REAL vendored transports (smtplib, Graph over urllib) behind the service sender, against two local fakes through the test-mode redirects
(NT_TEST_SMTP_REDIRECT, NT_TEST_GRAPH_REDIRECT), plus the configuration guards. TLS, STARTTLS and certificate behaviour of the same vendored code is covered by the
monolith's tests/cycle17/test_email_transport.py (byte-identical functions, tests/test_vendored.py)."""
from __future__ import annotations

import base64
import email
import unittest
from email import policy

from notification_service import notify_vendored
from notification_service.config import Config
from notification_service.sender import email_kwargs

from .helpers import GRAPH_SECRET, MAIL, PASSWORD, Harness, email_settings, graph_channel, make_cfg, needs_db, smtp_channel
from .mailfakes import FakeGraph, FakeSMTP


def parse(raw: str):
    return email.message_from_string(raw, policy=policy.default)


class ConfigGuards(unittest.TestCase):
    BASE = {"NT_DB_URL": "postgresql://x@127.0.0.1/x"}

    def test_defaults(self):
        cfg = Config.from_env(self.BASE)
        self.assertEqual((cfg.smtp_timeout_s, cfg.test_smtp_redirect, cfg.test_graph_redirect, cfg.agent_version), (10.0, "", "", "0.15.0"))
        self.assertEqual(email_kwargs(cfg), {"timeout": 10.0})

    def test_redirects_are_refused_outside_test_mode(self):
        for env in ({"NT_TEST_SMTP_REDIRECT": "mock:1025"}, {"NT_TEST_GRAPH_REDIRECT": "http://mock:8080"}):
            with self.subTest(env), self.assertRaises(ValueError) as cm:
                Config.from_env({**self.BASE, **env})
            self.assertIn("NT_TEST_MODE", str(cm.exception))

    def test_redirects_in_test_mode(self):
        cfg = Config.from_env({**self.BASE, "NT_TEST_MODE": "true", "NT_TEST_SMTP_REDIRECT": "mailpit.ns.svc:1025", "NT_TEST_GRAPH_REDIRECT": "http://mock-graph:8080/",
                               "NT_SMTP_TIMEOUT_S": "7"})
        self.assertEqual(email_kwargs(cfg), {"timeout": 7.0, "smtp_override": ("mailpit.ns.svc", 1025),
                                             "endpoints": {"login": "http://mock-graph:8080", "api": "http://mock-graph:8080/v1.0"}})

    def test_malformed_values_are_refused(self):
        for env in ({"NT_TEST_SMTP_REDIRECT": "no-port"}, {"NT_TEST_GRAPH_REDIRECT": "ftp://x"}, {"NT_SMTP_TIMEOUT_S": "0"}, {"NT_SMTP_TIMEOUT_S": "600"}):
            with self.subTest(env), self.assertRaises(ValueError):
                Config.from_env({**self.BASE, "NT_TEST_MODE": "true", **env})


@needs_db
class RealSmtp(unittest.TestCase):
    def setUp(self):
        self.smtp = FakeSMTP()
        self.addCleanup(self.smtp.close)
        host, port = self.smtp.hostport
        self.h = Harness(NT_TEST_MODE="true", NT_TEST_SMTP_REDIRECT=f"{host}:{port}")
        self.addCleanup(self.h.close)
        self.h.sender.send_email = notify_vendored.send_email
        self.h.svc.send_email = notify_vendored.send_email
        self.relay = smtp_channel(auth="none", security="none", port=25, username="", password="", host="relay.corp.example", from_addr="si@corp.example",
                                  cc=["boss@corp.example"], bcc=["audit@corp.example"])
        self.h.notifier.save(email_settings(self.relay))

    def test_alarm_reaches_the_smtp_server_with_all_recipients(self):
        h = self.h
        h.alarm(stream="hbo", message="CC discontinuity")
        h.tick(1)
        self.assertEqual(len(self.smtp.messages), 1)
        msg = self.smtp.messages[0]
        self.assertEqual(msg["from"], "si@corp.example")
        self.assertEqual(sorted(msg["rcpts"]), ["audit@corp.example", "boss@corp.example", "noc@corp.example", "oncall@corp.example"])
        mail = parse(msg["data"])
        self.assertIn("[StreamInsight]", mail["Subject"])
        self.assertIn("critical", mail["X-StreamInsight-Severity"].lower())
        self.assertNotIn("audit@corp.example", msg["data"].split("\n\n", 1)[0])                    # Bcc is envelope only
        self.assertIsNotNone(mail.get_body(("html",)))
        self.assertEqual(self.h.store.q("SELECT state FROM deliveries")[0][0], "sent")

    def test_partially_refused_recipients_are_sent_with_a_note_and_a_metric(self):
        h = self.h
        self.smtp.rcpt_refuse["oncall@corp.example"] = "550 5.1.1 no such user"
        h.alarm()
        h.tick(1)
        state, _attempts, note = h.store.q("SELECT state, attempts, last_error FROM deliveries")[0]
        self.assertEqual(state, "sent")
        self.assertTrue(note.startswith("partial: 1 of 4 recipients refused"), note)
        self.assertEqual(h.metrics.get("notify_email_recipients_refused_total", channel=MAIL), 1)
        self.assertEqual(len(self.smtp.messages), 1)

    def test_all_refused_fails_without_retry(self):
        h = self.h
        for r in ("noc@corp.example", "oncall@corp.example", "boss@corp.example", "audit@corp.example"):
            self.smtp.rcpt_refuse[r] = "550 5.1.1 no such user"
        h.alarm()
        h.tick(1)
        state, attempts, error = h.store.q("SELECT state, attempts, last_error FROM deliveries")[0]
        self.assertEqual((state, attempts), ("failed", 1))
        self.assertIn("recipients refused", error)

    def test_4xx_is_retried_and_5xx_is_not(self):
        h = self.h
        self.smtp.fail["MAIL"] = ["451 4.3.0 try again later", "451 4.3.0 try again later"]
        h.alarm()
        h.tick(1)
        state, attempts, _ = h.store.q("SELECT state, attempts, last_error FROM deliveries")[0]
        self.assertEqual((state, attempts, len(self.smtp.messages)), ("sent", 3, 1))
        self.smtp.fail["MAIL"] = ["554 5.7.1 relay access denied"]
        h.alarm(stream="b")
        h.tick(61)
        state, attempts, error = h.store.q("SELECT state, attempts, last_error FROM deliveries ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual((state, attempts), ("failed", 1))
        self.assertIn("554", error)

    def test_connection_refused_is_retried_then_dead(self):
        h = self.h
        self.smtp.close()                                                                 # nothing listens any more (cleanup closes it a second time safely)
        h.alarm()
        h.tick(1)
        state, attempts, error = h.store.q("SELECT state, attempts, last_error FROM deliveries")[0]
        self.assertEqual((state, attempts), ("dead", 3))
        self.assertIn("connection failed", error)

    def test_send_test_to_one_address_reaches_only_that_address(self):
        out = self.h.svc.test({**{k: v for k, v in self.relay.items()}, "test_to": "me@corp.example"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.smtp.messages[0]["rcpts"], ["me@corp.example"])
        self.assertIn("Test", parse(self.smtp.messages[0]["data"])["Subject"])


@needs_db
class RealGraph(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph(GRAPH_SECRET)
        self.addCleanup(self.graph.close)
        self.h = Harness(NT_TEST_MODE="true", NT_TEST_GRAPH_REDIRECT=self.graph.base)
        self.addCleanup(self.h.close)
        self.h.sender.send_email = notify_vendored.send_email
        self.h.svc.send_email = notify_vendored.send_email
        self.h.notifier.save(email_settings(graph_channel(bcc=["audit@contoso.com"])))

    def test_alarm_goes_through_graph_with_the_secret_from_the_secret_store(self):
        h = self.h
        h.alarm()
        h.tick(1)
        self.assertEqual(len(self.graph.mails), 1)
        self.assertTrue(self.graph.mails[0]["path"].endswith("/users/alerts@contoso.com/sendMail"))
        mime = parse(self.graph.mails[0]["mime"])
        self.assertIn("audit@contoso.com", self.graph.mails[0]["mime"])                    # Graph has no envelope: Bcc is in the MIME
        self.assertIn("critical", mime["X-StreamInsight-Severity"].lower())
        self.assertEqual(len(self.graph.token_requests), 1)
        self.assertEqual(h.store.q("SELECT state FROM deliveries")[0][0], "sent")

    def test_a_wrong_client_secret_is_a_permanent_failure_without_the_secret_in_the_text(self):
        h = self.h
        keep = {k: v for k, v in graph_channel().items() if k != "client_secret"}
        h.webhooks.update({f"{MAIL}.client_secret": "wrong~secret.value-AAAA"})
        h.secrets.refresh(force=True)
        h.alarm()
        h.tick(1)
        state, attempts, error = h.store.q("SELECT state, attempts, last_error FROM deliveries")[0]
        self.assertEqual((state, attempts), ("failed", 1))
        self.assertIn("client secret rejected or expired", error)
        self.assertNotIn("wrong~secret", error)
        self.assertEqual(self.graph.mails, [])
        del keep

    def test_429_is_retried(self):
        h = self.h
        self.graph.send_status = [429, 503]
        h.alarm()
        h.tick(1)
        state, attempts, _ = h.store.q("SELECT state, attempts, last_error FROM deliveries")[0]
        self.assertEqual((state, attempts, len(self.graph.mails)), ("sent", 3, 1))

    def test_403_is_permanent_with_a_hint(self):
        h = self.h
        self.graph.send_status = [403]
        h.alarm()
        h.tick(1)
        state, attempts, error = h.store.q("SELECT state, attempts, last_error FROM deliveries")[0]
        self.assertEqual((state, attempts), ("failed", 1))
        self.assertIn("403", error)
        self.assertIn("Mail.Send", error)

    def test_test_email_over_graph(self):
        out = self.h.svc.test({"id": MAIL, "type": "email", "name": "M365", "transport": "graph", "tenant_id": "contoso.onmicrosoft.com",
                               "client_id": "11111111-2222-3333-4444-555555555555", "sender": "alerts@contoso.com", "to": ["noc@contoso.com"], "test_to": "me@contoso.com"})
        self.assertTrue(out["ok"])
        self.assertIn("me@contoso.com", self.graph.mails[0]["mime"])
        self.assertNotIn("noc@contoso.com", self.graph.mails[0]["mime"].split("\n\n", 1)[0])


if __name__ == "__main__":
    unittest.main()
