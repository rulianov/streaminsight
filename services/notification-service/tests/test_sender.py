"""Outbox delivery (gate G8 at unit level): parity retries, dead letter, Retry-After, token redaction, test redirect, missing destination, real worker threads."""
from __future__ import annotations

import json
import threading
import time
import unittest

from notification_service.notify_vendored import DeliveryError
from notification_service.sender import redirect_url

from .helpers import SLACK, TEAMS, TOKEN, Harness, needs_db, settings


def last(h: Harness):
    return h.store.q("SELECT state, attempts, last_error, next_at FROM deliveries ORDER BY id DESC LIMIT 1")[0]


@needs_db
class SenderTests(unittest.TestCase):
    def mk(self, **kw):
        h = Harness(**kw)
        self.addCleanup(h.close)
        h.notifier.save(settings())
        return h

    def test_500_500_200_is_sent_on_the_third_attempt(self):
        h = self.mk(fail=[DeliveryError("HTTP 500", retry=True), DeliveryError("HTTP 500", retry=True)])
        h.alarm()
        h.tick(1)
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(last(h)[:2], ("sent", 3))
        self.assertEqual(h.notifier.log[-1]["attempts"], 3)
        self.assertEqual(h.store.stats()["aaaaaaaa"]["sent"], 1)

    def test_three_failures_become_dead_and_are_retried_once_by_hand(self):
        h = self.mk(fail=[DeliveryError("HTTP 500", retry=True)] * 3)
        h.alarm()
        h.tick(1)
        self.assertEqual(h.sent, [])
        state, attempts, error, _ = last(h)
        self.assertEqual((state, attempts, error), ("dead", 3, "HTTP 500"))
        entry = h.notifier.log[-1]
        self.assertEqual((entry["status"], entry["attempts"], entry["error"]), ("failed", 3, "HTTP 500"))
        stats = h.store.stats()["aaaaaaaa"]
        self.assertEqual((stats["sent"], stats["failed"], stats["last_error"]), (0, 1, "HTTP 500"))
        did = h.store.q("SELECT id FROM deliveries")[0][0]
        self.assertTrue(h.store.retry_delivery(did))
        self.assertFalse(h.store.retry_delivery(did + 1))
        h.drain_outbox()
        h.drain_outbox()
        self.assertEqual(len(h.sent), 1)                                          # exactly once
        self.assertEqual(last(h)[:2], ("sent", 1))
        self.assertFalse(h.store.retry_delivery(did))                             # a sent delivery cannot be retried

    def test_a_dead_channel_does_not_block_the_other_channel(self):
        h = Harness()
        self.addCleanup(h.close)
        cfg = settings(channels=["aaaaaaaa", "bbbbbbbb"])
        cfg["channels"].append({"id": "bbbbbbbb", "type": "teams", "name": "T", "url": TEAMS})
        h.notifier.save(cfg)
        h.alarm()
        h.dispatcher.step()
        calls = []

        def send(url, payload, timeout=10):
            calls.append(url)
            if url == SLACK:
                raise DeliveryError("HTTP 500", retry=True)
            return "ok"
        h.sender.send = send
        h.drain_outbox()
        states = dict(h.store.q("SELECT channel_id, state FROM deliveries"))
        self.assertEqual(states, {"aaaaaaaa": "dead", "bbbbbbbb": "sent"})

    def test_non_retryable_failure_is_failed_after_one_attempt(self):
        h = self.mk(fail=[DeliveryError("HTTP 400: nope", retry=False)])
        h.alarm()
        h.tick(1)
        self.assertEqual(last(h)[:3], ("failed", 1, "HTTP 400: nope"))

    def test_retry_after_is_honoured_and_capped(self):
        h = self.mk(fail=[DeliveryError("HTTP 429", retry=True, retry_after=3)])
        h.alarm()
        h.dispatcher.step()
        calls = []
        orig = h.sender.send

        def send(url, payload, timeout=10):
            calls.append(h.now + h.skew)
            return orig(url, payload)
        h.sender.send = send
        h.drain_outbox()
        self.assertEqual(len(calls), 2)
        self.assertAlmostEqual(calls[1] - calls[0], 3.0, delta=0.5)
        h2 = self.mk(fail=[DeliveryError("HTTP 429", retry=True, retry_after=900)])
        h2.alarm()
        h2.dispatcher.step()
        times = []
        o2 = h2.sender.send
        h2.sender.send = lambda url, payload, timeout=10: (times.append(h2.now + h2.skew), o2(url, payload))[1]
        h2.drain_outbox()
        self.assertAlmostEqual(times[1] - times[0], 60.0, delta=0.5)

    def test_head_of_line_waits_for_its_retry(self):
        h = self.mk(fail=[DeliveryError("HTTP 500", retry=True)])
        h.alarm()
        h.dispatcher.step()
        h.alarm(stream="second")
        h.dispatcher.step()
        order = []
        orig = h.sender.send
        h.sender.send = lambda url, payload, timeout=10: (order.append(payload["text"]), orig(url, payload))[1]
        h.drain_outbox()
        self.assertEqual(len(order), 3)
        self.assertIn("hbo", order[0])
        self.assertIn("hbo", order[1])                                            # the retry goes first, then the next delivery
        self.assertIn("second", order[2])

    def test_extended_policy_keeps_trying_for_an_hour(self):
        h = self.mk(fail=[DeliveryError("HTTP 500", retry=True)] * 6, NT_RETRY="extended")
        h.alarm()
        h.tick(1)
        self.assertEqual(last(h)[:2], ("sent", 7))
        h2 = self.mk(fail=[DeliveryError("HTTP 500", retry=True)] * 60, NT_RETRY="extended")
        h2.alarm()
        h2.tick(1)
        self.assertEqual(last(h2)[0], "dead")
        self.assertGreaterEqual(h2.skew, 3600 - 300)

    def test_token_is_redacted_in_log_api_and_stdout(self):
        import io
        import contextlib
        from notification_service import log as logmod
        h = self.mk()
        h.notifier.save({**settings(), "channels": [{"id": "aaaaaaaa", "type": "telegram", "name": "TG", "bot_token": TOKEN, "chat_id": "-100"}]}, h.notifier.revision)
        h.fail = [DeliveryError(f"HTTP 401: bad {TOKEN} token", retry=False)]
        buf = io.StringIO()
        logmod.QUIET = False
        try:
            with contextlib.redirect_stdout(buf):
                h.alarm()
                h.tick(1)
        finally:
            logmod.QUIET = True
        self.assertNotIn(TOKEN, buf.getvalue())
        self.assertNotIn(TOKEN, json.dumps(h.notifier.public()))
        self.assertNotIn(TOKEN, json.dumps(h.store.q("SELECT * FROM deliveries"), default=str))
        self.assertIn("<token>", h.notifier.log[-1]["error"])

    def test_telegram_url_is_built_from_the_secret_and_equals_render(self):
        from notification_service.notify_vendored import render
        h = self.mk()
        h.notifier.save({**settings(), "channels": [{"id": "aaaaaaaa", "type": "telegram", "name": "TG", "bot_token": TOKEN, "chat_id": "-100", "thread_id": 4}]},
                        h.notifier.revision)
        h.alarm()
        h.tick(1)
        url, payload = h.sent[0]
        d = h.store.q("SELECT body, cfg_snapshot FROM deliveries")[0]
        snap = d[1]
        expected_url, expected_payload = render({**snap["channel"], "bot_token": TOKEN}, snap["items"], snap["cfg"])
        self.assertEqual(url, expected_url)
        self.assertEqual(d[0], json.dumps(expected_payload))                       # G3: stored body == render output of the stored inputs
        self.assertEqual(json.dumps(payload), d[0])

    def test_missing_secret_is_dead_with_a_clear_error(self):
        h = self.mk()
        h.alarm()
        h.dispatcher.step()
        h.kube.secrets[("streaminsight-staging", h.cfg.secret_name)]["data"].clear()
        h.secrets.data.clear()
        h.drain_outbox()
        self.assertEqual(h.sent, [])
        self.assertEqual(last(h)[0], "failed")
        self.assertEqual(last(h)[2], "destination is not configured")

    def test_test_mode_redirect_keeps_path_and_query(self):
        self.assertEqual(redirect_url(TEAMS, "http://mock.ns.svc:8080"), "http://mock.ns.svc:8080/workflows/abc/triggers/manual/paths/invoke?sig=SECRETSIG")
        self.assertEqual(redirect_url("https://api.telegram.org/bot1:x/sendMessage", "http://m:1"), "http://m:1/bot1:x/sendMessage")
        h = self.mk(NT_TEST_MODE="true", NT_TEST_REDIRECT="http://mock.ns.svc:8080/")
        h.alarm()
        h.tick(1)
        self.assertEqual(h.sent[0][0], "http://mock.ns.svc:8080/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX")

    def test_real_worker_threads_send_and_exit_on_stop(self):
        h = Harness()
        self.addCleanup(h.close)
        h.notifier.save(settings())
        from notification_service.sender import Sender
        sender = Sender(h.cfg, h.store, h.secrets, h.dispatcher.epoch, h.metrics, send=h.send)
        h.alarm()
        h.dispatcher.step()
        sender.ensure_workers()
        for _ in range(100):
            if h.sent:
                break
            time.sleep(0.05)
        self.assertEqual(len(h.sent), 1)
        self.assertTrue(sender.stop(5))
        self.assertTrue(all(not t.is_alive() for t in sender.threads.values()))


if __name__ == "__main__":
    unittest.main()
