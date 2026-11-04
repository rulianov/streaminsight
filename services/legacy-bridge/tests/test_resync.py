"""Anti-entropy on the bridge side: digest comparison, sync messages (deletes, differences, empty runs, splitting), request parsing."""
from __future__ import annotations

import json
import unittest

from legacy_bridge.resync import ResyncRequest, mismatched_blocks, parse_request, reply_for, ResyncQueue
from legacy_bridge.state import MemoryState, State
from legacy_bridge.tailer import connect_ro

from .helpers import Clock, LegacyDb, check_schema, load_schema, make_bridge


def service_digest(rows, floor, upto):
    """What alarm-service computes in PostgreSQL: count(*) and sum(trunc(ts*1e6)) per id/1024 block."""
    out = {}
    for rid, ts, *_ in rows:
        if ts >= floor and rid <= upto:
            c, s = out.get(rid // 1024, (0, 0))
            out[rid // 1024] = (c + 1, s + int(ts * 1_000_000))
    return out


def setup(n=3000, **env):
    legacy = LegacyDb()
    states = MemoryState()
    states.create(State(1000.0, 0, 0.0))
    for i in range(n):
        legacy.alarm(ts=1000.0 + i * 0.01 + 0.123456789, stream_id=f"S{i % 4}")
    bridge, pub, _, clock = make_bridge(legacy, Clock(5000.0), states, **env)
    bridge.run_pass()
    pub.messages.clear()
    return legacy, bridge, pub


def request(legacy, digest=None, floor=1000.0, rid="r1"):
    rows = legacy.rows()
    upto = max(r[0] for r in rows) if rows else 0
    return ResyncRequest(rid, floor, upto, 0, digest if digest is not None else service_digest(rows, floor, upto))


class Digest(unittest.TestCase):
    def test_sqlite_digest_equals_the_service_formula(self):
        legacy, bridge, _ = setup(2500)
        conn = connect_ro(str(legacy.path))
        rows = legacy.rows()
        for floor in (0.0, 1010.0, 1020.5):
            self.assertEqual(bridge.tailer.digest(conn, floor, 2400), service_digest(rows, floor, 2400))
        conn.close()

    def test_truncation_toward_zero_for_large_ts(self):
        legacy = LegacyDb()
        legacy.alarm(ts=1760000000.9999996)               # ts * 1e6 is not an integer
        conn = connect_ro(str(legacy.path))
        bridge, *_ = make_bridge(legacy)
        self.assertEqual(bridge.tailer.digest(conn, 0, 10), service_digest(legacy.rows(), 0, 10))
        conn.close()

    def test_mismatched_blocks(self):
        self.assertEqual(mismatched_blocks({0: (1, 1), 1: (2, 2)}, {0: (1, 1), 1: (2, 3), 5: (1, 1)}), [1, 5])
        self.assertEqual(mismatched_blocks({}, {}), [])
        self.assertEqual(mismatched_blocks({0: (0, 0)}, {}), [])


class SyncMessages(unittest.TestCase):
    def sync(self, bridge, pub, req):
        bridge.resyncs.put(req)
        bridge.run_pass()
        return [json.loads(m.payload) for m in pub.subjects("si.v1.alarm.sync")]

    def test_matching_digests_publish_nothing(self):
        legacy, bridge, pub = setup()
        self.assertEqual(self.sync(bridge, pub, request(legacy)), [])
        self.assertEqual(bridge.last_mismatched, 0)

    def test_deleted_rows_give_a_block_with_the_remaining_rows(self):
        legacy, bridge, pub = setup()
        digest = service_digest(legacy.rows(), 1000.0, 3000)
        legacy.delete("id BETWEEN 1030 AND 1040")                       # the service still has them
        [msg] = self.sync(bridge, pub, request(legacy, digest))
        d = msg["data"]
        self.assertEqual((d["from_id"], d["to_id"], d["origin"], d["request_id"]), (1024, 2047, "legacy", "r1"))
        self.assertEqual(len(d["rows"]), 1024 - 11)
        self.assertNotIn(1035, [r[0] for r in d["rows"]])
        self.assertEqual(check_schema(msg, load_schema("alarm.sync.schema.json")), [])
        self.assertEqual(pub.subjects("si.v1.alarm.sync")[0].msg_id, "legacy-core/alarms/sync/r1/1024")
        self.assertEqual(bridge.last_mismatched, 1)

    def test_a_row_the_service_lacks_and_a_row_with_another_ts(self):
        legacy, bridge, pub = setup()
        digest = service_digest(legacy.rows(), 1000.0, 3000)
        digest[0] = (digest[0][0] - 1, digest[0][1])                     # service misses a row in block 0
        digest[2] = (digest[2][0], digest[2][1] + 1)                     # a different ts in block 2
        msgs = self.sync(bridge, pub, request(legacy, digest))
        self.assertEqual(sorted(m["data"]["from_id"] for m in msgs), [0, 2048])

    def test_block_present_only_on_the_service_is_a_run_of_empty_blocks_merged(self):
        legacy, bridge, pub = setup(100)
        digest = service_digest(legacy.rows(), 1000.0, 100)
        for b in (5, 6, 7, 9):                                           # ghosts: legacy deleted everything there
            digest[b] = (10, 12345)
        msgs = self.sync(bridge, pub, request(legacy, digest))
        runs = [(m["data"]["from_id"], m["data"]["to_id"], m["data"]["rows"]) for m in msgs]
        self.assertEqual(runs, [(5 * 1024, 8 * 1024 - 1, []), (9 * 1024, 10 * 1024 - 1, [])])

    def test_clean_all_is_a_single_empty_message(self):
        legacy, bridge, pub = setup(5000)
        digest = service_digest(legacy.rows(), 1000.0, 5000)
        legacy.delete("1=1")
        req = ResyncRequest("r2", 1000.0, 5000, 0, digest)
        msgs = self.sync(bridge, pub, req)
        self.assertEqual([(m["data"]["from_id"], m["data"]["to_id"], m["data"]["rows"]) for m in msgs], [(0, 5 * 1024 - 1, [])])

    def test_upto_id_bounds_the_comparison_so_rows_in_flight_do_not_mismatch(self):
        legacy, bridge, pub = setup(100)
        digest = service_digest(legacy.rows(), 1000.0, 100)
        for _ in range(20):
            legacy.alarm(ts=3000.0)                                      # newer than the request's upto_id
        self.assertEqual(self.sync(bridge, pub, request(legacy, digest) if False else ResyncRequest("r3", 1000.0, 100, 0, digest)), [])

    def test_floor_is_the_larger_of_request_and_window(self):
        legacy, bridge, pub = setup(50)
        req = ResyncRequest("r4", 0.0, 50, 0, {})                       # service has nothing, floor 0 but the bridge window is 1000
        msgs = self.sync(bridge, pub, req)
        self.assertEqual(len(msgs[0]["data"]["rows"]), 50)
        self.assertEqual(msgs[0]["data"]["floor_ts"], 1000.0)

    def test_large_blocks_are_split_under_the_payload_limit(self):
        legacy = LegacyDb()
        states = MemoryState()
        states.create(State(1000.0, 0, 0.0))
        for i in range(600):
            legacy.alarm(ts=1000.0 + i, message="x" * 1000)
        bridge, pub, _, _ = make_bridge(legacy, Clock(5000.0), states, BRIDGE_MAX_SYNC_BYTES="100000")
        bridge.run_pass()
        pub.messages.clear()
        msgs = self.sync(bridge, pub, ResyncRequest("r5", 1000.0, 600, 0, {}))
        self.assertGreater(len(msgs), 4)
        for m in pub.subjects("si.v1.alarm.sync"):
            self.assertLessEqual(len(m.payload), 100000)
        # the pieces tile the block: contiguous ranges, every row exactly once
        spans = sorted((m["data"]["from_id"], m["data"]["to_id"]) for m in msgs)
        self.assertEqual(spans[0][0], 0)
        self.assertEqual(spans[-1][1], 1023)
        for (a, b), (c, d) in zip(spans, spans[1:]):
            self.assertEqual(b + 1, c)
        self.assertEqual(sorted(r[0] for m in msgs for r in m["data"]["rows"]), list(range(1, 601)))
        self.assertEqual(len({m.msg_id for m in pub.subjects("si.v1.alarm.sync")}), len(msgs))

    def test_syncs_follow_the_raised_messages_of_the_same_pass(self):
        legacy, bridge, pub = setup(10)
        legacy.alarm(ts=4000.0)
        bridge.resyncs.put(ResyncRequest("r6", 1000.0, 5, 0, {}))
        bridge.run_pass()
        self.assertEqual([m.subject for m in pub.messages], ["si.v1.alarm.raised", "si.v1.alarm.sync"])

    def test_failed_publish_keeps_the_request_for_the_next_pass(self):
        legacy, bridge, pub = setup(10)
        bridge.resyncs.put(ResyncRequest("r7", 1000.0, 10, 0, {}))
        pub.fail = ConnectionError("down")
        bridge.run_pass()
        pub.fail = None
        bridge.run_pass()
        self.assertEqual(len(pub.subjects("si.v1.alarm.sync")), 1)


class RequestParsing(unittest.TestCase):
    GOOD = {"request_id": "abc", "floor_ts": 10.5, "upto_id": 7, "applied_seq": 3, "digest": {"0": [2, 99], "5": [1, 4]}}

    def test_parse(self):
        r = parse_request(json.dumps(self.GOOD).encode())
        self.assertEqual((r.request_id, r.floor_ts, r.upto_id, r.digest), ("abc", 10.5, 7, {0: (2, 99), 5: (1, 4)}))
        self.assertEqual(check_schema(self.GOOD, load_schema("resync.request.schema.json")), [])

    def test_rejects_malformed(self):
        bad = [b"not json", b"[]", json.dumps({**self.GOOD, "request_id": ""}).encode(), json.dumps({**self.GOOD, "upto_id": -1}).encode(),
               json.dumps({**self.GOOD, "digest": {"0": [1]}}).encode(), json.dumps({**self.GOOD, "floor_ts": "x"}).encode(),
               json.dumps({k: v for k, v in self.GOOD.items() if k != "digest"}).encode()]
        for raw in bad:
            with self.assertRaises(ValueError, msg=raw):
                parse_request(raw)

    def test_reply_and_queue_keep_only_the_newest(self):
        q = ResyncQueue()
        reply, req = reply_for(json.dumps(self.GOOD).encode(), q, 123.0)
        self.assertEqual(json.loads(reply), {"accepted": True, "window_start_ts": 123.0})
        reply2, _ = reply_for(json.dumps({**self.GOOD, "request_id": "newer"}).encode(), q, 123.0)
        self.assertEqual(q.take().request_id, "newer")
        self.assertIsNone(q.take())
        bad, none = reply_for(b"{", q, 1.0)
        self.assertFalse(json.loads(bad)["accepted"])
        self.assertIsNone(none)


if __name__ == "__main__":
    unittest.main()
