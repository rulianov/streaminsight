"""Local end-to-end of the two cycle 7 packages without NATS: a scratch legacy SQLite -> legacy_bridge passes -> the published messages
are fed in order to alarm_service's decode/apply_batch on PostgreSQL -> the legacy-shaped JSON of both sides must be equal.

Covers what the per-service suites cannot: the digest arithmetic across SQLite and PostgreSQL on random data, the sync protocol after
deletes (clean all, delete a stream, delete the max id and reuse it), crash/republish idempotency, and the tail reset.

Run (from the repository root; both packages installed, e.g. `pip install -e services/legacy-bridge -e services/alarm-service`):
    AL_TEST_DB_URL=postgresql://... python -m unittest tests.cycle7.test_bridge_to_service
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from alarm_service import log as al_log
from alarm_service.antientropy import build_request
from alarm_service.ingest import Delivered, decode
from alarm_service.store import PgStore
from legacy_bridge import log as lb_log
from legacy_bridge.config import Config
from legacy_bridge.metrics import Metrics
from legacy_bridge.resync import ResyncQueue, parse_request
from legacy_bridge.state import MemoryState
from legacy_bridge.tables import ALARMS
from legacy_bridge.tailer import Bridge

al_log.QUIET = lb_log.QUIET = True
PG_URL = os.environ.get("AL_TEST_DB_URL")

DDL = """PRAGMA journal_mode=WAL;
CREATE TABLE alarms (id INTEGER PRIMARY KEY, ts REAL NOT NULL, stream_id TEXT NOT NULL, priority INTEGER NOT NULL, code TEXT NOT NULL,
  message TEXT NOT NULL, pid INTEGER, value REAL, acknowledged INTEGER NOT NULL DEFAULT 0);
CREATE INDEX alarms_stream_ts ON alarms(stream_id, ts);"""
STREAMS = ["NEWS1-1", "apbio-2", "Zed", "SPORTS1_HD", "sports1_hd"]
CODES = [("NO_SIGNAL", 1), ("CC_ERRORS", 2), ("rtp_loss", 3)]


class Pipe:
    """The stream between the two services: a list with 1-based sequence numbers."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str, bytes]] = []
        self.seen: set[str] = set()

    def publish(self, messages) -> None:
        for m in messages:
            if m.msg_id in self.seen and m.subject.endswith("raised"):
                continue                                  # JetStream duplicate window
            self.seen.add(m.msg_id)
            self.messages.append((m.subject, m.msg_id, m.payload))


@unittest.skipUnless(PG_URL, "AL_TEST_DB_URL is not set")
class BridgeToService(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="c7-"))
        self.path = self.tmp / "streamscope.db"
        self.sq = sqlite3.connect(self.path, check_same_thread=False)
        self.sq.executescript(DDL)
        self.t = 1_700_000_000.0
        self.rng = random.Random(7)
        schema = "test_" + uuid.uuid4().hex[:10]
        self.pg = PgStore(PG_URL, schema, 1_000_000_000)
        self.pg.migrate()
        self.schema = schema
        self.pipe = Pipe()
        self.states = MemoryState()
        self.clock_t = self.t - 10
        cfg = Config.from_env({"BRIDGE_DB": str(self.path), "BRIDGE_VERSION": "t"})
        self.bridge = Bridge(cfg, ALARMS, self.pipe, self.states, ResyncQueue(), Metrics("b_"), lambda: self.clock_t,
                             exit_fn=lambda code: (_ for _ in ()).throw(SystemExit(code)))
        self.applied = 0
        self.bridge.run_pass()                            # first start on the empty table: window = t - 10

    def tearDown(self):
        with self.pg._conn() as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    # ------------------------------------------------------------------
    def insert(self, n, stream=None):
        for _ in range(n):
            self.t += self.rng.choice([0.0, 0.001, 0.37, 1.0])             # equal and distinct ts
            code, prio = self.rng.choice(CODES)
            pid = self.rng.choice([None, 256, 257])
            value = self.rng.choice([None, 1, 2.5, 1e-7])
            self.sq.execute("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)",
                            (self.t, stream or self.rng.choice(STREAMS), prio, code, f"m{self.rng.randrange(5)}", pid, value))
        self.sq.commit()
        self.clock_t = self.t + 1

    def feed(self):
        """Apply every published message not yet applied, in stream order (what the ordered consumer does)."""
        ops, seq = [], self.applied
        for subject, _, payload in self.pipe.messages[self.applied:]:
            seq += 1
            op = decode(Delivered(subject, seq, payload), 0.0)
            if op:
                ops.append(op)
        if seq != self.applied:
            self.pg.apply_batch(ops, seq)
            self.applied = seq

    def sqlite_rows(self):
        return [list(r) for r in self.sq.execute(
            "SELECT id, ts, stream_id, priority, code, message, pid, value, acknowledged FROM alarms WHERE ts >= ? ORDER BY id",
            (self.states.load()[0].window_start_ts,)).fetchall()]

    def pg_rows(self):
        with self.pg._conn() as conn:
            rows = conn.execute("SELECT id, ts, stream_id, priority, code, message, pid, value, acknowledged FROM alarms ORDER BY id").fetchall()
        return [list(r) for r in rows]

    def resync(self):
        digest, upto = self.pg.digest(self.states.load()[0].window_start_ts)
        req = build_request(digest, self.states.load()[0].window_start_ts, upto, self.pg.last_seq())
        self.bridge.resyncs.put(parse_request(json.dumps(req).encode()))        # through the bridge's own validation
        self.bridge.run_pass()
        self.feed()

    def assert_converged(self):
        self.assertEqual(self.pg_rows(), self.sqlite_rows())

    # ------------------------------------------------------------------ tests
    def test_tail_alone_converges_and_is_json_identical(self):
        self.insert(300)
        self.bridge.run_pass()
        self.feed()
        self.assert_converged()
        self.assertEqual(json.dumps(self.pg_rows()), json.dumps(self.sqlite_rows()))      # bytes of the legacy-shaped rows

    def test_matching_state_produces_no_sync_messages(self):
        self.insert(2500)
        self.bridge.run_pass()
        self.feed()
        before = len(self.pipe.messages)
        self.resync()
        self.assertEqual(len(self.pipe.messages), before)
        self.assertEqual(self.bridge.last_mismatched, 0)

    def test_digest_equality_on_random_data_including_fractional_microseconds(self):
        for i in range(400):
            self.t += 0.0000013 * self.rng.randrange(1, 900)
            self.sq.execute("INSERT INTO alarms(ts,stream_id,priority,code,message) VALUES(?,?,?,?,?)", (self.t, "S", 1, "C", "m"))
        self.sq.commit()
        self.clock_t = self.t + 1
        self.bridge.run_pass()
        self.feed()
        floor = self.states.load()[0].window_start_ts
        digest, upto = self.pg.digest(floor)
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        self.assertEqual(self.bridge.tailer.digest(conn, floor, upto), digest)
        conn.close()

    def test_delete_a_stream_is_repaired_by_anti_entropy(self):
        self.insert(1500)
        self.bridge.run_pass()
        self.feed()
        self.sq.execute("DELETE FROM alarms WHERE stream_id='Zed'")
        self.sq.commit()
        self.assertNotEqual(self.pg_rows(), self.sqlite_rows())
        self.resync()
        self.assert_converged()
        self.assertGreater(self.bridge.last_mismatched, 0)
        before = len(self.pipe.messages)
        self.resync()
        self.assertEqual(len(self.pipe.messages), before)                  # converged: nothing more to send

    def test_clean_all_then_new_rows(self):
        self.insert(2200)
        self.bridge.run_pass()
        self.feed()
        self.sq.execute("DELETE FROM alarms")
        self.sq.commit()
        self.insert(30, stream="AFTER")                                      # ids restart at 1 (SQLite rowid reuse)
        self.bridge.run_pass()
        self.feed()
        self.assertEqual(self.bridge.tail_resets_total, 1)
        self.resync()
        self.assert_converged()
        self.assertEqual({r[2] for r in self.pg_rows()}, {"AFTER"})

    def test_delete_max_id_and_reuse_it(self):
        self.insert(50)
        self.bridge.run_pass()
        self.feed()
        max_id = self.sq.execute("SELECT max(id) FROM alarms").fetchone()[0]
        self.sq.execute("DELETE FROM alarms WHERE id=?", (max_id,))
        self.sq.commit()
        self.insert(1, stream="REUSED")
        self.assertEqual(self.sq.execute("SELECT max(id) FROM alarms").fetchone()[0], max_id)
        self.bridge.run_pass()
        self.feed()
        self.assert_converged()
        self.assertEqual(self.pg_rows()[-1][2], "REUSED")

    def test_lost_messages_are_repaired(self):
        self.insert(400)
        self.bridge.run_pass()
        del self.pipe.messages[100:140]                                      # a stream gap
        self.feed()
        self.assertNotEqual(self.pg_rows(), self.sqlite_rows())
        self.resync()
        self.assert_converged()

    def test_crash_after_publish_republishes_without_duplicates(self):
        self.insert(20)
        self.bridge.cfg = Config.from_env({"BRIDGE_DB": str(self.path), "BRIDGE_VERSION": "t", "BRIDGE_TEST_EXIT_AFTER_PUBLISH": "1"})
        self.bridge.tailer.cfg = self.bridge.cfg
        with self.assertRaises(SystemExit):
            self.bridge.run_pass()
        self.feed()
        restarted = Bridge(Config.from_env({"BRIDGE_DB": str(self.path), "BRIDGE_VERSION": "t"}), ALARMS, self.pipe, self.states,
                           ResyncQueue(), Metrics("b_"), lambda: self.clock_t)
        restarted.run_pass()
        self.feed()
        self.assert_converged()
        self.assertEqual(len(self.pg_rows()), 20)
        # the pipe (with a dedup window) holds each raised message once; without a window the upsert is still a no-op
        self.assertEqual(self.pg.stats()["rows"], 20)

    def test_acks_survive_redelivery_but_not_id_reuse(self):
        self.insert(5)
        self.bridge.run_pass()
        self.feed()
        self.pg.ack(ids=[1, 2])
        self.pipe.seen.clear()
        self.bridge.state = self.bridge.state.__class__(self.bridge.state.window_start_ts, 0, 0.0)       # force a full re-read from id 0
        self.bridge.run_pass()
        self.feed()
        flags = {r[0]: r[8] for r in self.pg_rows()}
        self.assertEqual((flags[1], flags[2], flags[3]), (1, 1, 0))


if __name__ == "__main__":
    unittest.main()
