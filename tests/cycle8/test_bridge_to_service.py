"""Local end-to-end of the cycle 8 packages without NATS: the REAL baseline Store (legacy writer: Store.scte35, clean_database,
delete_stream_history, prune look-alike) -> legacy_bridge passes (scte35 spec) -> the published messages, mixed with ts-analysis and probe
messages, are fed in stream order to scte35_service's decode/apply_batch on PostgreSQL -> the service's legacy rows must equal SQLite
(digest equality), and the legacy-shaped API results must equal the baseline's.

Covers what the per-service suites cannot: the digest arithmetic across SQLite and PostgreSQL on random data, the sync protocol after
deletes (clean all, delete a stream, delete the max id and reuse it, prune), crash/republish idempotency, the tail reset, dedupe, and
that native rows are never touched by anti-entropy.

Run (repository root; packages importable, e.g. PYTHONPATH=services/legacy-bridge/src:services/scte35-service/src):
    SC_TEST_DB_URL=postgresql://... python -m unittest discover -s tests/cycle8 -p "test_bridge*.py"
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from streamscope.store import Store

from legacy_bridge import log as lb_log
from legacy_bridge.config import Config
from legacy_bridge.metrics import Metrics
from legacy_bridge.resync import ResyncQueue, parse_request
from legacy_bridge.state import MemoryState, State
from legacy_bridge.tables import SCTE35
from legacy_bridge.tailer import Bridge
from scte35_service import log as sc_log
from scte35_service.antientropy import build_request
from scte35_service.ingest import Delivered, decode
from scte35_service.store import PgStore

lb_log.QUIET = sc_log.QUIET = True
PG_URL = os.environ.get("SC_TEST_DB_URL")

STREAMS = ["hallmark", "Hallmark", "hallmark-161", "file:SCTE35_cdl.ts", "SPORTS1_HD", "sports1_hd"]
FILTERS = [{}, {"stream_id": "hallmark"}, {"command": "splice_insert"}, {"pid": "1010"}, {"immediate": "1"}, {"out_of_network": "0"},
           {"segmentation": "start"}, {"q": "CUEI"}, {"crc_bad": True}, {"event_id": 7},
           {"stream_id": "hallmark", "command": "time_signal", "pid": "1010", "segmentation": "end", "out_of_network": "0"}]


def event(ts: float, rng: random.Random, **extra) -> dict:
    command = rng.choice(["time_signal", "splice_insert", "splice_null"])
    e = {"table_id": 252, "command": command, "crc_ok": rng.random() > 0.05, "pid": rng.choice([1010, 1011, None]), "timestamp": ts,
         "summary": {"event_id": rng.choice([None, 7, 4242]), "pts_time": rng.choice([None, 90000, 1 << 33])},
         "detail": {"splice_immediate": rng.random() < 0.3, "out_of_network": rng.random() < 0.5},
         "descriptors": [{"tag": 2, "identifier": "CUEI", "segmentation_type_hex": f"0x{t:02X}", "segmentation_type": n}
                         for t, n in rng.sample([(0x34, "Provider Placement Opportunity Start"), (0x35, "Provider Placement Opportunity End"),
                                                 (0x30, "Provider Advertisement Start")], rng.randrange(0, 3))]}
    e.update(extra)
    return e


class Pipe:
    """The stream between the two services: a list with 1-based sequence numbers; a 2 minute duplicate window by Nats-Msg-Id (toggle)."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str, bytes]] = []
        self.seen: set[str] = set()
        self.dedupe = True

    def publish(self, messages) -> None:
        for m in messages:
            if self.dedupe and m.msg_id in self.seen and m.subject.endswith("event"):
                continue
            self.seen.add(m.msg_id)
            self.messages.append((m.subject, m.msg_id, m.payload))

    def inject(self, subject: str, payload: bytes, msg_id: str | None = None) -> None:
        self.messages.append((subject, msg_id or str(uuid.uuid4()), payload))


@unittest.skipUnless(PG_URL, "SC_TEST_DB_URL is not set")
class BridgeToService(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="c8-"))
        self.path = self.tmp / "streamscope.db"
        self.legacy = Store(self.path)                     # the baseline writer, with its real DDL and its real delete/prune code
        self.t = 1_700_000_000.0
        self.rng = random.Random(7)
        schema = "test_" + uuid.uuid4().hex[:10]
        self.pg = PgStore(PG_URL, schema, 1_000_000_000)
        self.pg.migrate()
        self.schema = schema
        self.pipe = Pipe()
        self.states = MemoryState()
        self.clock_t = self.t - 10
        self.cfg_env = {"BRIDGE_DB": str(self.path), "BRIDGE_VERSION": "t", "BRIDGE_TABLES": "scte35"}
        self.bridge = Bridge(Config.from_env(self.cfg_env), SCTE35, self.pipe, self.states, ResyncQueue(), Metrics("b_"), lambda: self.clock_t,
                             exit_fn=lambda code: (_ for _ in ()).throw(SystemExit(code)))
        self.applied = 0
        self.bridge.run_pass()                            # first start on the empty table: window = t - 10

    def tearDown(self):
        self.legacy.db.close()
        with self.pg._conn() as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    # ------------------------------------------------------------------ helpers
    @property
    def window(self) -> float:
        return self.states.load()[0].window_start_ts

    def insert(self, n, stream=None, **extra):
        for _ in range(n):
            self.t += self.rng.choice([0.0, 0.001, 0.37, 1.0])             # equal and distinct ts
            self.legacy.scte35(stream or self.rng.choice(STREAMS), event(self.t, self.rng, **extra))
        self.clock_t = self.t + 1

    def feed(self):
        """Apply every published message not yet applied, in stream order (what the ordered consumer does)."""
        ops, seq = [], self.applied
        for subject, _, payload in self.pipe.messages[self.applied:]:
            seq += 1
            op = decode(Delivered(subject, seq, payload), time.time(), 1e12, self.window)
            if op:
                ops.append(op)
        if seq != self.applied:
            self.pg.apply_batch(ops, seq)
            self.applied = seq

    def sqlite_rows(self):
        conn = sqlite3.connect(self.path)
        rows = [list(r) for r in conn.execute("SELECT id, ts, stream_id, command, event_id, pts_time, data FROM scte35 WHERE ts >= ? ORDER BY id",
                                              (self.window,)).fetchall()]
        conn.close()
        return rows

    def pg_rows(self, origin="legacy"):
        with self.pg._conn() as conn:
            return [list(r) for r in conn.execute("SELECT id, ts, stream_id, command, event_id, pts_time, data FROM scte35 "
                                                  "WHERE origin = %s ORDER BY id", (origin,)).fetchall()]

    def resync(self):
        digest, upto = self.pg.digest(self.window)
        req = build_request(digest, self.window, upto, self.pg.last_seq())
        self.bridge.resyncs.put(parse_request(json.dumps(req).encode()))        # through the bridge's own validation
        self.bridge.run_pass()
        self.feed()

    def assert_converged(self):
        s, p = self.sqlite_rows(), self.pg_rows()
        self.assertEqual(p, s)
        self.assertEqual({r[0]: hashlib.sha256(r[6].encode()).hexdigest() for r in p}, {r[0]: hashlib.sha256(r[6].encode()).hexdigest() for r in s})

    def publish_all(self):
        self.bridge.run_pass()
        self.feed()

    def inject_native(self, n=3):
        for i in range(n):
            ts = self.t + 0.5 + i
            e = event(ts, self.rng)
            key = f"ts-analysis/{1000007 + i}/scte35/0"
            env = {"schema": "si.scte35.event", "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)), "ts": ts, "source_id": "file:clip.ts",
                   "producer": "ts-analysis@t", "data": {"origin": "file", "analysis_id": 1000007 + i, "path": "/media/clip.ts", "event": e}}
            self.pipe.inject("si.v1.scte35.event", json.dumps(env).encode(), key)

    def api_equal(self):
        """The legacy-shaped list of the service equals the baseline Store's for legacy rows only (native rows absent at that point)."""
        base = {"since": self.window, "until": self.t + 100}
        for f in FILTERS:
            flt = {**base, **f}
            a = self.legacy.scte35_list(flt, 2000)
            b = self.pg.scte35_list(flt, 2000)
            self.assertEqual(json.dumps(b, separators=(",", ":")), json.dumps(a, separators=(",", ":")), f)

    # ------------------------------------------------------------------ tests
    def test_tail_alone_converges_and_the_api_is_json_identical(self):
        self.insert(300)
        self.publish_all()
        self.assert_converged()
        self.assertEqual(len(self.pg_rows()), 300)
        self.api_equal()
        flt = {"since": 0, "until": self.t + 100}
        self.assertEqual(json.dumps(self.pg.scte35_facets()), json.dumps(self.legacy.scte35_facets()))
        self.assertEqual(json.dumps(self.pg.scte35_list(flt, 2000)), json.dumps(self.legacy.scte35_list(flt, 2000)))

    def test_file_streams_and_odd_rows_travel_verbatim(self):
        self.insert(20, stream="file:SCTE35_cdl.ts")
        self.legacy.db.execute("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?)",
                               (self.t + 5, "S", "c", None, None, "not json {"))
        self.legacy.db.execute("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?)",
                               (self.t + 6, "S", "c2", 7.0, "12", json.dumps({"timestamp": self.t + 6, "note": "é   NaN \"q\""})))
        self.legacy.db.commit()
        self.clock_t = self.t + 10
        self.publish_all()
        self.assert_converged()
        with self.pg._conn() as conn:
            kinds = {r[0]: r[1] for r in conn.execute("SELECT stream_id, kind FROM scte35").fetchall()}
        self.assertEqual(kinds["file:SCTE35_cdl.ts"], "file")
        self.assertEqual(self.bridge.metrics.counters["bad_rows_total"], 1)

    def test_matching_state_produces_no_sync_messages(self):
        self.insert(2500)
        self.publish_all()
        before = len(self.pipe.messages)
        self.resync()
        self.assertEqual(len(self.pipe.messages), before)
        self.assertEqual(self.bridge.last_mismatched, 0)

    def test_digest_equality_on_random_data_including_fractional_microseconds(self):
        for _ in range(400):
            self.t += 0.0000013 * self.rng.randrange(1, 900)
            self.legacy.scte35("S", event(self.t, self.rng))
        self.clock_t = self.t + 1
        self.publish_all()
        digest, upto = self.pg.digest(self.window)
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        self.assertEqual(self.bridge.tailer.digest(conn, self.window, upto), digest)
        conn.close()

    def test_delete_a_stream_is_repaired_by_anti_entropy(self):
        self.insert(1500)
        self.publish_all()
        self.legacy.delete_stream_history("Hallmark")                         # the monolith's own code path
        self.assertNotEqual(self.pg_rows(), self.sqlite_rows())
        self.resync()
        self.assert_converged()
        self.assertGreater(self.bridge.last_mismatched, 0)
        before = len(self.pipe.messages)
        self.resync()
        self.assertEqual(len(self.pipe.messages), before)                      # converged: nothing more to send
        self.api_equal()

    def test_clean_all_then_new_rows_and_native_rows_survive(self):
        self.insert(2200)
        self.publish_all()
        self.inject_native(3)
        self.feed()
        self.legacy.clean_database()                                           # DELETE FROM every table + VACUUM: ids restart
        self.insert(30, stream="AFTER")
        self.publish_all()
        self.assertEqual(self.bridge.tail_resets_total, 1)
        self.resync()
        self.assert_converged()
        self.assertEqual({r[2] for r in self.pg_rows()}, {"AFTER"})
        self.assertEqual(len(self.pg_rows("analysis")), 3)                     # anti-entropy never touches native rows
        self.assertEqual(self.pg.stats()["native_rows"], 3)

    def test_clean_all_without_new_rows_empties_the_legacy_rows(self):
        self.insert(1100)
        self.publish_all()
        self.legacy.clean_database()
        self.resync()
        self.assertEqual(self.pg_rows(), [])
        self.assert_converged()

    def test_delete_max_id_and_reuse_it(self):
        self.insert(50)
        self.publish_all()
        conn = self.legacy.db
        max_id = conn.execute("SELECT max(id) FROM scte35").fetchone()[0]
        conn.execute("DELETE FROM scte35 WHERE id=?", (max_id,))
        conn.commit()
        self.insert(1, stream="REUSED")
        self.assertEqual(conn.execute("SELECT max(id) FROM scte35").fetchone()[0], max_id)
        self.publish_all()
        self.assert_converged()
        self.assertEqual(self.pg_rows()[-1][2], "REUSED")

    def test_prune_lookalike_is_mirrored(self):
        self.insert(1200)
        self.publish_all()
        cutoff = self.window + (self.t - self.window) / 2
        self.legacy.db.execute("DELETE FROM scte35 WHERE ts < ?", (cutoff,))
        self.legacy.db.commit()
        self.resync()
        self.assert_converged()
        self.assertTrue(all(r[1] >= cutoff for r in self.pg_rows()))

    def test_rows_older_than_the_window_are_never_sent(self):
        old = Store(self.tmp / "other.db")
        self.legacy.scte35("S", event(self.window - 100, self.rng))          # ts before the window: id 1 exists in legacy
        self.insert(10)
        self.publish_all()
        self.assertEqual(len(self.pg_rows()), 10)
        self.assert_converged()                                                 # sqlite_rows() filters by the window too
        old.db.close()

    def test_lost_messages_are_repaired(self):
        self.insert(400)
        self.bridge.run_pass()
        del self.pipe.messages[100:140]                                         # a stream gap
        self.feed()
        self.assertNotEqual(self.pg_rows(), self.sqlite_rows())
        self.resync()
        self.assert_converged()

    def test_split_sync_messages_apply_correctly(self):
        self.insert(1500)
        self.publish_all()
        self.legacy.delete_stream_history("hallmark")
        self.bridge.cfg = Config.from_env({**self.cfg_env, "BRIDGE_MAX_SYNC_BYTES": "30000"})
        self.bridge.tailer.cfg = self.bridge.cfg
        before = len(self.pipe.messages)
        self.resync()
        self.assertGreater(len(self.pipe.messages) - before, 3)                  # the 1,024-row blocks were split in several messages
        self.assert_converged()

    def test_crash_after_publish_republishes_without_duplicates(self):
        self.insert(20)
        self.bridge.cfg = Config.from_env({**self.cfg_env, "BRIDGE_TEST_EXIT_AFTER_PUBLISH": "1"})
        self.bridge.tailer.cfg = self.bridge.cfg
        with self.assertRaises(SystemExit):
            self.bridge.run_pass()
        self.feed()
        restarted = Bridge(Config.from_env(self.cfg_env), SCTE35, self.pipe, self.states, ResyncQueue(), Metrics("b_"), lambda: self.clock_t)
        restarted.run_pass()
        self.feed()
        self.assert_converged()
        self.assertEqual(len(self.pg_rows()), 20)
        # the pipe holds each event once (duplicate window); without a window the (id, ts) upsert is still a no-op
        self.pipe.dedupe = False
        self.states.state = State(self.window, 0, 0.0)
        restarted.state = None
        restarted.run_pass()
        self.feed()
        self.assert_converged()
        self.assertEqual(self.pg.stats()["rows"], 20)

    def test_native_rows_dedupe_by_envelope_id_and_survive_everything(self):
        self.insert(30)
        self.inject_native(2)
        self.inject_native(2)                                                   # redelivered: same uuid, same row
        self.publish_all()
        self.feed()
        self.assertEqual(len(self.pg_rows("analysis")), 2)
        for _ in range(2):
            self.resync()
        self.assertEqual(len(self.pg_rows("analysis")), 2)
        ids = [r[0] for r in self.pg_rows("analysis")]
        self.assertTrue(all(i >= 1_000_000_000 for i in ids))
        self.assert_converged()

    def test_two_runs_of_the_bridge_on_the_same_state_keep_the_service_exact(self):
        self.insert(120)
        self.publish_all()
        other = Bridge(Config.from_env(self.cfg_env), SCTE35, self.pipe, self.states, ResyncQueue(), Metrics("b_"), lambda: self.clock_t)
        other.run_pass()                                                        # resumes from the stored cursor: publishes nothing new
        self.feed()
        self.assert_converged()
        self.assertEqual(len(self.pg_rows()), 120)

    def test_random_writer_with_deletes_converges(self):
        rng = random.Random(99)
        for step in range(40):
            op = rng.random()
            if op < 0.6:
                self.insert(rng.randrange(1, 60))
            elif op < 0.7:
                self.legacy.delete_stream_history(rng.choice(STREAMS))
            elif op < 0.78:
                mid = self.legacy.db.execute("SELECT max(id) FROM scte35").fetchone()[0] or 0
                self.legacy.db.execute("DELETE FROM scte35 WHERE id > ?", (max(0, mid - rng.randrange(1, 30)),))
                self.legacy.db.commit()
            elif op < 0.82:
                self.legacy.clean_database()
            else:
                self.publish_all()
            if step % 5 == 4:
                self.publish_all()
                self.resync()
                self.assert_converged()
        self.publish_all()
        self.resync()
        self.resync()
        self.assert_converged()
        self.api_equal()


if __name__ == "__main__":
    unittest.main()
