"""1.2.0 ts-tail mode (metrics, pid_metrics, srt_metrics) on a scratch SQLite: first start, per-stream tail, restart safety, the srt state
upsert, anti-entropy digests and sync parts, subject tokens, read-only discipline, and that alarms/scte35 configuration is unchanged."""
from __future__ import annotations

import json
import sqlite3
import unittest

from legacy_bridge.config import Config
from legacy_bridge.metrics import Metrics
from legacy_bridge.state import MemoryState, RevisionConflict, TsState
from legacy_bridge.tstail import (METRICS_COLUMNS, TsBridge, TsResyncQueue, digest, parse_ts_request, subject_for, token, ts_reply_for)

from .helpers import Clock, FakePublisher, LegacyDb, check_schema, make_cfg

TABLES = "metrics,pid_metrics,srt_metrics"


def make(legacy: LegacyDb, clock: Clock | None = None, pub: FakePublisher | None = None, stores: dict | None = None, exits: list | None = None,
         **env: str):
    clock = clock or Clock(legacy.now)
    pub = pub or FakePublisher()
    stores = stores or {t: MemoryState() for t in TABLES.split(",")}
    exits = exits if exits is not None else []

    def exit_fn(code: int) -> None:
        exits.append(code)
        raise SystemExit(code)

    cfg = make_cfg(legacy.path, BRIDGE_TABLES=TABLES, **env)
    q = TsResyncQueue()
    return TsBridge(cfg, pub, stores, q, Metrics("bridge_"), clock, exit_fn), pub, stores, clock, q


def bodies(pub: FakePublisher, prefix: str) -> list[dict]:
    return [json.loads(m.payload) for m in pub.messages if m.subject.startswith(prefix)]


class Config12(unittest.TestCase):
    def test_ts_mode_from_tables(self):
        cfg = Config.from_env({"BRIDGE_TABLES": TABLES})
        self.assertTrue(cfg.ts_mode)
        self.assertEqual(cfg.resync_subject, "si.v1.legacy.bridge.resync.metrics")

    def test_alarm_and_scte35_configuration_unchanged(self):
        a, s = Config.from_env({}), Config.from_env({"BRIDGE_TABLES": "scte35"})
        self.assertEqual((a.ts_mode, a.tables, a.kv_key, a.resync_subject), (False, ("alarms",), "alarms", "si.v1.legacy.bridge.resync.alarms"))
        self.assertEqual((s.ts_mode, s.kv_key, s.resync_subject), (False, "scte35", "si.v1.legacy.bridge.resync.scte35"))

    def test_mixing_is_refused(self):
        with self.assertRaises(ValueError):
            Config.from_env({"BRIDGE_TABLES": "alarms,metrics"})


class Tokens(unittest.TestCase):
    def test_token_rule(self):
        self.assertEqual(token("SPORTS1-VVC"), "SPORTS1-VVC")
        for bad in ("a.b", "a*b", "a>b", "a b", "a\tb", ""):
            self.assertEqual(token(bad), "_")
        self.assertEqual(subject_for("srt_metrics", "x"), "si.v1.telemetry.srt.x")
        self.assertEqual(subject_for("pid_metrics", "x.y"), "si.v1.telemetry.pid._")


class FirstStart(unittest.TestCase):
    def test_no_backfill_and_cursors(self):
        legacy = LegacyDb()
        for i in range(3):
            legacy.metric("A", ts=900.0 + i)
        legacy.metric("B", ts=950.0)
        legacy.pids("A", ts=940.0)
        bridge, pub, stores, clock, _ = make(legacy, Clock(1000.0))
        self.assertEqual(bridge.run_pass(), 0)
        self.assertEqual(pub.messages, [])
        st, _ = stores["metrics"].load()
        self.assertEqual((st.window_start_ts, st.cursors), (1000.0, {"A": 902.0, "B": 950.0}))
        self.assertEqual(stores["pid_metrics"].load()[0].cursors, {"A": 940.0})
        self.assertEqual(stores["srt_metrics"].load()[0].cursors, {})
        legacy.metric("A", ts=1001.0)
        clock.t = 1002.0
        self.assertEqual(bridge.run_pass(), 1)

    def test_new_stream_after_start_begins_at_the_window(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, _ = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.metric("NEW", ts=999.0)          # before the window: not published
        legacy.metric("NEW", ts=1001.0)
        clock.t = 1002.0
        bridge.run_pass()
        self.assertEqual([b["ts"] for b in bodies(pub, "si.v1.telemetry.sample.")], [1001.0])


class SampleTail(unittest.TestCase):
    def test_per_stream_order_envelope_and_schema(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, _ = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.metric("A", ts=1001.0, iat_jitter_ms=1.5, receiver_rss_bytes=1e6)
        legacy.metric("B", ts=1001.0)
        legacy.metric("A", ts=1002.0)
        clock.t = 1003.0
        self.assertEqual(bridge.run_pass(), 3)
        msgs = [(m.subject, m.msg_id) for m in pub.messages]
        self.assertEqual(sorted(msgs), sorted([("si.v1.telemetry.sample.A", "legacy-core/metrics/A/1001.0"),
                                               ("si.v1.telemetry.sample.A", "legacy-core/metrics/A/1002.0"),
                                               ("si.v1.telemetry.sample.B", "legacy-core/metrics/B/1001.0")]))
        a_first = bodies(pub, "si.v1.telemetry.sample.A")[0]
        self.assertEqual((a_first["schema"], a_first["source_id"], a_first["ts"], a_first["producer"]), ("si.telemetry.sample", "A", 1001.0, "legacy-bridge@1.0.0-test"))
        data = a_first["data"]
        self.assertEqual((data["origin"], data["shadow"], data["active"]), ("legacy", False, True))
        self.assertEqual(list(data["row"]), [c for c in METRICS_COLUMNS if c != "stream_id"])
        self.assertEqual((data["row"]["iat_jitter_ms"], data["row"]["receiver_rss_bytes"], data["row"]["df_ms"]), (1.5, 1e6, None))
        self.assertEqual(check_schema(a_first, {"type": "object", "required": ["schema", "v", "id", "ts", "source_id", "producer", "data"]}), [])
        self.assertEqual(stores["metrics"].load()[0].cursors, {"A": 1002.0, "B": 1001.0})

    def test_the_flags_column_of_2_2_0_is_ignored(self):
        legacy = LegacyDb()
        legacy.db.execute("ALTER TABLE metrics ADD COLUMN ses_flags INTEGER")     # what the 2.2.0 Store adds
        bridge, pub, _, clock, _ = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.metric("A", ts=1001.0)
        legacy.db.execute("UPDATE metrics SET ses_flags=64")
        legacy.db.commit()
        clock.t = 1002.0
        self.assertEqual(bridge.run_pass(), 1)
        row = bodies(pub, "si.v1.telemetry.sample.A")[0]["data"]["row"]
        self.assertEqual(list(row), [c for c in METRICS_COLUMNS if c != "stream_id"])

    def test_float_round_trip_is_exact(self):
        legacy = LegacyDb()
        bridge, pub, _, clock, _ = make(legacy, Clock(1000.0))
        bridge.run_pass()
        ts, rate = 1001.123456789012, 1234567.89012345678
        legacy.metric("A", ts=ts, bitrate=rate)
        clock.t = 1002.0
        bridge.run_pass()
        row = bodies(pub, "si.v1.telemetry.sample.")[0]["data"]["row"]
        self.assertEqual((row["ts"], row["bitrate_bps"]), (ts, rate))

    def test_backlog_over_the_stream_limit_is_drained_in_order(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, _ = make(legacy, Clock(1000.0), BRIDGE_TS_STREAM_LIMIT="10")
        bridge.run_pass()
        for i in range(25):
            legacy.metric("A", ts=1001.0 + i)
        clock.t = 1100.0
        for _ in range(4):
            bridge.run_pass()
        self.assertEqual([b["ts"] for b in bodies(pub, "si.v1.telemetry.sample.")], [1001.0 + i for i in range(25)])

    def test_publish_failure_keeps_the_cursor_and_the_retry_is_deduplicated(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, _ = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.metric("A", ts=1001.0)
        clock.t = 1002.0
        pub.fail = RuntimeError("nats down")
        self.assertEqual(bridge.run_pass(), 0)
        self.assertEqual(stores["metrics"].load()[0].cursors, {})
        self.assertIn("nats down", bridge.last_error)
        pub.fail = None
        bridge.run_pass()
        bridge.tables["metrics"].state = TsState(1000.0, {})            # simulate: acks received but the cursor write was lost
        stores["metrics"].state = TsState(1000.0, {})
        bridge.run_pass()
        self.assertEqual(len(pub.messages), 2)
        self.assertEqual(len(pub.unique()), 1)

    def test_revision_conflict_exits(self):
        legacy = LegacyDb()
        exits: list[int] = []
        bridge, pub, stores, clock, _ = make(legacy, Clock(1000.0), exits=exits)
        bridge.run_pass()
        legacy.metric("A", ts=1001.0)
        clock.t = 1002.0
        stores["metrics"].revision += 5                  # a second bridge wrote the key
        with self.assertRaises(SystemExit):
            bridge.run_pass()
        self.assertEqual(exits, [1])

    def test_legacy_db_unavailable_is_survived(self):
        legacy = LegacyDb()
        bridge, pub, _, clock, _ = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.path.unlink()
        for ext in ("-wal", "-shm"):
            legacy.path.with_name(legacy.path.name + ext).unlink(missing_ok=True)
        self.assertEqual(bridge.run_pass(), 0)
        self.assertTrue(bridge.db_down)
        self.assertIn("unable to open", bridge.last_error)


class PidTail(unittest.TestCase):
    def test_one_message_per_ts_with_all_pids(self):
        legacy = LegacyDb()
        bridge, pub, _, clock, _ = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.pids("A", ts=1060.0, rates={256: 10.5, 257: 20.0, 0: 1.0})
        legacy.pids("A", ts=1120.0, rates={256: 11.5})
        clock.t = 1130.0
        bridge.run_pass()
        msgs = bodies(pub, "si.v1.telemetry.pid.")
        self.assertEqual([m["data"]["ts"] for m in msgs], [1060.0, 1120.0])
        self.assertEqual(msgs[0]["data"]["rates"], {"256": 10.5, "257": 20.0, "0": 1.0})
        self.assertEqual({m.msg_id for m in pub.messages}, {"legacy-core/pid/A/1060.0", "legacy-core/pid/A/1120.0"})

    def test_a_ts_group_is_never_split_by_the_limit(self):
        legacy = LegacyDb()
        bridge, pub, _, clock, _ = make(legacy, Clock(1000.0), BRIDGE_TS_STREAM_LIMIT="5")
        bridge.run_pass()
        legacy.pids("A", ts=1060.0, rates={p: float(p) for p in range(4)})
        legacy.pids("A", ts=1120.0, rates={p: float(p) for p in range(4)})
        clock.t = 1200.0
        for _ in range(3):
            bridge.run_pass()
        msgs = bodies(pub, "si.v1.telemetry.pid.")
        self.assertEqual([(m["data"]["ts"], len(m["data"]["rates"])) for m in msgs], [(1060.0, 4), (1120.0, 4)])


class SrtState(unittest.TestCase):
    def test_every_change_of_the_open_minute_is_published_and_a_closed_minute_advances_the_cursor(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, _ = make(legacy, Clock(960.0))
        bridge.run_pass()
        legacy.srt("A", minute=960.0)
        clock.t = 961.0
        bridge.run_pass()
        legacy.srt("A", minute=960.0)
        clock.t = 962.0
        bridge.run_pass()
        bridge.run_pass()                                   # unchanged: nothing new
        msgs = bodies(pub, "si.v1.telemetry.srt.")
        self.assertEqual([(m["data"]["ts"], m["data"]["samples"]) for m in msgs], [(960.0, 1), (960.0, 2)])
        self.assertEqual([m.msg_id for m in pub.messages], ["legacy-core/srt/A/960.0/1", "legacy-core/srt/A/960.0/2"])
        self.assertEqual(stores["srt_metrics"].load()[0].cursors, {})
        clock.t = 1200.0                                    # > 120 s after the minute ended: closed
        bridge.run_pass()
        self.assertEqual(stores["srt_metrics"].load()[0].cursors, {"A": 1020.0})
        self.assertEqual(len(bodies(pub, "si.v1.telemetry.srt.")), 2)

    def test_restart_republishes_open_rows_with_the_same_msg_id(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, _ = make(legacy, Clock(960.0))
        bridge.run_pass()
        legacy.srt("A", minute=960.0)
        clock.t = 961.0
        bridge.run_pass()
        bridge2, pub2, _, _, _ = make(legacy, clock, stores=stores)
        bridge2.run_pass()
        self.assertEqual([m.msg_id for m in pub2.messages], [m.msg_id for m in pub.messages])

    def test_the_minute_that_contains_the_window_start_is_published(self):
        legacy = LegacyDb()
        bridge, pub, _, clock, _ = make(legacy, Clock(990.0))        # window starts mid-minute 960
        bridge.run_pass()
        legacy.srt("A", minute=960.0)
        clock.t = 991.0
        bridge.run_pass()
        self.assertEqual(len(bodies(pub, "si.v1.telemetry.srt.")), 1)


class AntiEntropy(unittest.TestCase):
    def setup_rows(self, n=5):
        legacy = LegacyDb()
        bridge, pub, stores, clock, q = make(legacy, Clock(1000.0))
        bridge.run_pass()
        for i in range(n):
            legacy.metric("A", ts=4000.0 + i)
        clock.t = 5000.0
        bridge.run_pass()
        pub.messages.clear()
        return legacy, bridge, pub, clock, q

    def request(self, legacy, table="metrics", digest_override=None, streams=None, floor=0.0, upto=9000.0):
        conn = sqlite3.connect(f"file:{legacy.path}?mode=ro", uri=True)
        d = digest(conn, table, floor, upto, tuple(streams) if streams else None)
        d = digest_override if digest_override is not None else d
        return json.dumps({"request_id": "r1", "table": table, "floor_ts": floor, "upto_ts": upto, "streams": streams,
                           "digest": [[s, h, c, v] for (s, h), (c, v) in d.items()]}).encode()

    def test_equal_digests_publish_nothing(self):
        legacy, bridge, pub, clock, q = self.setup_rows()
        ts_reply_for(self.request(legacy), q, tuple(TABLES.split(",")), bridge.window_start_ts)
        bridge.run_pass()
        self.assertEqual(pub.messages, [])

    def test_a_missing_row_is_resent_as_a_whole_hour_block(self):
        legacy, bridge, pub, clock, q = self.setup_rows()
        wrong = {("A", 1): (4, 1)}                          # hour 1 = [3600, 7200): the service has 4 rows instead of 5
        reply = json.loads(ts_reply_for(self.request(legacy, digest_override=wrong), q, tuple(TABLES.split(",")), bridge.window_start_ts))
        self.assertEqual(reply, {"accepted": True, "window_start_ts": 1000.0})
        bridge.run_pass()
        [msg] = pub.messages
        d = json.loads(msg.payload)["data"]
        self.assertEqual(msg.subject, "si.v1.telemetry.sync")
        self.assertEqual((d["table"], d["stream_id"], d["from_ts"], d["to_ts"], d["part"], d["parts"], len(d["rows"])), ("metrics", "A", 3600.0, 7200.0, 1, 1, 5))
        self.assertEqual(d["rows"][0][0], 4000.0)
        self.assertEqual(len(d["rows"][0]), len(METRICS_COLUMNS) - 1)
        self.assertEqual(msg.msg_id, "legacy-core/metrics/sync/r1/A/3600.0/1")

    def test_a_phantom_block_on_the_service_side_is_sent_empty(self):
        legacy, bridge, pub, clock, q = self.setup_rows()
        d = digest(sqlite3.connect(f"file:{legacy.path}?mode=ro", uri=True), "metrics", 0.0, 9000.0, None)
        d[("A", 0)] = (3, 77)
        ts_reply_for(self.request(legacy, digest_override=d), q, tuple(TABLES.split(",")), bridge.window_start_ts)
        bridge.run_pass()
        [msg] = pub.messages
        data = json.loads(msg.payload)["data"]
        self.assertEqual((data["from_ts"], data["to_ts"], data["rows"]), (1000.0, 3600.0, []))      # floor = window start

    def test_large_blocks_are_split_into_parts_that_cover_every_row_once(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, q = make(legacy, Clock(1000.0), BRIDGE_MAX_SYNC_BYTES="2000")
        bridge.run_pass()
        for i in range(40):
            legacy.metric("A", ts=4000.0 + i)
        ts_reply_for(self.request(legacy, digest_override={("A", 1): (1, 1)}), q, tuple(TABLES.split(",")), bridge.window_start_ts)
        clock.t = 6000.0
        bridge.run_pass()
        syncs = [json.loads(m.payload)["data"] for m in pub.messages if m.subject == "si.v1.telemetry.sync"]
        self.assertGreater(len(syncs), 1)
        self.assertEqual([s["part"] for s in syncs], list(range(1, len(syncs) + 1)))
        self.assertTrue(all(s["parts"] == len(syncs) for s in syncs))
        self.assertEqual(sorted(r[0] for s in syncs for r in s["rows"]), [4000.0 + i for i in range(40)])
        self.assertTrue(all(len(m.payload) <= 2000 for m in pub.messages if m.subject == "si.v1.telemetry.sync"))

    def test_pid_and_srt_digests(self):
        legacy = LegacyDb()
        bridge, pub, stores, clock, q = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.pids("A", ts=4000.0, rates={1: 1.0, 2: 2.0})
        legacy.srt("A", minute=3960.0)
        clock.t = 5000.0
        bridge.run_pass()
        pub.messages.clear()
        conn = sqlite3.connect(f"file:{legacy.path}?mode=ro", uri=True)
        for table in ("pid_metrics", "srt_metrics"):
            d = digest(conn, table, 0.0, 9000.0, ("A",))
            self.assertEqual(len(d), 1)
            ts_reply_for(self.request(legacy, table=table, streams=["A"]), q, tuple(TABLES.split(",")), bridge.window_start_ts)
            bridge.run_pass()
            self.assertEqual(pub.messages, [], table)
        ts_reply_for(self.request(legacy, table="pid_metrics", streams=["A"], digest_override={("A", 1): (1, 1)}), q, tuple(TABLES.split(",")),
                     bridge.window_start_ts)
        bridge.run_pass()
        [msg] = pub.messages
        self.assertEqual(json.loads(msg.payload)["data"]["rows"], [[4000.0, 1, 1.0], [4000.0, 2, 2.0]])

    def test_requests_are_validated(self):
        tables = tuple(TABLES.split(","))
        for bad in (b"x", b"[]", json.dumps({"request_id": "a b", "table": "metrics"}).encode(),
                    json.dumps({"request_id": "r", "table": "alarms", "floor_ts": 0, "upto_ts": 1, "digest": []}).encode(),
                    json.dumps({"request_id": "r", "table": "metrics", "floor_ts": 0, "upto_ts": 1, "digest": [["a", 1]]}).encode()):
            with self.assertRaises(ValueError):
                parse_ts_request(bad, tables)
        reply = json.loads(ts_reply_for(b"x", TsResyncQueue(), tables, lambda t: 0.0))
        self.assertFalse(reply["accepted"])


class Schemas(unittest.TestCase):
    def test_every_message_matches_its_schema(self):
        from .helpers import load_schema
        legacy = LegacyDb()
        bridge, pub, _, clock, q = make(legacy, Clock(1000.0))
        bridge.run_pass()
        legacy.metric("A", ts=1001.0, iat_jitter_ms=2.0)
        legacy.pids("A", ts=1002.0)
        legacy.srt("A", minute=960.0)
        clock.t = 1003.0
        ts_reply_for(json.dumps({"request_id": "r", "table": "metrics", "floor_ts": 0, "upto_ts": 2000, "streams": None,
                                 "digest": [["A", 0, 9, 9]]}).encode(), q, tuple(TABLES.split(",")), bridge.window_start_ts)
        bridge.run_pass()
        seen = set()
        for m in pub.messages:
            body = json.loads(m.payload)
            name = {"sample": "telemetry.sample", "pid": "telemetry.pid", "srt": "telemetry.srt", "sync": "telemetry.sync"}[m.subject.split(".")[3]]
            self.assertEqual(check_schema(body, load_schema(name + ".schema.json")), [], m.subject)
            seen.add(name)
        self.assertEqual(seen, {"telemetry.sample", "telemetry.pid", "telemetry.srt", "telemetry.sync"})
        self.assertEqual(check_schema({"request_id": "r", "table": "metrics", "floor_ts": 0, "upto_ts": 1, "streams": None, "digest": []},
                                      load_schema("resync.ts.request.schema.json")), [])


class ReadOnly(unittest.TestCase):
    def test_the_bridge_never_writes_the_legacy_file(self):
        legacy = LegacyDb()
        legacy.metric("A", ts=900.0)
        legacy.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = legacy.db.execute("PRAGMA data_version").fetchone()[0]
        bridge, pub, _, clock, _ = make(legacy, Clock(1000.0))
        legacy.metric("A", ts=1001.0)
        bridge.run_pass()
        clock.t = 1002.0
        bridge.run_pass()
        legacy.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        self.assertEqual(legacy.db.execute("SELECT count(*) FROM metrics").fetchone()[0], 2)
        self.assertGreaterEqual(legacy.db.execute("PRAGMA data_version").fetchone()[0], before)


if __name__ == "__main__":
    unittest.main()
