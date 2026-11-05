"""Bridge pass loop on a scratch SQLite: first start, tail, restart safety, tail reset (id reuse), read-only discipline."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest

from legacy_bridge import envelopes
from legacy_bridge.config import Config
from legacy_bridge.state import MemoryState, State
from legacy_bridge.tables import ALARMS, spec_for
from legacy_bridge.tailer import connect_ro

from .helpers import Clock, LegacyDb, check_schema, load_schema, make_bridge


def payloads(pub, subject="si.v1.alarm.raised"):
    return [json.loads(m.payload) for m in pub.subjects(subject)]


class FirstStart(unittest.TestCase):
    def test_no_backfill_window_and_cursor(self):
        legacy = LegacyDb()
        for _ in range(3):
            legacy.alarm()
        clock = Clock(5000.0)
        bridge, pub, states, _ = make_bridge(legacy, clock)
        self.assertEqual(bridge.run_pass(), 0)
        st, _rev = states.load()
        self.assertEqual((st.window_start_ts, st.cursor_id), (5000.0, 3))
        self.assertEqual(pub.messages, [])                         # existing rows are not published
        legacy.alarm(ts=5001.0, stream_id="S9", code="CC_ERRORS", pid=256, value=1.5, message="x")
        clock.t = 5002.0
        self.assertEqual(bridge.run_pass(), 1)
        [event] = payloads(pub)
        self.assertEqual((event["source_id"], event["data"]["legacy_id"], event["data"]["pid"], event["data"]["value"]), ("S9", 4, 256, 1.5))
        self.assertEqual(states.load()[0].cursor_id, 4)

    def test_resume_from_stored_state(self):
        legacy = LegacyDb()
        states = MemoryState()
        states.create(State(900.0, 0, 0.0))
        for _ in range(3):
            legacy.alarm(ts=1000.0 + _)
        bridge, pub, _, _ = make_bridge(legacy, Clock(2000.0), states)
        self.assertEqual(bridge.run_pass(), 3)
        self.assertEqual([p["data"]["legacy_id"] for p in payloads(pub)], [1, 2, 3])

    def test_rows_before_the_window_are_not_published_but_the_cursor_moves(self):
        legacy = LegacyDb()
        states = MemoryState()
        states.create(State(1500.0, 0, 0.0))
        legacy.alarm(ts=1000.0)
        legacy.alarm(ts=1600.0)
        bridge, pub, _, _ = make_bridge(legacy, Clock(2000.0), states)
        bridge.run_pass()
        self.assertEqual([p["data"]["legacy_id"] for p in payloads(pub)], [2])
        self.assertEqual(states.load()[0].cursor_id, 2)

    def test_second_start_does_not_move_the_window(self):
        legacy = LegacyDb()
        states = MemoryState()
        b1, *_ = make_bridge(legacy, Clock(100.0), states)
        b1.run_pass()
        b2, *_ = make_bridge(legacy, Clock(9999.0), states)
        b2.run_pass()
        self.assertEqual(states.load()[0].window_start_ts, 100.0)


class Tail(unittest.TestCase):
    def setUp(self):
        self.legacy = LegacyDb()
        self.clock = Clock(1000.0)
        self.bridge, self.pub, self.states, _ = make_bridge(self.legacy, self.clock)
        self.bridge.run_pass()                         # first start on the empty table: window 1000, cursor 0

    def test_envelope_matches_schema_and_ids(self):
        self.legacy.alarm(ts=1000.5, stream_id="A", priority=1, code="X", message="hello", pid=None, value=None)
        self.bridge.run_pass()
        [msg] = self.pub.subjects("si.v1.alarm.raised")
        env = json.loads(msg.payload)
        self.assertEqual(check_schema(env, load_schema("alarm.raised.schema.json")), [])
        self.assertEqual(msg.msg_id, "legacy-core/alarms/1/1000.5")
        self.assertEqual(env["id"], envelopes.event_uuid(ALARMS, 1, 1000.5))
        self.assertEqual((env["ts"], env["producer"], env["data"]["origin"], env["data"]["shadow"]), (1000.5, "legacy-bridge@1.0.0-test", "legacy", False))

    def test_floats_round_trip_exactly(self):
        ts = 1700000000.123456789
        self.legacy.alarm(ts=ts, value=0.1 + 0.2)
        self.bridge.run_pass()
        [env] = payloads(self.pub)
        self.assertEqual((env["ts"], env["data"]["value"]), (ts, 0.1 + 0.2))

    def test_idle_pass_publishes_nothing_and_writes_no_state(self):
        writes = self.states.writes
        self.assertEqual(self.bridge.run_pass(), 0)
        self.assertEqual(self.states.writes, writes)

    def test_drains_more_than_a_batch_in_one_pass(self):
        bridge, pub, _, _ = make_bridge(self.legacy, self.clock, MemoryState(), None, None, BRIDGE_BATCH="10", BRIDGE_MAX_ROWS_PER_PASS="35")
        bridge.run_pass()
        for i in range(50):
            self.legacy.alarm(ts=1001.0 + i / 100)
        self.assertEqual(bridge.run_pass(), 40)           # 4 chunks of 10 until >= 35
        self.assertEqual(bridge.run_pass(), 10)
        self.assertEqual(len({m.msg_id for m in pub.messages}), 50)

    def test_status_and_metrics(self):
        self.legacy.alarm(ts=1000.5)
        self.clock.t = 1001.0
        self.bridge.run_pass()
        st = self.bridge.status()
        self.assertEqual((st["cursor_id"], st["legacy_max_id"], st["published_total"], st["last_error"]), (1, 1, 1, None))
        self.assertAlmostEqual(st["lag_s"], 0.5)
        text = self.bridge.metrics.render()
        self.assertIn("bridge_published_total 1", text)
        self.assertIn("bridge_read_txn_seconds_count", text)


class RestartSafety(unittest.TestCase):
    def setUp(self):
        self.legacy = LegacyDb()
        self.clock = Clock(1000.0)
        self.states = MemoryState()
        self.bridge, self.pub, _, _ = make_bridge(self.legacy, self.clock, self.states)
        self.bridge.run_pass()

    def test_publish_failure_does_not_advance_and_retries_the_same_rows(self):
        self.legacy.alarm(ts=1000.5)
        self.pub.fail = ConnectionError("nats down")
        self.assertEqual(self.bridge.run_pass(), 0)
        self.assertEqual(self.states.load()[0].cursor_id, 0)
        self.assertIn("nats down", self.bridge.status()["last_error"])
        self.pub.fail = None
        self.assertEqual(self.bridge.run_pass(), 1)
        self.assertEqual(self.states.load()[0].cursor_id, 1)
        self.assertIsNone(self.bridge.status()["last_error"])

    def test_lag_reflects_the_unpublished_backlog_while_publishing_fails(self):
        """F3: lag_s was 'now - ts of the last published row' (0 when nothing was published) and stayed ~0 during a NATS outage."""
        self.legacy.alarm(ts=1000.5)
        self.legacy.alarm(ts=1001.0)
        self.pub.fail = ConnectionError("nats down")
        self.clock.t = 1011.0
        self.bridge.run_pass()
        st = self.bridge.status()
        self.assertEqual((st["cursor_id"], st["legacy_max_id"]), (0, 2))              # behind: the backlog is visible
        self.assertAlmostEqual(st["lag_s"], 10.5)                                      # age of the oldest unpublished row
        self.clock.t = 1041.0
        self.bridge.run_pass()
        self.assertAlmostEqual(self.bridge.status()["lag_s"], 40.5)                    # keeps growing
        self.assertIn("bridge_lag_seconds 40.5", self.bridge.metrics.render())
        self.pub.fail = None
        self.assertEqual(self.bridge.run_pass(), 2)
        self.assertAlmostEqual(self.bridge.status()["lag_s"], 40.0)                    # drained: as before (age of the last row)
        self.clock.t = 1042.0
        self.bridge.run_pass()
        self.assertEqual(self.bridge.status()["lag_s"], 0.0)

    def test_lag_grows_when_the_state_store_is_unreachable(self):
        self.clock.t = 1010.0
        self.bridge.run_pass()                                    # ok at 1010
        self.bridge.state = None
        self.states.load = lambda: (_ for _ in ()).throw(ConnectionError("kv down"))
        self.clock.t = 1070.0
        self.bridge.run_pass()
        self.assertAlmostEqual(self.bridge.status()["lag_s"], 60.0)         # time since the last successful pass

    def test_crash_after_publish_before_state_write_republishes_with_the_same_msg_id(self):
        exits: list[int] = []
        legacy = self.legacy
        states = MemoryState()
        states.create(State(1000.0, 0, 0.0))
        bridge, pub, _, _ = make_bridge(legacy, self.clock, states, None, exits, BRIDGE_TEST_EXIT_AFTER_PUBLISH="1")
        legacy.alarm(ts=1000.5)
        with self.assertRaises(SystemExit):
            bridge.run_pass()
        self.assertEqual(exits, [137])
        self.assertEqual(states.load()[0].cursor_id, 0)         # cursor not written
        restarted, pub2, _, _ = make_bridge(legacy, self.clock, states)
        restarted.run_pass()
        self.assertEqual([m.msg_id for m in pub.messages], [m.msg_id for m in pub2.messages])     # dedup key identical

    def test_revision_conflict_exits_1(self):
        self.legacy.alarm(ts=1000.5)
        exits: list[int] = []
        bridge, _, states, _ = make_bridge(self.legacy, self.clock, MemoryState(), None, exits)
        bridge.run_pass()                                      # first start on a table with 1 row: cursor 1, nothing published
        self.legacy.alarm(ts=1000.6)
        states.update(states.load()[0], states.load()[1])      # a second bridge bumps the revision
        with self.assertRaises(SystemExit):
            bridge.run_pass()
        self.assertEqual(exits, [1])

    def test_nats_kv_down_is_survivable(self):
        class Broken(MemoryState):
            def load(self):
                raise ConnectionError("kv down")
        bridge, *_ = make_bridge(self.legacy, self.clock, Broken())
        self.assertEqual(bridge.run_pass(), 0)
        self.assertIn("kv down", bridge.status()["last_error"])


class TailReset(unittest.TestCase):
    """Legacy deletes the tail or reuses ids (rowid = max+1 after a delete of the maximum): the (id, ts) guard catches it."""

    def setUp(self):
        self.legacy = LegacyDb()
        self.clock = Clock(1000.0)
        self.bridge, self.pub, self.states, _ = make_bridge(self.legacy, self.clock)
        self.bridge.run_pass()
        for i in range(5):
            self.legacy.alarm(ts=1001.0 + i, stream_id="KEEP" if i < 4 else "DROP")
        self.clock.t = 1010.0
        self.bridge.run_pass()
        self.assertEqual(self.states.load()[0].cursor_id, 5)
        self.pub.messages.clear()

    def test_delete_max_then_insert_reuses_the_id(self):
        self.legacy.delete("id = 5")
        new_id = self.legacy.alarm(ts=1011.0, stream_id="NEW")
        self.assertEqual(new_id, 5)                              # SQLite rowid reuse (no AUTOINCREMENT)
        self.clock.t = 1012.0
        self.bridge.run_pass()
        self.assertEqual(self.bridge.tail_resets_total, 1)
        ids = {json.loads(m.payload)["data"]["legacy_id"]: json.loads(m.payload)["source_id"] for m in self.pub.messages}
        self.assertEqual(ids[5], "NEW")                          # the new (5, 1011.0) is published
        self.assertEqual(self.states.load()[0].cursor_ts, 1011.0)
        self.assertEqual(len({m.msg_id for m in self.pub.messages}), len(self.pub.messages))

    def test_delete_max_without_insert_resets_the_cursor_to_the_new_max(self):
        self.legacy.delete("id = 5")
        self.bridge.run_pass()
        self.assertEqual(self.bridge.tail_resets_total, 1)
        self.assertEqual(self.states.load()[0].cursor_id, 4)
        # the guard now matches again: no further resets
        self.legacy.alarm(ts=1020.0)
        self.bridge.run_pass()
        self.assertEqual(self.bridge.tail_resets_total, 1)

    def test_clean_all_resets_ids_to_one(self):
        self.legacy.delete("1=1")
        self.legacy.alarm(ts=1030.0, stream_id="AFTER")
        self.bridge.run_pass()
        self.assertEqual(self.bridge.tail_resets_total, 1)
        self.assertEqual(self.states.load()[0].cursor_id, 1)
        self.assertEqual([json.loads(m.payload)["source_id"] for m in self.pub.messages], ["AFTER"])

    def test_clean_all_with_nothing_inserted_resets_to_zero(self):
        self.legacy.delete("1=1")
        self.bridge.run_pass()
        self.assertEqual((self.states.load()[0].cursor_id, self.states.load()[0].cursor_ts), (0, 0.0))


class ReadOnlyDiscipline(unittest.TestCase):
    def test_connection_cannot_write(self):
        legacy = LegacyDb()
        legacy.alarm()
        conn = connect_ro(str(legacy.path))
        for sql in ("INSERT INTO alarms(ts,stream_id,priority,code,message) VALUES(1,'a',1,'c','m')", "DELETE FROM alarms",
                    "CREATE TABLE t(x)", "PRAGMA journal_mode=DELETE"):
            with self.assertRaises(sqlite3.Error, msg=sql):
                conn.execute(sql)
        conn.close()

    def test_a_pass_leaves_the_database_file_untouched(self):
        legacy = LegacyDb()
        legacy.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")      # all content in the main file
        for i in range(20):
            legacy.alarm(ts=1000.0 + i)
        legacy.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = hashlib.sha256(legacy.path.read_bytes()).hexdigest()
        bridge, *_ = make_bridge(legacy, Clock(500.0), MemoryState())
        bridge.run_pass()
        legacy.alarm(ts=2000.0)
        bridge.run_pass()
        legacy.db.close()                                        # last close checkpoints
        self.assertNotEqual(before, hashlib.sha256(legacy.path.read_bytes()).hexdigest())   # only the legacy writer changed it
        # a read-only pass alone changes nothing:
        legacy2 = LegacyDb()
        legacy2.alarm()
        legacy2.db.close()
        h = hashlib.sha256(legacy2.path.read_bytes()).hexdigest()
        bridge2, *_ = make_bridge(legacy2, Clock(500.0), MemoryState())
        bridge2.run_pass()
        bridge2.run_pass()
        self.assertEqual(h, hashlib.sha256(legacy2.path.read_bytes()).hexdigest())

    def test_never_immutable_and_never_a_journal_mode_pragma(self):
        import inspect

        import legacy_bridge.tailer as tailer
        source = inspect.getsource(tailer)
        self.assertNotIn("immutable=1", source.replace("never immutable=1", ""))
        self.assertIn("mode=ro", source)
        self.assertNotIn("PRAGMA journal_mode", source.replace("never PRAGMA journal_mode", ""))

    def test_reads_a_live_wal_database_with_an_open_writer(self):
        legacy = LegacyDb()
        bridge, pub, _, clock = make_bridge(legacy, Clock(1000.0), MemoryState())
        bridge.run_pass()
        legacy.db.execute("BEGIN")
        legacy.db.execute("INSERT INTO alarms(ts,stream_id,priority,code,message) VALUES(1001,'U','1','c','uncommitted')")
        bridge.run_pass()                                        # uncommitted writer rows are invisible and do not block
        self.assertEqual(pub.messages, [])
        legacy.db.commit()
        bridge.run_pass()
        self.assertEqual(len(pub.messages), 1)


class DatabaseUnavailable(unittest.TestCase):
    def test_missing_file_is_survivable_then_recovers(self):
        legacy = LegacyDb()
        path = legacy.path
        bridge, pub, states, _ = make_bridge(legacy, Clock(1000.0), MemoryState())
        bridge.run_pass()
        legacy.db.close()
        moved = path.with_name("moved.db")
        for suffix in ("", "-wal", "-shm"):
            p = path.with_name(path.name + suffix)
            if p.exists():
                p.rename(moved.with_name(moved.name + suffix))
        self.assertEqual(bridge.run_pass(), 0)
        self.assertTrue(bridge.db_down)
        self.assertIn("unable to open", bridge.status()["last_error"])
        for suffix in ("", "-wal", "-shm"):
            p = moved.with_name(moved.name + suffix)
            if p.exists():
                p.rename(path.with_name(path.name + suffix))
        bridge.run_pass()
        self.assertFalse(bridge.db_down)
        self.assertIsNone(bridge.status()["last_error"])


class ConfigAndSpecs(unittest.TestCase):
    def test_defaults(self):
        cfg = Config.from_env({})
        self.assertEqual((cfg.tables, cfg.start, cfg.block, cfg.poll_s, cfg.batch, cfg.max_rows_per_pass, cfg.kv_bucket),
                         (("alarms",), "latest", 1024, 0.5, 1000, 5000, "SI_LEGACY_BRIDGE"))

    def test_earliest_and_other_block_sizes_are_refused(self):
        with self.assertRaises(ValueError):
            Config.from_env({"BRIDGE_START": "earliest"})
        with self.assertRaises(ValueError):
            Config.from_env({"BRIDGE_BLOCK": "512"})

    def test_alarms_and_scte35_are_bridged_since_cycle_8(self):
        self.assertIs(spec_for("alarms"), ALARMS)
        self.assertEqual(spec_for("scte35").name, "scte35")
        for other in ("metrics", "analyses", "scte"):
            with self.assertRaises(ValueError):
                spec_for(other)


if __name__ == "__main__":
    unittest.main()
