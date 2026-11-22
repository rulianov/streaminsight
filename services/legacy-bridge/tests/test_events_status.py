"""Cycle 10 (1.3.0): the `events` table spec (si.v1.health.event) through the unchanged generic tailer, and the `status` mode (legacy /api/status -> KV SOURCE_STATE)."""
from __future__ import annotations

import json
import sys
import unittest
import uuid
from pathlib import Path

from legacy_bridge.config import Config
from legacy_bridge.metrics import Metrics
from legacy_bridge.state import MemoryState, State
from legacy_bridge.status import StatusBridge, cap_value, cr_name
from legacy_bridge.tables import EVENTS, spec_for

from .helpers import Clock, LegacyDb, check_schema, make_bridge

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "api" / "events" / "health.event.schema.json").read_text())


def setup(**env):
    legacy = LegacyDb()
    states = MemoryState()
    states.create(State(900.0, 0, 0.0))
    bridge, pub, _, clock = make_bridge(legacy, Clock(5000.0), states, spec=EVENTS, BRIDGE_TABLES="events", **env)
    return legacy, bridge, pub, states


class EventsTable(unittest.TestCase):
    def test_a_row_becomes_one_schema_valid_health_event(self):
        legacy, bridge, pub, _ = setup()
        rid = legacy.event("warning", "disk", "DISK_LOW", "Captures volume: 8% free", ts=1000.25)
        self.assertEqual(bridge.run_pass(), 1)
        [msg] = pub.messages
        env = json.loads(msg.payload)
        self.assertEqual(msg.subject, "si.v1.health.event")
        self.assertEqual(msg.msg_id, f"legacy-core/events/{rid}/1000.25")
        self.assertEqual(env["id"], str(uuid.uuid5(uuid.NAMESPACE_URL, msg.msg_id)))
        self.assertEqual((env["schema"], env["v"], env["ts"], env["source_id"]), ("si.health.event", 1, 1000.25, "disk"))
        self.assertEqual({k: env["data"][k] for k in ("origin", "legacy_id", "severity", "source", "code", "message")},
                         {"origin": "legacy", "legacy_id": rid, "severity": "warning", "source": "disk", "code": "DISK_LOW", "message": "Captures volume: 8% free"})
        self.assertEqual(check_schema(env, SCHEMA), [])

    def test_no_backfill_cursor_and_redelivery(self):
        legacy, bridge, pub, states = setup()
        legacy.event(ts=800.0)                                       # older than window_start_ts (900): never published
        legacy.event("info", "kernel", "SERVICE_START", "started", ts=1000.0)
        self.assertEqual(bridge.run_pass(), 1)
        self.assertEqual(bridge.run_pass(), 0)
        legacy.event("info", "disk", "DISK_LOW_OK", "Recovered", ts=1001.0)
        self.assertEqual(bridge.run_pass(), 1)
        self.assertEqual([json.loads(m.payload)["data"]["code"] for m in pub.messages], ["SERVICE_START", "DISK_LOW_OK"])
        self.assertEqual(len({m.msg_id for m in pub.messages}), 2)

    def test_registered_and_config(self):
        self.assertIs(spec_for("events"), EVENTS)
        self.assertEqual(Config.from_env({"BRIDGE_TABLES": "events"}).kv_key, "events")
        self.assertFalse(Config.from_env({"BRIDGE_TABLES": "events"}).status_mode)

    def test_the_consumer_decodes_what_the_bridge_publishes(self):
        legacy, bridge, pub, _ = setup()
        legacy.event("critical", "kernel", "OOM_KILL", "killed", ts=1002.0)
        bridge.run_pass()
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "notification-service" / "src"))
        try:
            from notification_service.dispatcher import decode_health
            from notification_service.nats_source import Delivered
        except Exception as exc:                                     # noqa: BLE001
            self.skipTest(f"notification_service not importable: {exc}")
        rec, key = decode_health(Delivered("si.v1.health.event", 1, pub.messages[0].payload))
        self.assertEqual((rec["severity"], rec["code"], rec["source"], rec["ts"]), ("critical", "OOM_KILL", "kernel", 1002.0))
        self.assertTrue(key.startswith("health:"))


class FakeKv:
    def __init__(self) -> None:
        self.puts: list[tuple[str, str, bytes]] = []
        self.fail = False

    def kv_put(self, bucket: str, key: str, value: bytes) -> None:
        if self.fail:
            raise RuntimeError("nats down")
        self.puts.append((bucket, key, value))

    def last(self, bucket: str, key: str) -> dict:
        return json.loads([v for b, k, v in self.puts if (b, k) == (bucket, key)][-1])


class FakeStatus:
    def __init__(self, items) -> None:
        self.items, self.fail = items, None

    def fetch(self):
        if self.fail:
            raise self.fail
        return self.items


class FakeCrs:
    def __init__(self, names=()) -> None:
        self.names, self.fail, self.calls = set(names), False, 0

    def probe_records(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("forbidden")
        return set(self.names)


def item(sid, status="running", last=100.0, **kw):
    return {"id": sid, "name": sid.upper(), "enabled": True, "status": status, "last_packet_at": last, "passphrase_set": False, "metrics": {"bitrate_bps": 5.0}, **kw}


def status_bridge(items, crs=None, clock=None, **env):
    cfg = Config.from_env({"BRIDGE_TABLES": "status", "BRIDGE_VERSION": "1.3.0-test", **env})
    kv, src, crs = FakeKv(), FakeStatus(items), crs or FakeCrs()
    clock = clock or Clock(2000.0)
    return StatusBridge(cfg, kv, src, crs, Metrics("bridge_"), clock), kv, src, crs, clock


class StatusMode(unittest.TestCase):
    def test_config(self):
        c = Config.from_env({"BRIDGE_TABLES": "status"})
        self.assertTrue(c.status_mode and not c.ts_mode)
        self.assertEqual((c.kv_key, c.state_bucket, c.status_poll_s, c.cr_poll_s, c.value_max_bytes), ("status", "SOURCE_STATE", 2.0, 10.0, 65536))
        for bad in ("status,alarms", "alarms,status", "status,metrics"):
            with self.assertRaises(ValueError):
                Config.from_env({"BRIDGE_TABLES": bad})

    def test_one_entry_per_source_under_the_cr_name_and_a_heartbeat(self):
        b, kv, _, _, clock = status_bridge([item("hbo"), item("ÉSPN 1"), {"name": "no id"}])
        self.assertEqual(b.run_pass(), 2)
        e = kv.last("SOURCE_STATE", cr_name("hbo"))
        self.assertEqual((e["id"], e["status"], e["engine_hint"], e["origin"], e["polled_at"], e["producer"]), ("hbo", "running", "legacy", "legacy", 2000.0, "legacy-bridge@1.3.0-test"))
        self.assertEqual(e["last_packet_at"], 100.0)
        self.assertIn(("SOURCE_STATE", cr_name("ÉSPN 1")), [(bk, k) for bk, k, _ in kv.puts])
        hb = kv.last("SI_LEGACY_BRIDGE", "status")
        self.assertEqual((hb["ok"], hb["count"], hb["polled_at"], hb["error"]), (True, 2, 2000.0, None))

    def test_cr_name_equals_the_registry_original(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "source-registry" / "src"))
        try:
            from source_registry.crmap import cr_name as original
        except Exception as exc:                                     # noqa: BLE001
            self.skipTest(f"source_registry not importable: {exc}")
        for sid in ("hbo", "SPORTS1-VVC", "Ünï cödé 日本", "a" * 300, "---", "x_y.z", "la/SPORTS1-VVC", "0", "LA/SPORTS1  VVC"):
            self.assertEqual(cr_name(sid), original(sid), sid)

    def test_sources_with_a_probe_record_are_skipped(self):
        b, kv, _, crs, _ = status_bridge([item("hbo"), item("sports1")], FakeCrs({cr_name("sports1")}))
        self.assertEqual(b.run_pass(), 1)
        self.assertEqual([k for bk, k, _ in kv.puts if bk == "SOURCE_STATE"], [cr_name("hbo")])
        self.assertEqual(b.skipped_probe, 1)
        crs.names = set()                                            # flipped back: picked up at the next CR refresh (10 s)
        b.clock.t += 5
        b.run_pass()
        self.assertEqual(b.skipped_probe, 1)
        b.clock.t += 6
        b.run_pass()
        self.assertEqual(b.skipped_probe, 0)

    def test_fail_closed_until_the_cr_list_works(self):
        crs = FakeCrs()
        crs.fail = True
        b, kv, _, _, clock = status_bridge([item("hbo")], crs)
        self.assertEqual(b.run_pass(), 0)
        self.assertEqual([x for x in kv.puts if x[0] == "SOURCE_STATE"], [])
        hb = kv.last("SI_LEGACY_BRIDGE", "status")
        self.assertFalse(hb["ok"])
        self.assertIn("LiveSource list", hb["error"])
        crs.fail = False
        clock.t += 11
        self.assertEqual(b.run_pass(), 1)
        self.assertTrue(kv.last("SI_LEGACY_BRIDGE", "status")["ok"])
        crs.fail = True                                              # later failures keep the last known set
        clock.t += 11
        self.assertEqual(b.run_pass(), 1)

    def test_legacy_down_writes_a_failed_heartbeat_and_no_entries(self):
        b, kv, src, _, clock = status_bridge([item("hbo")])
        b.run_pass()
        puts = len(kv.puts)
        src.fail = TimeoutError("timed out")
        clock.t += 2
        self.assertEqual(b.run_pass(), 0)
        hb = kv.last("SI_LEGACY_BRIDGE", "status")
        self.assertEqual((hb["ok"], hb["count"], hb["polled_at"]), (False, 0, 2002.0))
        self.assertIn("TimeoutError", hb["error"])
        self.assertEqual(len(kv.puts), puts + 1)                     # only the heartbeat
        self.assertIn("TimeoutError", b.last_error)
        self.assertTrue(b.last_pass_at)

    def test_nats_down_does_not_raise(self):
        b, kv, _, _, _ = status_bridge([item("hbo")])
        kv.fail = True
        self.assertEqual(b.run_pass(), 0)
        self.assertIn("RuntimeError", b.last_error)
        kv.fail = False
        self.assertEqual(b.run_pass(), 1)
        self.assertIsNone(b.last_error)

    def test_value_cap_drops_the_big_fields_first(self):
        big = item("hbo", metrics={"bitrate_bps": 5.0, "pid_packets": {str(i): i for i in range(8000)}, "pes_timing": {"x": "y" * 20000}}, pid_names={str(i): "n" * 20 for i in range(500)})
        raw = cap_value({**big, "engine_hint": "legacy"}, 65536)
        v = json.loads(raw)
        self.assertLessEqual(len(raw), 65536)
        self.assertTrue(v["truncated"])
        self.assertEqual(v["metrics"], {"bitrate_bps": 5.0})
        self.assertNotIn("pid_names", v)
        self.assertEqual(v["status"], "running")
        small = cap_value({"id": "a", "metrics": {"pid_packets": {"1": 1}}}, 65536)
        self.assertNotIn("truncated", json.loads(small))
        worst = json.loads(cap_value({"id": "a", "metrics": {"other": "z" * 100}}, 50))
        self.assertNotIn("metrics", worst)

    def big(self, sid="hbo"):
        return item(sid, metrics={"bitrate_bps": 5.0, "pid_packets": {str(i): i for i in range(8000)}, "pes_timing": {"x": "y" * 20000}},
                    pid_names={str(i): "n" * 20 for i in range(500)})

    def test_capped_value_moves_the_pid_detail_to_source_detail(self):
        """cycle 23 C3: a large MPTS keeps its PID names and counts (probe contract, detail.kv.schema.json)."""
        b, kv, _, _, _ = status_bridge([self.big(), item("small")])
        self.assertEqual(b.run_pass(), 2)
        name = cr_name("hbo")
        state = kv.last("SOURCE_STATE", name)
        self.assertTrue(state["truncated"])
        self.assertEqual(state["detail"], {"bucket": "SOURCE_DETAIL", "key": name, "published_at": 2000.0})
        detail = kv.last("SOURCE_DETAIL", name)
        self.assertEqual((detail["cr_name"], detail["published_at"], len(detail["metrics"]["pid_packets"]), len(detail["pid_names"])),
                         (name, 2000.0, 8000, 500))
        self.assertEqual(detail["metrics"]["pes_timing"], {"x": "y" * 20000})
        self.assertNotIn(("SOURCE_DETAIL", cr_name("small")), [(bk, k) for bk, k, _ in kv.puts])
        self.assertNotIn("detail", kv.last("SOURCE_STATE", cr_name("small")))
        # same document shape as the probe's (schema shipped with probe-worker)
        schema = Path(__file__).resolve().parents[2] / "probe-worker" / "api" / "events" / "detail.kv.schema.json"
        if schema.is_file():
            allowed = set(json.loads(schema.read_text())["properties"])
            self.assertLessEqual(set(detail), allowed)

    def test_detail_write_failure_never_fails_the_pass_and_can_be_off(self):
        b, kv, _, _, _ = status_bridge([self.big()])
        real = kv.kv_put

        def put(bucket, key, value):
            if bucket == "SOURCE_DETAIL":
                raise RuntimeError("no stream")
            real(bucket, key, value)
        kv.kv_put = put
        self.assertEqual(b.run_pass(), 1)
        self.assertIsNone(b.last_error)
        self.assertTrue(kv.last("SOURCE_STATE", cr_name("hbo"))["truncated"])
        b, kv, _, _, _ = status_bridge([self.big()], BRIDGE_DETAIL_BUCKET="")
        b.run_pass()
        self.assertNotIn("detail", kv.last("SOURCE_STATE", cr_name("hbo")))
        self.assertEqual([bk for bk, _, _ in kv.puts], ["SOURCE_STATE", "SI_LEGACY_BRIDGE"])

    def test_consumer_side_contract(self):
        """What notification-service's Feeds expects from a bridge-fed entry (engine_hint legacy, polled_at) and from the heartbeat."""
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "notification-service" / "src"))
        try:
            from notification_service.feeds import Feeds
        except Exception as exc:                                     # noqa: BLE001
            self.skipTest(f"notification_service not importable: {exc}")
        b, kv, _, _, clock = status_bridge([item("hbo", last=1999.5)])
        b.run_pass()
        feeds = Feeds(10.0, 10.0, clock)
        feeds.set_crs([{"metadata": {"name": cr_name("hbo"), "annotations": {}}, "spec": {"sourceId": "hbo", "name": "HBO", "enabled": True}}])
        feeds.set_kv(True, True)
        feeds.on_state(cr_name("hbo"), kv.last("SOURCE_STATE", cr_name("hbo")))
        feeds.on_bridge(kv.last("SI_LEGACY_BRIDGE", "status"))
        [s] = feeds.streams()
        self.assertEqual((s["id"], s["status"], s["snapshot_at"], s.get("frozen")), ("hbo", "running", 2000.0, None))


if __name__ == "__main__":
    unittest.main()
