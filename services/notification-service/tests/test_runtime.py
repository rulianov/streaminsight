"""Lease loop, hand-over on SIGTERM, lost Lease, fenced dispatcher, signal handlers that survive a framework replacing them (cycle 13 lesson F-10)."""
from __future__ import annotations

import os
import signal
import threading
import time
import unittest

from notification_service.feeds import Feeds
from notification_service.runtime import Runtime
from notification_service.shutdown import Shutdown
from .sigprobe import needs_self_signals

from .fakes import FakeKube, FakeSource
from .helpers import NS, Harness, make_cfg, needs_db, settings


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class Replica:
    def __init__(self, h: Harness, name: str, lost=None) -> None:
        self.h = h
        self.cfg = make_cfg(h.schema, POD_NAME=name, NT_LEASE_RENEW_S="0.1", NT_LEASE_RETRY_S="0.1", NT_LEASE_DURATION_S="1.5", NT_DRAIN_S="4", NT_TICK_S="0.05")
        self.lost: list[str] = []
        self.feeds = Feeds()
        self.rt = Runtime(self.cfg, h.store, h.kube, h.metrics, self.feeds, {"alarm": FakeSource(), "health": FakeSource()}, h.webhooks,
                          on_lost=self.lost.append, start_background=False, send=h.send)
        self.stop = threading.Event()
        self.shutdown = Shutdown(self.stop, self.rt.drain)


@needs_db
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(start=False)
        self.addCleanup(self.h.close)

    def holder(self):
        lease = self.h.kube.get_lease(NS, "notification-service")
        return (lease or {}).get("spec", {}).get("holderIdentity")

    def test_one_leader_one_standby_and_a_clean_hand_over(self):
        a, b = Replica(self.h, "pod-a"), Replica(self.h, "pod-b")
        a.rt.start()
        self.assertTrue(wait_for(lambda: a.rt.active))
        b.rt.start()
        time.sleep(0.5)
        self.assertTrue(a.rt.active and not b.rt.active)
        self.assertEqual(self.holder(), "pod-a")
        self.assertEqual(self.h.store.leader_info()["epoch"], 1)
        started = time.monotonic()
        a.shutdown.trigger("SIGTERM")                                            # rollout
        self.assertTrue(a.shutdown.done.wait(5))
        self.assertIsNone(self.holder())                                         # holder cleared at once, no waiting for the expiry
        self.assertTrue(wait_for(lambda: b.rt.active, 3))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(self.h.store.leader_info(), {**self.h.store.leader_info(), "epoch": 2, "holder": "pod-b"})
        self.assertEqual(a.lost, [])                                             # a graceful stop is not a lost Lease
        b.shutdown.trigger("SIGTERM")
        b.shutdown.done.wait(5)

    def test_the_lease_is_renewed_while_draining(self):
        a = Replica(self.h, "pod-a")
        a.rt.start()
        self.assertTrue(wait_for(lambda: a.rt.active))
        self.h.notifier.save(settings())
        # a send that takes longer than the lease duration: the standby must not take over before the sender is done
        release = threading.Event()
        from notification_service.nats_source import Delivered
        sender = a.rt.dispatcher.sender
        orig = sender.send

        def slow(url, payload, timeout=10):
            release.wait(3)
            return orig(url, payload)
        sender.send = slow
        from .fakes import recorded
        a.rt.dispatcher.sources["alarm"].push("si.v1.alarm.recorded", recorded(1, time.time()))
        self.assertTrue(wait_for(lambda: self.h.store.q("SELECT state FROM deliveries") == [("sending",)]))
        b = Replica(self.h, "pod-b")
        b.rt.start()
        a.shutdown.trigger("SIGTERM")
        time.sleep(1.8)                                                          # > lease duration (1.5 s) with the send still in flight (drain limit 4 s)
        self.assertEqual(self.holder(), "pod-a")
        self.assertFalse(b.rt.active)
        release.set()
        self.assertTrue(a.shutdown.done.wait(5))
        self.assertTrue(wait_for(lambda: b.rt.active, 3))
        self.assertEqual(self.h.store.q("SELECT state, last_error FROM deliveries"), [("sent", None)])
        self.assertEqual(self.h.metrics.get("notify_indoubt_total"), 0)
        b.shutdown.trigger("x")
        b.shutdown.done.wait(5)

    def test_a_standby_exits_cleanly_on_sigterm(self):
        a, b = Replica(self.h, "pod-a"), Replica(self.h, "pod-b")
        a.rt.start()
        wait_for(lambda: a.rt.active)
        b.rt.start()
        b.shutdown.trigger("SIGTERM")
        self.assertTrue(b.shutdown.done.wait(3))
        self.assertEqual(self.holder(), "pod-a")
        a.shutdown.trigger("x")
        a.shutdown.done.wait(5)

    def test_lost_lease_ends_the_process(self):
        a = Replica(self.h, "pod-a")
        a.rt.start()
        self.assertTrue(wait_for(lambda: a.rt.active))
        lease = self.h.kube.leases[(NS, "notification-service")]                 # somebody else takes it behind our back
        lease["spec"]["holderIdentity"] = "intruder"
        lease["spec"]["renewTime"] = lease["spec"]["renewTime"].replace("Z", "Z")
        self.assertTrue(wait_for(lambda: a.lost == ["lease lost"], 3))
        a.rt.lease_stop.set()
        a.rt.dispatcher.stop_event.set()

    def test_a_fenced_dispatcher_ends_the_process(self):
        a = Replica(self.h, "pod-a")
        a.rt.start()
        self.assertTrue(wait_for(lambda: a.rt.active))
        self.h.store.become_leader("someone-else")                               # another instance bumped the epoch
        self.assertTrue(wait_for(lambda: a.rt.dispatcher.finished.is_set(), 3))
        a.rt.supervise()
        self.assertEqual(a.lost, ["fenced"])
        a.rt.lease_stop.set()

    def test_takeover_failure_keeps_trying(self):
        a = Replica(self.h, "pod-a")
        real = self.h.store.become_leader
        calls = []

        def flaky(holder):
            calls.append(1)
            if len(calls) < 3:
                raise OSError("db down")
            return real(holder)
        self.h.store.become_leader = flaky
        a.rt.start()
        self.assertTrue(wait_for(lambda: a.rt.active, 5))
        self.assertGreaterEqual(len(calls), 3)
        a.shutdown.trigger("x")
        a.shutdown.done.wait(5)


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in self.saved.items()])

    @needs_self_signals
    def test_sigterm_triggers_the_drain_once(self):
        stop, calls = threading.Event(), []
        sd = Shutdown(stop, lambda: calls.append(time.monotonic()))
        sd.install()
        os.kill(os.getpid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGTERM)
        self.assertTrue(sd.done.wait(2))
        self.assertTrue(stop.is_set())
        self.assertEqual(len(calls), 1)

    @needs_self_signals
    def test_a_framework_replacing_the_handler_is_detected_and_repaired(self):
        stop, calls = threading.Event(), []
        sd = Shutdown(stop, lambda: calls.append(1))
        self.assertFalse(sd.install())
        self.assertTrue(sd.handlers_intact())
        seen = []
        signal.signal(signal.SIGTERM, lambda s, f: seen.append(s))               # what kopf (or any library) does after our install
        self.assertFalse(sd.handlers_intact())
        self.assertTrue(sd.install())                                            # reports the replacement and takes the signal back
        self.assertTrue(sd.handlers_intact())
        os.kill(os.getpid(), signal.SIGTERM)
        self.assertTrue(sd.done.wait(2))
        self.assertEqual((seen, calls), ([], [1]))

    def test_drain_errors_still_finish_the_shutdown(self):
        stop = threading.Event()
        sd = Shutdown(stop, lambda: 1 / 0)
        sd.trigger("x")
        self.assertTrue(sd.done.wait(2))


if __name__ == "__main__":
    unittest.main()
