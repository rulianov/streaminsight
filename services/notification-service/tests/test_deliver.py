"""Cycle 22: POST /v1/notifications/deliver (report mails for report-service, design 5.3) and the report context in GET /v1/notifications/settings.
Through a real SMTP conversation (tests/mailfakes.FakeSMTP, test-mode redirect) the attachments arrive as MIME parts with their bytes; validation,
disabled / unknown / non-email destinations, the one-address test send, the minimum interval, the delivery log row of kind `report`, the body limit.
Needs NT_TEST_DB_URL."""
from __future__ import annotations

import base64
import email
import json
import threading
import unittest
from email import policy

from notification_service import notify_vendored
from notification_service.api import Context, serve_http

from .helpers import MAIL, Harness, email_settings, needs_db, settings, smtp_channel
from .mailfakes import FakeSMTP
from .test_api import request

PDF = b"%PDF-1.7 fake report \x00\x01\x02" * 50
XLSX = bytes(range(256)) * 20


def body(**kw):
    doc = {"destinations": [MAIL], "subject": "[StreamInsight] Daily NOC: 2026-11-21", "text": "Availability 99.9 %", "html": "<p>Availability 99.9 %</p>",
           "attachments": [{"filename": "report.pdf", "mime": "application/pdf", "data": base64.b64encode(PDF).decode()},
                           {"filename": "report.xlsx", "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            "data": base64.b64encode(XLSX).decode()}]}
    doc.update(kw)
    return doc


@needs_db
class Deliver(unittest.TestCase):
    def setUp(self):
        self.smtp = FakeSMTP()
        self.addCleanup(self.smtp.close)
        host, port = self.smtp.hostport
        self.h = Harness(NT_TEST_MODE="true", NT_TEST_SMTP_REDIRECT=f"{host}:{port}")
        self.addCleanup(self.h.close)
        self.h.svc.send_email = notify_vendored.send_email
        self.relay = smtp_channel(auth="none", security="none", port=25, username="", password="", host="relay.corp.example", from_addr="si@corp.example",
                                  min_interval_s=60)
        self.h.notifier.save(email_settings(self.relay))
        self.server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: [], clock=lambda: self.h.now))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port

    def test_attachments_reach_the_mail_server(self):
        status, _, doc = request(self.port, "POST", "/v1/notifications/deliver", body())
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["results"][0]["destination"], MAIL)
        self.assertTrue(doc["results"][0]["ok"], doc)
        self.assertEqual(len(self.smtp.messages), 1)
        msg = email.message_from_string(self.smtp.messages[0]["data"], policy=policy.default)
        self.assertEqual(msg["Subject"], "[StreamInsight] Daily NOC: 2026-11-21")
        parts = {p.get_filename(): p.get_content() for p in msg.iter_attachments()}
        self.assertEqual(parts, {"report.pdf": PDF, "report.xlsx": XLSX})
        self.assertIn("Availability 99.9 %", msg.get_body(("plain",)).get_content())
        row = self.h.store.q("SELECT kind, state, title, subject FROM deliveries ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual(tuple(row), ("report", "sent", "Report", "[StreamInsight] Daily NOC: 2026-11-21"))

    def test_one_address_test_send(self):
        status, _, doc = request(self.port, "POST", "/v1/notifications/deliver", body(to="me@corp.example", destinations=[MAIL, "other"]))
        self.assertEqual(status, 200)
        self.assertEqual(len(doc["results"]), 1)                # a test send goes through the first destination only (the monolith's send_now)
        self.assertEqual(self.smtp.messages[0]["rcpts"], ["me@corp.example"])
        _, _, doc = request(self.port, "POST", "/v1/notifications/deliver", body(to="a@x.example, b@x.example"))
        self.assertFalse(doc["results"][0]["ok"])

    def test_destination_errors(self):
        _, _, doc = request(self.port, "POST", "/v1/notifications/deliver", body(destinations=["nope"]))
        self.assertEqual(doc["results"], [{"destination": "nope", "ok": False, "error": "email destination not found"}])
        self.h.notifier.save(email_settings({**self.relay, "enabled": False}), self.h.notifier.revision)
        _, _, doc = request(self.port, "POST", "/v1/notifications/deliver", body())
        self.assertFalse(doc["results"][0]["ok"])
        self.assertIn("disabled", doc["results"][0]["error"])
        self.assertEqual(self.smtp.messages, [])

    def test_validation_and_body_limit(self):
        for bad in (body(destinations=[]), body(subject=""), body(html=None), body(attachments=[{"filename": "x", "data": "@@@"}]),
                    body(attachments=[{"filename": "x"}])):
            status, _, doc = request(self.port, "POST", "/v1/notifications/deliver", bad)
            self.assertEqual(status, 400, (bad, doc))
        self.assertEqual(request(self.port, "POST", "/v1/notifications/deliver", body(), ctype="text/plain")[0], 400)
        big = body(attachments=[{"filename": "big.pdf", "mime": "application/pdf", "data": base64.b64encode(b"x" * ((4 << 20) + 1000)).decode()}])
        status, _, doc = request(self.port, "POST", "/v1/notifications/deliver", big)
        self.assertEqual(status, 400)
        self.assertEqual(doc["error"], "attachments exceed 4 MB")

    def test_not_through_the_gateway(self):
        from http.client import HTTPConnection
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/v1/notifications/deliver", json.dumps(body()), {"Content-Type": "application/json", "X-Forwarded-For": "192.0.2.1"})
        r = conn.getresponse()
        self.assertEqual((r.status, json.loads(r.read())), (403, {"error": "deliver is cluster-internal"}))
        conn.close()
        self.assertEqual(self.smtp.messages, [])

    def test_minimum_interval_is_kept(self):
        waits = []
        self.h.svc.deliver(body(), sleep=waits.append)
        self.h.now += 20
        self.h.svc.deliver(body(), sleep=waits.append)
        self.assertEqual(waits, [40.0])

    def test_settings_carry_the_report_context_without_secrets(self):
        status, _, doc = request(self.port, "GET", "/v1/notifications/settings")
        self.assertEqual(status, 200)
        self.assertEqual(doc["email_destinations"], [{"id": MAIL, "name": "NOC mail", "enabled": True}])
        self.assertIn("instance_name", doc)
        self.assertIn("public_url", doc)
        self.assertIn("timezone", doc)


@needs_db
class DeliverWebhookOnly(unittest.TestCase):
    def test_a_webhook_destination_is_not_an_email_destination(self):
        h = Harness()
        self.addCleanup(h.close)
        h.notifier.save(settings())
        out = h.svc.deliver(body(destinations=[h.store.get_settings()["cfg"]["channels"][0]["id"]]))
        self.assertEqual(out["results"][0]["error"], "email destination not found")
        self.assertEqual(h.mails, [])


if __name__ == "__main__":
    unittest.main()
