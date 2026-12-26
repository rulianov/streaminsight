"""2.6.0: /api/webhooks on PostgreSQL and the Secret. Nothing is sent over the network (the transport is replaced)."""
from __future__ import annotations

import json
import threading
import unittest

from streamscope import webhooks

from notification_service.api import Context, serve_http
from notification_service.webhook_store import PgWebhooks, silence

from .helpers import NS, Harness, needs_db, settings
from .test_api import request

SECRET = "example-signing-secret-1234"
URL = "https://alarms.example.org/hooks/si-abcd"


@needs_db
class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.sent: list[tuple[str, bytes, dict]] = []
        self.fail: list[str] = []

        def transport(url, body, headers):
            if self.fail:
                raise webhooks.SendError(self.fail.pop(0))
            self.sent.append((url, body, headers))
            return "HTTP 204"

        self.transport = transport
        self.server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: [], clock=lambda: self.h.now,
                                            known=lambda sid: sid == "one", transport=transport))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        webhooks._TESTS.clear()

    def call(self, method, path, body=None):
        status, _, data = request(self.server.server_port, method, path, body)
        return status, data

    def secret(self):
        return self.h.kube.read_secret(NS, self.h.cfg.secret_name)[0]

    def test_api_secrets_delivery_and_restart(self):
        status, made = self.call("POST", "/api/webhooks", {"name": "NOC", "url": URL, "secret": SECRET, "delay_s": 0})
        self.assertEqual(status, 201, made)
        hid = made["id"]
        self.assertEqual((made["address"], made["secret_set"]), ("https://alarms.example.org/…abcd", True))
        self.assertEqual(self.secret(), {f"{hid}.target": URL, f"{hid}.hmac": SECRET})
        row = json.dumps(self.h.store.q("SELECT doc FROM webhooks"))
        self.assertNotIn(SECRET, row)
        self.assertNotIn("si-abcd", row)
        self.h.notifier.save(settings())                          # saving destinations keeps the webhook keys
        self.assertIn(f"{hid}.hmac", self.secret())
        self.assertEqual(self.call("PUT", f"/api/webhooks/{hid}", {"name": "Control", "url": ""})[1]["name"], "Control")
        self.assertEqual(self.call("POST", f"/api/webhooks/{hid}/test", {}), (200, {"ok": True, "detail": "HTTP 204"}))
        self.sent.clear()

        streams = [{"id": "one", "name": "One", "enabled": True, "status": "running",
                    "channel": {"state": "down", "since": None, "cause": "NO_SIGNAL", "sentence": "No signal", "recovering": False}}]

        def dispatch():
            d = webhooks.Dispatch(PgWebhooks(self.h.store, self.h.webhooks, lambda: self.h.now, self.h.dispatcher.epoch),
                                  lambda: streams, silence(self.h.store, None), clock=lambda: self.h.now, threaded=False,
                                  transport=self.transport)
            d.started = 0.0
            return d

        self.fail = ["HTTP 500"]
        dispatch().tick()
        self.assertEqual(self.sent, [])
        self.h.now += 10
        d = dispatch()                                            # a new leader: the queue and what was reported are stored
        d.tick()
        d.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(json.loads(self.sent[0][1])["state"], "down")
        status = self.call("GET", "/api/webhooks")[1]["webhooks"][0]["status"]
        self.assertEqual((status["delivered"], status["queued"], status["last_error"]), (1, 0, ""))
        self.assertEqual(self.call("DELETE", f"/api/webhooks/{hid}"), (200, {"deleted": True}))
        self.assertNotIn(f"{hid}.hmac", self.secret())
        self.assertEqual(self.call("DELETE", f"/api/webhooks/{hid}")[0], 404)
        self.assertEqual(self.call("PUT", "/api/nothing", {})[0], 404)

    def test_fenced_leader_queues_nothing(self):
        from notification_service.store import FencedError
        with self.assertRaises(FencedError):
            PgWebhooks(self.h.store, self.h.webhooks, lambda: self.h.now, self.h.dispatcher.epoch - 1).commit({}, [])

    def test_mute_silences(self):
        self.h.store.add_mute({"id": "m", "stream_id": "one", "start": self.h.now, "end": self.h.now + 60, "reason": ""}, self.h.now)
        silent = silence(self.h.store, None)
        self.assertEqual((silent("one", self.h.now), silent("one", self.h.now + 61), silent("two", self.h.now)), (True, False, False))


if __name__ == "__main__":
    unittest.main()
