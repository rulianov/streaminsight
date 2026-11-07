"""Feed merge (design 4): record flip, stale legacy feed frozen, stale probe -> restarting, KV not ready; engine deviations (snapshot time, frozen, warm take-over)."""
from __future__ import annotations

import unittest

from notification_service.engine import Engine, State
from notification_service.feeds import Feeds, FeedUnavailable

from .fakes import cr


class Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


def legacy_entry(clock, last, status="running", polled=None, **kw):
    return {"id": "x", "name": "Legacy Name", "enabled": True, "status": status, "last_packet_at": last, "engine_hint": "legacy", "origin": "legacy",
            "polled_at": clock.now if polled is None else polled, **kw}


def probe_entry(clock, last, status="running", published=None, **kw):
    return {"id": "x", "name": "Probe Name", "enabled": True, "status": status, "last_packet_at": last, "engine_hint": "probe", "active": True, "shadow": False,
            "published_at": clock.now if published is None else published, "pod_uid": "u1", **kw}


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.c = Clock()
        self.f = Feeds(10.0, 10.0, self.c)
        self.f.set_crs([cr("ls-a", "a"), cr("ls-b", "b", record="probe", engine="probe"), cr("ls-c", "c", record="probe", engine="legacy"), cr("ls-d", "d", enabled=False)])
        self.f.set_kv(True, True)
        self.f.on_bridge({"polled_at": self.c.now, "ok": True, "count": 3})

    def by_id(self):
        return {s["id"]: s for s in self.f.streams()}

    def test_legacy_record_uses_the_bridge_entry_and_snapshot_time(self):
        self.f.on_state("ls-a", legacy_entry(self.c, self.c.now - 1))
        s = self.by_id()["a"]
        self.assertEqual((s["status"], s["snapshot_at"], s["name"]), ("running", self.c.now, "Legacy Name"))
        self.assertTrue(s["enabled"])

    def test_record_probe_uses_the_probe_entry_and_ignores_legacy_and_shadow(self):
        self.f.on_state("ls-b", legacy_entry(self.c, self.c.now))
        self.assertEqual(self.by_id()["b"]["status"], "restarting")                  # a legacy entry under a probe CR is not a probe entry
        self.f.on_state("ls-b", probe_entry(self.c, self.c.now, shadow=True))
        self.assertEqual(self.by_id()["b"]["status"], "restarting")
        self.f.on_state("ls-b", probe_entry(self.c, self.c.now, active=False))
        self.assertEqual(self.by_id()["b"]["status"], "restarting")
        self.f.on_state("ls-b", probe_entry(self.c, self.c.now - 0.5))
        s = self.by_id()["b"]
        self.assertEqual((s["status"], s["name"], s["snapshot_at"]), ("running", "Probe Name", self.c.now))

    def test_stale_or_missing_probe_entry_is_restarting(self):
        self.assertEqual(self.by_id()["b"]["status"], "restarting")
        self.f.on_state("ls-b", probe_entry(self.c, self.c.now - 1, published=self.c.now))
        self.c.now += 11                                                                # published_at is now 11 s old
        self.f.on_bridge({"polled_at": self.c.now, "ok": True, "count": 3})
        s = self.by_id()["b"]
        self.assertEqual(s["status"], "restarting")
        self.assertEqual(s["snapshot_at"], self.c.now)

    def test_record_probe_without_engine_probe_is_legacy_record(self):
        self.f.on_state("ls-c", legacy_entry(self.c, self.c.now))
        self.assertEqual(self.by_id()["c"]["status"], "running")

    def test_stale_legacy_feed_freezes_legacy_sources_but_not_probe_sources(self):
        self.f.on_state("ls-a", legacy_entry(self.c, self.c.now))
        self.f.on_state("ls-b", probe_entry(self.c, self.c.now))
        self.c.now += 11
        self.f.on_state("ls-b", probe_entry(self.c, self.c.now))
        out = self.by_id()
        self.assertTrue(out["a"].get("frozen"))
        self.assertEqual(out["b"]["status"], "running")
        self.f.on_bridge({"polled_at": self.c.now, "ok": False, "error": "boom"})
        self.f.on_state("ls-a", legacy_entry(self.c, self.c.now))
        self.assertTrue(self.by_id()["a"].get("frozen"))                                 # ok=false counts as stale
        self.f.on_bridge({"polled_at": self.c.now, "ok": True})
        self.assertNotIn("frozen", self.by_id()["a"])

    def test_missing_or_old_legacy_entry_is_frozen(self):
        self.assertTrue(self.by_id()["a"].get("frozen"))
        self.f.on_state("ls-a", legacy_entry(self.c, self.c.now, polled=self.c.now - 30))
        self.assertTrue(self.by_id()["a"].get("frozen"))

    def test_disabled_cr(self):
        self.f.on_state("ls-d", legacy_entry(self.c, self.c.now))
        self.assertFalse(self.by_id()["d"]["enabled"])

    def test_unavailable_until_crs_and_kv_are_ready(self):
        f = Feeds(10.0, 10.0, self.c)
        with self.assertRaises(FeedUnavailable):
            f.streams()
        f.set_crs([cr("ls-a", "a")])
        with self.assertRaises(FeedUnavailable):
            f.streams()
        f.set_kv(True, True)
        self.assertEqual(len(f.streams()), 1)
        f.set_kv(True, False)                                                            # NATS drops: tolerated for the grace, then unavailable
        self.assertEqual(len(f.streams()), 1)
        self.c.now += 11
        with self.assertRaises(FeedUnavailable):
            f.streams()
        f.set_kv(True, True)
        f.set_crs([cr("ls-a", "a")])
        self.assertEqual(len(f.streams()), 1)

    def test_cr_list_goes_stale(self):
        self.c.now += 61
        with self.assertRaises(FeedUnavailable):
            self.f.streams()

    def test_a_flip_keeps_the_source_id_stable(self):
        self.f.on_state("ls-a", legacy_entry(self.c, self.c.now))
        before = self.by_id()["a"]
        self.f.set_crs([cr("ls-a", "a", record="probe", engine="probe")])
        self.f.on_state("ls-a", probe_entry(self.c, self.c.now, id="a"))
        after = self.by_id()["a"]
        self.assertEqual((before["id"], after["id"]), ("a", "a"))
        self.assertEqual(after["status"], "running")


class EngineWithFeed(unittest.TestCase):
    def rule(self):
        return {"enabled": True, "instance_name": "i", "public_url": "", "input_down_after_s": 10, "group_window_s": 0, "max_per_minute": 60, "heartbeat_url": "",
                "heartbeat_interval_s": 60,
                "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "enabled": True}],
                "rules": [{"id": "r1", "name": "R", "enabled": True, "channels": ["aaaaaaaa"], "inputs": [], "alarms": False, "priorities": [], "codes": [],
                           "input_state": True, "health": False, "health_min_severity": "warning", "resolved": True, "repeat_window_s": 0, "repeat_digest": True}]}

    def make(self, items, state=None):
        now = {"t": 1000.0}
        e = Engine(state, streams=lambda: items, clock=lambda: now["t"], default_instance="h")
        e.set_settings(self.rule())
        return e, now, items

    def test_freshness_uses_the_snapshot_time_not_the_service_clock(self):
        # the entry is 4 s old when read (poll + KV latency); the packet was 1 s before the snapshot: still good
        e, now, items = self.make([{"id": "a", "name": "A", "enabled": True, "status": "running", "last_packet_at": 996.0, "snapshot_at": 997.0}])
        for _ in range(30):
            now["t"] += 2
            items[0].update(last_packet_at=now["t"] - 4.0, snapshot_at=now["t"] - 3.0)
            e.tick()
        self.assertFalse(e.state.inputs["a"]["down"])
        # without snapshot_at the same data would be 4 s old against the service clock: down
        e2, now2, items2 = self.make([{"id": "a", "name": "A", "enabled": True, "status": "running", "last_packet_at": 1000.0}])
        for _ in range(30):
            now2["t"] += 2
            items2[0]["last_packet_at"] = now2["t"] - 4.0
            e2.tick()
        self.assertTrue(e2.state.inputs["a"]["down"])

    def test_frozen_sources_keep_their_state_and_decide_nothing(self):
        e, now, items = self.make([{"id": "a", "name": "A", "enabled": True, "status": "running", "last_packet_at": None}])
        for _ in range(25):
            now["t"] += 2
            e.tick()
        self.assertTrue(e.state.inputs["a"]["down"])
        count = len(e.take_deliveries())
        items[:] = [{"id": "a", "name": "A", "frozen": True}]
        for _ in range(60):
            now["t"] += 2
            e.tick()
        self.assertTrue(e.state.inputs["a"]["down"])                     # not restored, not dropped, nothing new
        self.assertEqual(e.take_deliveries(), [])
        self.assertEqual(count, 1)

    def test_warm_takeover_has_no_start_up_grace_and_no_second_down(self):
        item = {"id": "a", "name": "A", "enabled": True, "status": "running", "last_packet_at": None}
        e, now, items = self.make([item])
        for _ in range(20):
            now["t"] += 2
            e.tick()
        # cold start: grace of 30 s from creation, so the first "down" comes after 30 s
        self.assertTrue(e.state.inputs["a"]["down"])
        self.assertEqual(len(e.take_deliveries()), 1)
        # take-over: the state is loaded (down, down_since) -> no repeat
        warm = State(inputs={k: dict(v) for k, v in e.state.inputs.items()}, names=dict(e.state.names), active=set(e.state.active))
        e2, now2, _ = self.make([item], warm)
        now2["t"] = now["t"] + 5
        for _ in range(10):
            now2["t"] += 2
            e2.tick()
        self.assertEqual(e2.take_deliveries(), [])
        # a new source on a warm take-over is not delayed by the grace
        e3, now3, items3 = self.make([item, {"id": "n", "name": "N", "enabled": True, "status": "running", "last_packet_at": None}], warm)
        self.assertFalse(e3.cold)
        for _ in range(8):
            now3["t"] += 2
            e3.tick()
        self.assertTrue(e3.state.inputs["n"]["down"])

    def test_cold_start_grace(self):
        e, now, items = self.make([{"id": "a", "name": "A", "enabled": True, "status": "running", "last_packet_at": None}])
        for _ in range(10):
            now["t"] += 2
            e.tick()
        self.assertFalse(e.state.inputs["a"]["down"])                    # 20 s < 30 s grace


if __name__ == "__main__":
    unittest.main()
