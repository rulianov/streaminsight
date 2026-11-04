"""The command subscription on the wire: a real nats-py client (the gateway's role) against Bus + Commands over the fake NATS server."""
from __future__ import annotations

import asyncio
import json
import threading
import unittest

import nats
import nats.errors as errors

from probe_worker.app import cmd_pattern
from probe_worker.bus import Bus, CommandReply

from .fake_nats import FakeNats
from .helpers import wait_until
from .test_commands import Rig as CommandRig


class Requester:
    """Synchronous wrapper around a nats-py client on its own loop thread (what probe-gateway's NatsBus is)."""

    def __init__(self, url: str) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.nc = self.run(nats.connect(url, name="gateway", connect_timeout=2))

    def run(self, coro, timeout: float = 10.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def request(self, subject: str, doc: dict | bytes, headers: dict | None = None, timeout: float = 3.0):
        payload = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        return self.run(self.nc.request(subject, payload, timeout=timeout, headers=headers), timeout + 2)

    def close(self) -> None:
        self.run(self.nc.close())
        self.loop.call_soon_threadsafe(self.loop.stop)


class WireTests(unittest.TestCase):
    def setUp(self):
        self.nats = FakeNats()
        self.rig = CommandRig("la", "LA")
        self.bus = Bus(self.nats.url, "probe-test")
        self.bus.start()
        self.assertTrue(self.bus.wait_connected(5))
        self.gw = Requester(self.nats.url)

    def tearDown(self):
        self.gw.close()
        self.bus.stop(drain_s=0.5)
        self.nats.close()
        self.rig.close()

    def subscribe(self):
        self.bus.subscribe_commands(cmd_pattern("la"), self.rig.commands)

    def test_every_verb_round_trips_with_request_headers(self):
        self.subscribe()
        for verb, args in (("pidstats", {"seconds": 30}), ("capture", {"meta": None, "analyze": False}), ("srt_report", {}), ("state", {}),
                           ("clear_history", {}), ("trigger_disarm", {}), ("in_use", {"path": "/x"})):
            msg = self.gw.request(f"si.v1.probe.cmd.la.{verb}", {"v": 1, "args": args},
                                  {"Si-Request-Id": "r1", "Si-Timeout-Ms": "5000"})
            doc = json.loads(msg.data)
            self.assertTrue(doc["ok"], (verb, doc))

    def test_thumbnail_is_a_binary_reply_with_headers(self):
        self.subscribe()
        msg = self.gw.request("si.v1.probe.cmd.la.thumbnail", {"v": 1, "args": {}}, {"Si-Request-Id": "r", "Si-Timeout-Ms": "5000"})
        self.assertEqual(msg.data, b"\xff\xd8JPEG\xff\xd9")
        self.assertEqual(dict(msg.headers), {"Si-Content-Type": "image/jpeg", "Si-Status": "200", "Si-Header-X-Thumbnail-Age": "2.5",
                                             "Si-Header-X-Thumbnail-Program": "1", "Si-Header-X-Thumbnail-PID": "256"})

    def test_errors_cross_the_wire_with_status_and_text(self):
        self.subscribe()
        self.rig.worker.error = ValueError("input is not running")
        doc = json.loads(self.gw.request("si.v1.probe.cmd.la.pidstats", {"v": 1, "args": {}}).data)
        self.assertEqual(doc, {"ok": False, "status": 400, "error": "input is not running"})
        doc = json.loads(self.gw.request("si.v1.probe.cmd.la.nope", {"v": 1, "args": {}}).data)
        self.assertEqual((doc["status"], doc["error"]), (404, "unknown probe command"))
        doc = json.loads(self.gw.request("si.v1.probe.cmd.la.state", b"junk").data)
        self.assertEqual((doc["status"], doc["error"]), (400, "invalid probe command"))

    def test_no_subscriber_means_no_responders_at_once(self):
        # not active / not subscribed: the server answers status 503 and nats-py raises NoRespondersError
        with self.assertRaises(errors.NoRespondersError):
            self.gw.request("si.v1.probe.cmd.la.state", {"v": 1, "args": {}})

    def test_unsubscribe_stops_answering(self):
        self.subscribe()
        self.gw.request("si.v1.probe.cmd.la.state", {"v": 1, "args": {}})
        self.bus.unsubscribe_commands()
        wait_until(lambda: True)
        with self.assertRaises((errors.NoRespondersError, errors.TimeoutError)):
            self.gw.request("si.v1.probe.cmd.la.state", {"v": 1, "args": {}}, timeout=0.5)

    def test_has_responder_detects_a_second_active_pod(self):
        ask = b'{"v":1,"args":{}}'
        subject = "si.v1.probe.cmd.la.state"
        self.assertFalse(self.bus.has_responder(subject, ask, 0.5))
        other = Bus(self.nats.url, "other")
        other.start()
        self.assertTrue(other.wait_connected(5))
        try:
            other.subscribe_commands(cmd_pattern("la"), lambda s, p, h: CommandReply(b'{"ok":true,"result":{}}'))
            self.assertTrue(self.bus.has_responder(subject, ask, 1.0))
        finally:
            other.stop(drain_s=0.2)

    def test_a_crashing_handler_answers_500(self):
        def crash(subject, payload, headers):
            raise ZeroDivisionError("x")
        self.bus.subscribe_commands(cmd_pattern("la"), crash)
        doc = json.loads(self.gw.request("si.v1.probe.cmd.la.state", {"v": 1, "args": {}}).data)
        self.assertEqual(doc, {"ok": False, "status": 500, "error": "internal error"})

    def test_a_late_reply_is_never_sent(self):
        self.subscribe()
        orig = self.rig.worker.pid_stats

        def slow(seconds):
            import time
            time.sleep(0.9)
            return orig(seconds)
        self.rig.worker.pid_stats = slow
        with self.assertRaises(errors.TimeoutError):
            self.gw.request("si.v1.probe.cmd.la.pidstats", {"v": 1, "args": {}}, {"Si-Timeout-Ms": "100"}, timeout=1.5)
        wait_until(lambda: self.rig.commands.late == 1, what="late counted")

    def test_parallel_requests_use_the_command_pool(self):
        self.subscribe()
        import time
        orig = self.rig.worker.pid_stats

        def slow(seconds):
            time.sleep(0.3)
            return orig(seconds)
        self.rig.worker.pid_stats = slow
        started = time.monotonic()
        results = []

        def go():
            results.append(json.loads(self.gw.request("si.v1.probe.cmd.la.pidstats", {"v": 1, "args": {}}).data)["ok"])
        threads = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(results, [True] * 4)
        self.assertLess(time.monotonic() - started, 1.0)


if __name__ == "__main__":
    unittest.main()
