"""Cycle 8: the `scte35` table spec. Envelopes, schema, Nats-Msg-Id, tail/reset on the scte35 table, sync rows (verbatim data text), split,
config defaults, and the alarms envelopes staying byte-for-byte what 1.0.0 produced."""
from __future__ import annotations

import json
import unittest
import uuid

from legacy_bridge import envelopes
from legacy_bridge.config import Config
from legacy_bridge.resync import ResyncRequest
from legacy_bridge.state import MemoryState, State
from legacy_bridge.tables import ALARMS, SCTE35, spec_for

from .helpers import Clock, LegacyDb, check_schema, load_schema, make_bridge

EVENT = {"timestamp": 1000.5, "command": "splice_insert", "pid": 1010, "crc_ok": True,
         "summary": {"event_id": 7, "pts_time": 90000},
         "detail": {"splice_immediate": False, "out_of_network": True},
         "descriptors": [{"tag": 2, "segmentation_type_hex": "0x34", "segmentation_type": "Provider Placement Opportunity Start"}]}


def setup(**env):
    legacy = LegacyDb()
    states = MemoryState()
    states.create(State(900.0, 0, 0.0))
    bridge, pub, _, clock = make_bridge(legacy, Clock(5000.0), states, spec=SCTE35, BRIDGE_TABLES="scte35", **env)
    return legacy, bridge, pub, states


def events(pub):
    return [json.loads(m.payload) for m in pub.subjects("si.v1.scte35.event")]


class Envelope(unittest.TestCase):
    def test_row_becomes_one_schema_valid_message(self):
        legacy, bridge, pub, _ = setup()
        rid = legacy.scte35("hallmark", EVENT, ts=1000.5)
        self.assertEqual(bridge.run_pass(), 1)
        [msg] = pub.messages
        self.assertEqual(msg.subject, "si.v1.scte35.event")
        self.assertEqual(msg.msg_id, f"legacy-core/scte35/{rid}/1000.5")
        [env] = events(pub)
        self.assertEqual(check_schema(env, load_schema("scte35.event.schema.json")), [])
        self.assertEqual(env["id"], str(uuid.uuid5(uuid.NAMESPACE_URL, msg.msg_id)))
        self.assertEqual((env["ts"], env["source_id"], env["producer"]), (1000.5, "hallmark", "legacy-bridge@1.0.0-test"))
        d = env["data"]
        self.assertEqual((d["origin"], d["legacy_id"], d["analysis_id"], d["path"], d["shadow"]), ("live", rid, None, None, False))
        self.assertEqual(d["columns"], {"command": "splice_insert", "event_id": 7, "pts_time": 90000})
        self.assertEqual(d["event"], EVENT)
        self.assertNotIn("data_text", d)

    def test_file_stream_is_origin_file(self):
        legacy, bridge, pub, _ = setup()
        legacy.scte35("file:SCTE35_cdl.ts", EVENT, ts=1000.5)
        bridge.run_pass()
        self.assertEqual(events(pub)[0]["data"]["origin"], "file")

    def test_columns_are_carried_as_sqlite_returned_them(self):
        legacy, bridge, pub, _ = setup()
        # event_id / pts_time are NULL when the event has no summary; INTEGER affinity turns 7.0 into 7 and keeps 7.5 as REAL
        legacy.scte35("S", {"timestamp": 1001.0, "command": "splice_null"}, ts=1001.0)
        legacy.db.execute("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(1002.0,'S','x',7.0,'12','{}')")
        legacy.db.execute("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(1003.0,'S','x',7.5,NULL,'{}')")
        legacy.db.commit()
        bridge.run_pass()
        cols = [e["data"]["columns"] for e in events(pub)]
        self.assertEqual(cols, [{"command": "splice_null", "event_id": None, "pts_time": None},
                                {"command": "x", "event_id": 7, "pts_time": 12},
                                {"command": "x", "event_id": 7.5, "pts_time": None}])

    def test_non_json_row_is_published_verbatim_and_counted(self):
        legacy, bridge, pub, _ = setup()
        legacy.scte35("S", EVENT, ts=1000.5, data="not json {")
        legacy.scte35("S", EVENT, ts=1000.6)
        bridge.run_pass()
        first, second = events(pub)
        self.assertIsNone(first["data"]["event"])
        self.assertEqual(first["data"]["data_text"], "not json {")
        self.assertEqual(check_schema(first, load_schema("scte35.event.schema.json")), [])
        self.assertNotIn("data_text", second["data"])
        self.assertEqual(bridge.metrics.counters["bad_rows_total"], 1)

    def test_data_text_is_recoverable_exactly(self):
        # the consumer stores json.dumps(event): it must equal the legacy text for every json.dumps output
        legacy, bridge, pub, _ = setup()
        weird = {"timestamp": 1000.5, "command": "c", "text": "é   \"q\" \\ /", "n": 1e-7, "big": 10**20, "f": 1.0, "nested": {"b": 1, "a": [1, 2.5, None, True]}}
        legacy.scte35("S", weird, ts=1000.5)
        bridge.run_pass()
        [env] = events(pub)
        text = legacy.db.execute("SELECT data FROM scte35").fetchone()[0]
        self.assertEqual(json.dumps(env["data"]["event"]), text)

    def test_rows_older_than_the_window_move_the_cursor_only(self):
        legacy, bridge, pub, states = setup()
        legacy.scte35("S", EVENT, ts=800.0)
        legacy.scte35("S", EVENT, ts=1000.0)
        bridge.run_pass()
        self.assertEqual([e["data"]["legacy_id"] for e in events(pub)], [2])
        self.assertEqual(states.load()[0].cursor_id, 2)


class AlarmsUnchanged(unittest.TestCase):
    def test_alarm_envelope_is_the_1_0_0_byte_sequence(self):
        row = (5, 1000.25, "S1", 2, "NO_SIGNAL", "m", 256, 1.5, 0)
        msg = envelopes.raised(ALARMS, row, "legacy-bridge@1.0.0", 1001.0)
        expected = {"schema": "si.alarm.raised", "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "legacy-core/alarms/5/1000.25")),
                    "ts": 1000.25, "source_id": "S1", "producer": "legacy-bridge@1.0.0",
                    "data": {"origin": "legacy", "legacy_id": 5, "priority": 2, "code": "NO_SIGNAL", "message": "m", "pid": 256,
                             "value": 1.5, "acknowledged": 0, "shadow": False, "bridged_at": 1001.0}}
        self.assertEqual(msg.payload, json.dumps(expected, separators=(",", ":")).encode())
        self.assertEqual((msg.subject, msg.msg_id), ("si.v1.alarm.raised", "legacy-core/alarms/5/1000.25"))


class Tail(unittest.TestCase):
    def test_tail_reset_after_clean_all_and_id_reuse(self):
        legacy, bridge, pub, states = setup()
        for i in range(5):
            legacy.scte35("S", EVENT, ts=1000.0 + i)
        bridge.run_pass()
        legacy.delete("1=1", table="scte35")
        legacy.scte35("AFTER", EVENT, ts=1010.0)                        # id 1 again, different ts
        pub.messages.clear()
        bridge.clock.t = 5100.0
        bridge.run_pass()
        self.assertEqual(bridge.tail_resets_total, 1)
        [env] = events(pub)
        self.assertEqual((env["data"]["legacy_id"], env["source_id"]), (1, "AFTER"))
        self.assertEqual(states.load()[0].cursor_id, 1)

    def test_first_start_has_no_backfill(self):
        legacy = LegacyDb()
        for i in range(3):
            legacy.scte35("S", EVENT, ts=100.0 + i)
        states = MemoryState()
        bridge, pub, _, clock = make_bridge(legacy, Clock(5000.0), states, spec=SCTE35, BRIDGE_TABLES="scte35")
        bridge.run_pass()
        self.assertEqual(pub.messages, [])
        st = states.load()[0]
        self.assertEqual((st.window_start_ts, st.cursor_id), (5000.0, 3))


class Sync(unittest.TestCase):
    def test_sync_rows_carry_the_verbatim_text_and_columns(self):
        legacy, bridge, pub, _ = setup()
        for i in range(4):
            legacy.scte35("S", dict(EVENT, timestamp=1000.0 + i), ts=1000.0 + i)
        bridge.run_pass()
        pub.messages.clear()
        bridge.resyncs.put(ResyncRequest("req1", 900.0, 4, 0, {}))        # the service has nothing: block 0 mismatches
        bridge.run_pass()
        [msg] = pub.subjects("si.v1.scte35.sync")
        self.assertEqual(msg.msg_id, "legacy-core/scte35/sync/req1/0")
        env = json.loads(msg.payload)
        self.assertEqual(check_schema(env, load_schema("scte35.sync.schema.json")), [])
        self.assertEqual(env["data"]["rows"], [list(r) for r in legacy.db.execute(
            "SELECT id, ts, stream_id, command, event_id, pts_time, data FROM scte35 ORDER BY id")])
        self.assertEqual(env["data"]["rows"][0][6], json.dumps(dict(EVENT, timestamp=1000.0)))

    def test_large_blocks_split_below_the_limit(self):
        legacy, bridge, pub, _ = setup(BRIDGE_MAX_SYNC_BYTES="20000")
        big = dict(EVENT, blob="x" * 3000)
        for i in range(20):
            legacy.scte35("S", dict(big, timestamp=1000.0 + i), ts=1000.0 + i)
        bridge.run_pass()
        pub.messages.clear()
        bridge.resyncs.put(ResyncRequest("req2", 900.0, 20, 0, {}))
        bridge.run_pass()
        msgs = pub.subjects("si.v1.scte35.sync")
        self.assertGreater(len(msgs), 2)
        self.assertTrue(all(len(m.payload) <= 20000 for m in msgs))
        ids = sorted(r[0] for m in msgs for r in json.loads(m.payload)["data"]["rows"])
        self.assertEqual(ids, list(range(1, 21)))
        # message ids are distinct (one per from_id) so JetStream's duplicate window never swallows a part
        self.assertEqual(len({m.msg_id for m in msgs}), len(msgs))


class ConfigDefaults(unittest.TestCase):
    def test_kv_key_and_resync_subject_follow_the_table(self):
        a = Config.from_env({})
        self.assertEqual((a.kv_key, a.resync_subject), ("alarms", "si.v1.legacy.bridge.resync.alarms"))
        s = Config.from_env({"BRIDGE_TABLES": "scte35"})
        self.assertEqual((s.kv_key, s.resync_subject), ("scte35", "si.v1.legacy.bridge.resync.scte35"))
        o = Config.from_env({"BRIDGE_TABLES": "scte35", "BRIDGE_RESYNC_SUBJECT": "x.y"})
        self.assertEqual(o.resync_subject, "x.y")

    def test_spec_values(self):
        s = spec_for("scte35")
        self.assertEqual((s.raised_subject, s.sync_subject, s.schema_raised, s.schema_sync, s.msg_prefix),
                         ("si.v1.scte35.event", "si.v1.scte35.sync", "si.scte35.event", "si.scte35.sync", "legacy-core/scte35"))
        self.assertEqual(s.select, "id, ts, stream_id, command, event_id, pts_time, data")


if __name__ == "__main__":
    unittest.main()
