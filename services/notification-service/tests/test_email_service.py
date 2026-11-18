"""Cycle 17: the email destination in the service stack (PostgreSQL store, dispatcher, sender, settings service, HTTP API), on a fake clock with a fake Secret.

Secrets: Secret keys `<cid>.password` / `<cid>.client_secret`, rotation, removal, D-9 (credential re-entry) on save and test, never in an API response, a log line,
a metric label or any text column of any table (the leak test). Delivery: pacing, retry classification under `parity` and `extended`, dead letter and manual retry,
`partial:` handling and its metric, scrubbing of errors, the unchanged webhook path, test with `test_to` and preview (service and HTTP).
Needs NT_TEST_DB_URL (a scratch PostgreSQL)."""
from __future__ import annotations

import base64
import io
import json
import re
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from urllib.parse import quote

from notification_service import log as logmod
from notification_service.api import Context, serve_http
from notification_service.notify_vendored import SECRET_FIELDS, DeliveryError

from .helpers import CLIENT, GRAPH_SECRET, MAIL, NS, PASSWORD, SLACK, TENANT, Harness, email_settings, graph_channel, needs_db, settings, smtp_channel
from .test_api import request

SRC = Path(__file__).resolve().parents[1] / "src" / "notification_service"


def forms(secret: str, user: str = "") -> set[str]:
    out = {secret, quote(secret, safe="")}
    for raw in (secret, f"\0{user}\0{secret}", f"{user}\0{secret}", f"{user}\0{user}\0{secret}"):
        enc = base64.b64encode(raw.encode()).decode()
        out |= {enc, enc.rstrip("=")}
    return out


def last_delivery(h: Harness):
    return h.store.q("SELECT state, attempts, last_error FROM deliveries ORDER BY id DESC LIMIT 1")[0]


@needs_db
class EmailSecretsAndSettings(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def secret_data(self):
        return self.h.webhooks.read()[0]

    def test_smtp_password_goes_to_the_secret_and_never_to_postgres_or_the_view(self):
        h = self.h
        out = h.notifier.save(email_settings())
        self.assertEqual(self.secret_data(), {f"{MAIL}.password": PASSWORD})
        view = out["settings"]["channels"][0]
        for field in SECRET_FIELDS:
            self.assertNotIn(field, view)
        self.assertEqual((view["hint"], view["configured"], view["type"], view["transport"], view["min_interval_s"]), ("", True, "email", "smtp", 60))
        self.assertNotIn(PASSWORD, json.dumps(out))
        self.assertNotIn(PASSWORD, json.dumps(h.store.get_settings(), default=str))
        self.assertEqual(list(h.store.q("SELECT secret_fp FROM settings")[0][0]), [f"{MAIL}.password"])                # only the fingerprint is in PostgreSQL
        self.assertEqual(h.notifier.settings["channels"][0]["password"], PASSWORD)        # joined back from the Secret for the engine side

    def test_graph_client_secret_has_its_own_key(self):
        h = self.h
        out = h.notifier.save(email_settings(graph_channel()))
        self.assertEqual(self.secret_data(), {f"{MAIL}.client_secret": GRAPH_SECRET})
        self.assertNotIn(GRAPH_SECRET, json.dumps(out))
        self.assertTrue(out["settings"]["channels"][0]["configured"])
        self.assertEqual(h.notifier.settings["channels"][0]["client_secret"], GRAPH_SECRET)

    def test_rotate_keep_and_remove(self):
        h = self.h
        saved = h.notifier.save(email_settings())
        cid = saved["settings"]["channels"][0]["id"]
        # blank password, endpoint unchanged: the saved one is kept
        same = {k: v for k, v in smtp_channel(id=cid).items() if k != "password"}
        h.notifier.save(email_settings(same), h.notifier.revision)
        self.assertEqual(self.secret_data()[f"{cid}.password"], PASSWORD)
        # a new password rotates the key
        h.notifier.save(email_settings(smtp_channel(id=cid, password="Rotated-pw-91")), h.notifier.revision)
        self.assertEqual(self.secret_data(), {f"{cid}.password": "Rotated-pw-91"})
        # removing the destination removes the key
        h.notifier.save({**email_settings(), "channels": [], "rules": []}, h.notifier.revision)
        self.assertEqual(self.secret_data(), {})

    def test_changing_the_transport_replaces_the_key(self):
        h = self.h
        h.notifier.save(email_settings())
        h.notifier.save(email_settings(graph_channel()), h.notifier.revision)
        self.assertEqual(list(self.secret_data()), [f"{MAIL}.client_secret"])
        h.notifier.save(email_settings(smtp_channel()), h.notifier.revision)
        self.assertEqual(list(self.secret_data()), [f"{MAIL}.password"])

    def test_stale_keys_of_every_secret_field_are_cleaned_but_foreign_keys_are_not_touched(self):
        h = self.h
        h.notifier.save({**settings(), "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}]})
        h.webhooks.update({"zzzzzzzz.password": "orphan-password", "zzzzzzzz.client_secret": "orphan-client-secret", "note": "keep me"})
        h.notifier.save({**settings()}, h.notifier.revision)
        self.assertEqual(self.secret_data(), {"aaaaaaaa.url": SLACK, "note": "keep me"})

    def test_relay_without_authentication_has_no_secret_key(self):
        h = self.h
        out = h.notifier.save(email_settings(smtp_channel(auth="none", security="none", port=25, username="", password="", host="relay.corp.example", from_addr="si@corp.example")))
        self.assertEqual(self.secret_data(), {})
        self.assertTrue(out["settings"]["channels"][0]["configured"])
        h.alarm()
        h.tick(1)                                                                        # sends without any secret
        self.assertEqual(len(h.mails), 1)
        self.assertEqual(h.mails[0][0]["auth"], "none")

    def test_d9_on_save_endpoint_change_needs_the_password_again(self):
        h = self.h
        h.notifier.save(email_settings())
        keep = {k: v for k, v in smtp_channel().items() if k != "password"}
        for change in ({"host": "evil.example"}, {"port": 465, "security": "tls"}, {"username": "other@corp.example"}, {"tls_verify": False}):
            with self.subTest(change):
                with self.assertRaises(ValueError) as cm:
                    h.notifier.save(email_settings({**keep, **change}), h.notifier.revision)
                self.assertIn("enter the password again", str(cm.exception))
        self.assertEqual(self.secret_data(), {f"{MAIL}.password": PASSWORD})
        graph = {k: v for k, v in graph_channel().items() if k != "client_secret"}
        h.notifier.save(email_settings(graph_channel()), h.notifier.revision)
        for change in ({"tenant_id": "other.onmicrosoft.com"}, {"client_id": "99999999-2222-3333-4444-555555555555"}):
            with self.subTest(change):
                with self.assertRaises(ValueError) as cm:
                    h.notifier.save(email_settings({**graph, **change}), h.notifier.revision)
                self.assertIn("enter the client secret again", str(cm.exception))
        h.notifier.save(email_settings({**graph, "sender": "other@contoso.com"}), h.notifier.revision)            # the sender is not an identity field
        self.assertEqual(self.secret_data(), {f"{MAIL}.client_secret": GRAPH_SECRET})

    def test_d9_on_test_the_saved_password_is_not_sent_to_a_changed_host(self):
        h = self.h
        h.notifier.save(email_settings())
        keep = {k: v for k, v in smtp_channel().items() if k != "password"}
        with self.assertRaises(ValueError) as cm:
            h.svc.test({**keep, "host": "evil.example", "test_to": "me@corp.example"})
        self.assertIn("enter the password again", str(cm.exception))
        self.assertEqual(h.mails, [])
        h.svc.test({**keep, "test_to": "me@corp.example"})                                # unchanged endpoint: the saved password is used
        self.assertEqual(h.mails[0][0]["password"], PASSWORD)

    def test_webhook_secrets_are_unchanged_next_to_email(self):
        h = self.h
        cfg = email_settings()
        cfg["channels"].append({"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK})
        h.notifier.save(cfg)
        self.assertEqual(self.secret_data(), {f"{MAIL}.password": PASSWORD, "aaaaaaaa.url": SLACK})


@needs_db
class EmailImport(unittest.TestCase):
    """The import Job (`python -m notification_service import`): a 0.15.0 notifications.json with an email destination; its secret lands in the Secret."""

    def test_a_monolith_0_15_0_file_with_email_imports_and_the_secret_goes_to_the_secret(self):
        import hashlib
        from notification_service.notify_vendored import normalise
        h = Harness()
        self.addCleanup(h.close)
        raw = json.dumps(normalise(email_settings(), {}), indent=2) + "\n"                 # what the monolith's Notifier.save writes
        out = h.svc.import_file(raw)
        self.assertEqual(h.webhooks.read()[0], {f"{MAIL}.password": PASSWORD})
        self.assertNotIn(PASSWORD, json.dumps(out))
        self.assertNotIn(PASSWORD, json.dumps(h.store.get_settings(), default=str))
        self.assertEqual(out["revision"], hashlib.sha1(raw.encode()).hexdigest()[:12])
        h.dispatcher.last_settings_poll = 0.0
        h.alarm()
        h.tick(1)
        self.assertEqual(len(h.mails), 1)
        self.assertEqual(h.mails[0][0]["password"], PASSWORD)

    def test_a_graph_file_imports_too(self):
        from notification_service.notify_vendored import normalise
        h = Harness()
        self.addCleanup(h.close)
        h.svc.import_file(json.dumps(normalise(email_settings(graph_channel()), {}), indent=2) + "\n")
        self.assertEqual(h.webhooks.read()[0], {f"{MAIL}.client_secret": GRAPH_SECRET})


@needs_db
class EmailDelivery(unittest.TestCase):
    def mk(self, channel=None, **kw):
        h = Harness(**kw)
        self.addCleanup(h.close)
        h.notifier.save(email_settings(channel))
        return h

    def test_an_alarm_becomes_one_mail_with_the_secret_added_only_at_send_time(self):
        h = self.mk()
        h.alarm()
        h.tick(1)
        self.assertEqual(len(h.mails), 1)
        channel, payload, kwargs = h.mails[0]
        self.assertEqual(channel["password"], PASSWORD)
        self.assertEqual(kwargs, {"timeout": 10})
        self.assertEqual(set(payload) >= {"subject", "text", "html", "preheader", "count", "severity", "instance"}, True)
        self.assertEqual((payload["count"], payload["severity"]), (1, "critical"))
        self.assertEqual(last_delivery(h)[:2], ("sent", 1))
        snap = h.store.q("SELECT cfg_snapshot::text, body FROM deliveries")[0]
        self.assertNotIn(PASSWORD, snap[0] + snap[1])
        self.assertNotIn('"password"', snap[0])
        self.assertEqual(h.store.stats()[MAIL]["sent"], 1)
        self.assertEqual(h.metrics.get("notify_deliveries_total", type="email", outcome="sent"), 1)

    def test_pacing_first_mail_at_once_then_one_per_interval_with_everything_merged(self):
        h = self.mk()
        for i in range(12):
            h.alarm(stream=f"s{i}")
            h.tick(10)
        self.assertEqual([m[1]["count"] for m in h.mails], [1, 6])                       # t=0 alone, t=70 the 6 that arrived 10..60
        h.tick(60)
        self.assertEqual([m[1]["count"] for m in h.mails], [1, 6, 5])
        self.assertEqual(len(h.store.q("SELECT 1 FROM deliveries WHERE kind <> 'test'")), 3)

    def test_pacing_state_survives_a_take_over(self):
        """`sent_times` is persisted: a new leader keeps holding the batch until the interval has passed."""
        h = self.mk()
        h.alarm()
        h.tick(1)
        h.alarm(stream="b")
        h.tick(5)
        self.assertEqual(len(h.mails), 1)
        h.dispatcher.reset()
        h.tick(5)
        self.assertEqual(len(h.mails), 1)
        h.tick(60)
        self.assertEqual(len(h.mails), 2)

    def test_interval_zero_sends_every_batch_and_webhooks_are_not_paced(self):
        h = Harness()
        self.addCleanup(h.close)
        cfg = email_settings(smtp_channel(min_interval_s=0), channels=[MAIL, "aaaaaaaa"])
        cfg["channels"].append({"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK})
        h.notifier.save(cfg)
        for i in range(5):
            h.alarm(stream=f"s{i}")
            h.tick(1)
        self.assertEqual((len(h.mails), len(h.sent)), (5, 5))
        h2 = Harness()
        self.addCleanup(h2.close)
        cfg = email_settings(channels=[MAIL, "aaaaaaaa"])
        cfg["channels"].append({"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK})
        h2.notifier.save(cfg)
        for i in range(5):
            h2.alarm(stream=f"s{i}")
            h2.tick(1)
        self.assertEqual((len(h2.mails), len(h2.sent)), (1, 5))                           # Slack unchanged, the mailbox paced

    def test_input_down_item_carries_since_into_the_mail(self):
        h = Harness(streams=[{"id": "hbo", "name": "HBO East", "enabled": True, "status": "running", "last_packet_at": None, "error": None}])
        self.addCleanup(h.close)
        cfg = email_settings(alarms=False, priorities=[], input_state=True, resolved=True)
        h.notifier.save(cfg)
        h.tick(1)
        h.tick(35)
        h.tick(15)
        items = h.store.q("SELECT cfg_snapshot->'items' FROM deliveries ORDER BY id")
        flat = [i for row in items for i in row[0]]
        self.assertTrue(flat)
        self.assertTrue(all("since" in i for i in flat if i.get("code") == "INPUT_DOWN"))

    # ---- retry classification
    def test_retryable_failures_then_success_parity(self):
        h = self.mk()
        h.email_fail = [DeliveryError("connection failed: timed out", retry=True), DeliveryError("421: try later", retry=True)]
        h.alarm()
        h.tick(1)
        self.assertEqual(len(h.mails), 1)
        self.assertEqual(last_delivery(h)[:2], ("sent", 3))
        self.assertEqual(h.notifier.log[-1]["attempts"], 3)

    def test_permanent_failure_is_not_retried(self):
        h = self.mk()
        h.email_fail = [DeliveryError("550: mailbox unavailable", retry=False)]
        h.alarm()
        h.tick(1)
        self.assertEqual(h.mails, [])
        state, attempts, error = last_delivery(h)
        self.assertEqual((state, attempts, error), ("failed", 1, "550: mailbox unavailable"))
        self.assertEqual(h.metrics.get("notify_deliveries_total", type="email", outcome="failed"), 1)
        st = h.notifier.public()
        self.assertEqual(st["stats"][MAIL]["failed"], 1)

    def test_three_retryable_failures_dead_letter_then_manual_retry(self):
        h = self.mk()
        h.email_fail = [DeliveryError("connection failed: refused", retry=True)] * 3
        h.alarm()
        h.tick(1)
        self.assertEqual(last_delivery(h)[:2], ("dead", 3))
        self.assertEqual(h.svc.delivery_status()["channels"][MAIL]["dead_letter"]["count"], 1)
        self.assertEqual(h.svc.delivery_status()["state"], "failing")
        did = h.store.q("SELECT id FROM deliveries")[0][0]
        self.assertTrue(h.store.retry_delivery(did))
        h.drain_outbox()
        self.assertEqual(len(h.mails), 1)                                                  # exactly once, with the secret read again
        self.assertEqual(h.mails[0][0]["password"], PASSWORD)
        self.assertEqual(last_delivery(h)[:2], ("sent", 1))

    def test_extended_policy_keeps_retrying_with_backoff(self):
        h = self.mk(NT_RETRY="extended")
        h.email_fail = [DeliveryError("connection failed: refused", retry=True)] * 5
        h.alarm()
        h.tick(1)
        self.assertEqual(len(h.mails), 1)
        self.assertEqual(last_delivery(h)[:2], ("sent", 6))

    def test_a_missing_secret_key_is_a_clear_permanent_failure(self):
        h = self.mk()
        h.webhooks.update({f"{MAIL}.password": None})
        h.alarm()
        h.tick(1)
        state, attempts, error = last_delivery(h)
        self.assertEqual((state, attempts, error), ("failed", 1, "destination is not configured"))
        self.assertEqual(h.mails, [])

    def test_partial_refusal_is_sent_with_a_note_and_a_metric(self):
        h = self.mk()
        h.email_detail = f"partial: 2 of 3 recipients refused: bad@corp.example (550 no such user) pass={PASSWORD}"
        h.alarm()
        h.tick(1)
        state, attempts, note = last_delivery(h)
        self.assertEqual((state, attempts), ("sent", 1))
        self.assertTrue(note.startswith("partial: 2 of 3 recipients refused"))
        self.assertNotIn(PASSWORD, note)
        entry = h.notifier.log[-1]
        self.assertEqual((entry["status"], entry["error"] == note), ("sent", True))
        self.assertEqual(h.metrics.get("notify_email_recipients_refused_total", channel=MAIL), 2)
        self.assertEqual(h.store.stats()[MAIL]["sent"], 1)
        self.assertEqual(h.svc.delivery_status()["state"], "ok")                          # the mailbox group got it: not a failure
        self.assertEqual(h.store.q("SELECT count(*) FROM deliveries WHERE state IN ('dead','failed')")[0][0], 0)

    def test_errors_are_scrubbed_of_every_form_of_the_secret(self):
        h = self.mk()
        leaky = " | ".join(sorted(forms(PASSWORD, "alerts@corp.example")))
        h.email_fail = [DeliveryError(f"535: bad login {leaky}", retry=False)]
        h.alarm()
        h.tick(1)
        error = last_delivery(h)[2]
        self.assertIn("<secret>", error)
        for form in forms(PASSWORD, "alerts@corp.example"):
            self.assertNotIn(form, error)
        for entry in h.notifier.log:
            self.assertNotIn(PASSWORD, json.dumps(entry))

    def test_graph_secret_is_scrubbed_too(self):
        h = self.mk(graph_channel())
        h.email_fail = [DeliveryError(f"token request failed: {GRAPH_SECRET}", retry=False)]
        h.alarm()
        h.tick(1)
        error = last_delivery(h)[2]
        self.assertNotIn(GRAPH_SECRET, error)
        self.assertEqual(h.mails, [])
        self.assertTrue(any("<secret>" in x for x in (error,)))


@needs_db
class EmailTestAndPreview(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.h.notifier.save(email_settings())

    def test_send_test_to_one_address(self):
        h = self.h
        out = h.svc.test({**{k: v for k, v in smtp_channel().items() if k != "password"}, "test_to": " Me@Corp.example "})
        self.assertEqual(out, {"ok": True, "detail": "Accepted"})
        channel, payload, kwargs = h.mails[0]
        self.assertEqual((channel["to"], channel["cc"], channel["bcc"]), (["Me@Corp.example"], [], []))
        self.assertIn("Test", payload["subject"] + payload["text"])
        row = h.store.q("SELECT kind, state, title FROM deliveries ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual(row, ("test", "sent", "Test email"))
        self.assertEqual(h.store.stats()[MAIL]["sent"], 1)

    def test_test_without_test_to_goes_to_the_saved_lists(self):
        h = self.h
        h.svc.test({k: v for k, v in smtp_channel().items() if k != "password"})
        self.assertEqual(h.mails[0][0]["to"], ["noc@corp.example", "oncall@corp.example"])

    def test_test_to_must_be_exactly_one_valid_address(self):
        for bad in ("a@corp.example, b@corp.example", "not an address", "a@corp.example\r\nBcc: x@evil.example"):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    self.h.svc.test({**smtp_channel(), "test_to": bad})
        self.assertEqual(self.h.mails, [])

    def test_a_failed_test_raises_a_scrubbed_error_and_is_logged(self):
        h = self.h
        h.email_fail = [DeliveryError(f"535: rejected {PASSWORD}", retry=False)]
        with self.assertRaises(ValueError) as cm:
            h.svc.test({**smtp_channel(), "test_to": "me@corp.example"})
        self.assertTrue(str(cm.exception).startswith("Email rejected the test: 535"))
        self.assertNotIn(PASSWORD, str(cm.exception))
        row = h.store.q("SELECT state, last_error FROM deliveries ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual(row[0], "failed")
        self.assertNotIn(PASSWORD, row[1])
        self.assertEqual(h.store.stats()[MAIL]["failed"], 1)

    def test_partial_test_reports_the_detail(self):
        h = self.h
        h.email_detail = "partial: 1 of 2 recipients refused: x@corp.example (550 no)"
        out = h.svc.test({k: v for k, v in smtp_channel().items() if k != "password"})
        self.assertTrue(out["detail"].startswith("partial:"))

    def test_at_most_ten_test_emails_per_minute_per_replica(self):
        h = self.h
        channel = {k: v for k, v in smtp_channel().items() if k != "password"}
        for _ in range(10):
            h.svc.test({**channel, "test_to": "me@corp.example"})
        with self.assertRaises(ValueError) as cm:
            h.svc.test({**channel, "test_to": "me@corp.example"})
        self.assertIn("too many test emails", str(cm.exception))
        h.now += 61
        h.svc.test({**channel, "test_to": "me@corp.example"})
        self.assertEqual(len(h.mails), 11)

    def test_webhook_test_is_unchanged(self):
        h = self.h
        out = h.svc.test({"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK})
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(h.mails, [])

    def test_preview_renders_and_sends_nothing(self):
        h = self.h
        out = h.svc.preview({"channel": {k: v for k, v in smtp_channel().items() if k != "password"}, "sample": "burst"})
        self.assertEqual(set(out), {"subject", "text", "html", "bytes"})
        self.assertGreater(out["bytes"], 1000)
        self.assertIn("<html", out["html"].lower())
        self.assertEqual(h.mails, [])
        for field in ("password",):
            self.assertNotIn(PASSWORD, json.dumps(out))
        single = h.svc.preview({"channel": smtp_channel(), "sample": "single"})
        self.assertNotEqual(single["subject"], out["subject"])
        self.assertNotIn("preview-only", json.dumps(single))

    def test_preview_validation(self):
        h = self.h
        with self.assertRaises(ValueError):
            h.svc.preview({"channel": {"type": "slack", "name": "x", "url": SLACK}})
        with self.assertRaises(ValueError):
            h.svc.preview({"channel": smtp_channel(), "sample": "huge"})
        with self.assertRaises(ValueError):
            h.svc.preview({"channel": {**smtp_channel(), "host": "bad host!"}, "sample": "single"})


@needs_db
class EmailHttp(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: []))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.port = self.server.server_port

    def post(self, path, body, **kw):
        return request(self.port, "POST", path, body, **kw)

    def test_save_get_test_preview_over_http_never_return_a_secret(self):
        saved = self.post("/api/notifications", {"settings": email_settings()})
        self.assertEqual(saved[0], 200)
        cid = saved[2]["settings"]["channels"][0]["id"]
        got = request(self.port, "GET", "/api/notifications")
        self.assertEqual(got[0], 200)
        blob = json.dumps(got[2]) + json.dumps(saved[2])
        self.assertNotIn(PASSWORD, blob)
        self.assertNotIn('"password"', blob)
        keep = {k: v for k, v in smtp_channel(id=cid).items() if k != "password"}
        status, _ctype, body = self.post("/api/notifications/test", {"channel": keep, "test_to": "me@corp.example"})
        self.assertEqual((status, body["ok"], body["detail"]), (200, True, "Accepted"))
        self.assertEqual(self.h.mails[0][0]["to"], ["me@corp.example"])
        status, _ctype, body = self.post("/api/notifications/preview", {"channel": keep, "sample": "single"})
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"subject", "text", "html", "bytes"})
        self.assertNotIn(PASSWORD, json.dumps(body))
        self.assertEqual(len(self.h.mails), 1)                                             # preview sent nothing

    def test_preview_and_test_errors_and_the_json_guard(self):
        self.assertEqual(self.post("/api/notifications/preview", {"channel": {"type": "slack"}})[0], 400)
        self.assertEqual(self.post("/api/notifications/preview", {"channel": smtp_channel(), "sample": "x"})[0], 400)
        status, _c, body = self.post("/api/notifications/preview", {"channel": smtp_channel(), "sample": "single"}, ctype="text/plain")
        self.assertEqual((status, body["error"]), (400, "send settings as application/json"))
        status, _c, body = self.post("/api/notifications/test", {"channel": smtp_channel(), "test_to": "a@x.example, b@x.example"})
        self.assertEqual(status, 400)
        self.assertEqual(self.h.mails, [])
        self.h.email_fail = [DeliveryError("550: nope", retry=False)]
        status, _c, body = self.post("/api/notifications/test", {"channel": smtp_channel(), "test_to": "a@x.example"})
        self.assertEqual((status, body["error"]), (400, "Email rejected the test: 550: nope"))


@needs_db
class LeakTest(unittest.TestCase):
    """After save, test, preview, a send, a retry, a dead letter and a failure: no secret (raw, URL-encoded or base64) in any text column of any table, in any API
    response, in the metrics page or on stdout."""

    def test_no_secret_anywhere(self):
        h = Harness()
        self.addCleanup(h.close)
        server = serve_http(0, Context(h.svc, h.store, h.metrics, lambda: []))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        port = server.server_port
        g2 = "dddddddd"
        cfg = email_settings(channels=[MAIL, g2])
        cfg["channels"].append(graph_channel(id=g2, name="M365"))
        responses: list[str] = []
        out = io.StringIO()
        logmod.QUIET = False
        try:
            with redirect_stdout(out):
                responses.append(json.dumps(request(port, "POST", "/api/notifications", {"settings": cfg})[2]))
                h.dispatcher.last_settings_poll = 0.0
                keep = {k: v for k, v in smtp_channel().items() if k != "password"}
                responses.append(json.dumps(request(port, "POST", "/api/notifications/test", {"channel": keep, "test_to": "me@corp.example"})[2]))
                responses.append(json.dumps(request(port, "POST", "/api/notifications/preview", {"channel": smtp_channel(), "sample": "burst"})[2]))
                responses.append(json.dumps(request(port, "POST", "/api/notifications/preview", {"channel": graph_channel(), "sample": "single"})[2]))
                h.email_fail = [DeliveryError(f"535: rejected {PASSWORD} {GRAPH_SECRET}", retry=False)]
                responses.append(json.dumps(request(port, "POST", "/api/notifications/test", {"channel": keep, "test_to": "me@corp.example"})[2]))
                h.email_fail = [DeliveryError(f"HTTP 500 {GRAPH_SECRET} {PASSWORD}", retry=True)] * 3
                h.alarm()
                h.tick(1)
                h.email_fail = [DeliveryError(f"550 {quote(PASSWORD, safe='')}", retry=False)]
                h.alarm(stream="b")
                h.tick(70)
                h.email_detail = f"partial: 1 of 2 recipients refused: a@x.example (550 {PASSWORD})"
                h.alarm(stream="c")
                h.tick(70)
                for path in ("/api/notifications", "/v1/notifications/status", "/v1/notifications/deliveries", "/v1/notifications/dead-letter", "/v1/notifications/settings", "/metrics"):
                    status, _c, body = request(port, "GET", path)
                    responses.append(body.decode() if isinstance(body, bytes) else json.dumps(body))
        finally:
            logmod.QUIET = True
        secrets_ = {PASSWORD, GRAPH_SECRET}
        needles = set().union(*(forms(s, u) for s in secrets_ for u in ("", "alerts@corp.example")))
        for text in responses + [out.getvalue(), json.dumps(h.metrics.render())]:
            for needle in needles:
                self.assertNotIn(needle, text)
        # every text-like column of every table in the schema
        cols = h.store.q("SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = %s", (h.schema,))
        checked = 0
        for table, column, dtype in cols:
            if dtype in ("text", "character varying", "jsonb", "json", "ARRAY"):
                checked += 1
                for (value,) in h.store.q(f'SELECT "{column}"::text FROM "{h.schema}"."{table}"'):
                    for needle in needles:
                        self.assertNotIn(needle, value or "", f"{table}.{column}")
        self.assertGreater(checked, 10)
        self.assertGreater(len(h.store.q("SELECT 1 FROM deliveries")), 3)                   # the scenario really produced rows
        # the Secret holds them (and only the Secret)
        data = h.webhooks.read()[0]
        self.assertEqual(data, {f"{MAIL}.password": PASSWORD, f"{g2}.client_secret": GRAPH_SECRET})


class GuardTests(unittest.TestCase):
    """Design 8.3: every place that strips or maps secrets uses SECRET_FIELDS; no ("url", "bot_token") literal tuple is left."""

    def test_no_hardcoded_secret_tuple_in_the_service_sources(self):
        pat = re.compile(r"""\(\s*["']url["']\s*,\s*["']bot_token["']\s*\)""")
        for name in ("engine.py", "service.py", "sender.py", "secrets.py", "dispatcher.py", "store.py", "api.py", "runtime.py"):
            self.assertIsNone(pat.search((SRC / name).read_text()), name)
        monolith = Path(__file__).resolve().parents[3] / "src" / "streamscope" / "notify.py"
        if monolith.is_file():
            self.assertIsNone(pat.search(monolith.read_text()), "notify.py")

    def test_secret_fields_cover_email(self):
        self.assertEqual(SECRET_FIELDS, ("url", "bot_token", "password", "client_secret"))


if __name__ == "__main__":
    unittest.main()
