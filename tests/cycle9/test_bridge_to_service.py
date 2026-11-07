"""Local end-to-end of the cycle 9 packages without NATS: the REAL baseline Store (legacy writer: Store.metric, pid_metrics, srt_metric,
clean_database, delete_stream_history) -> legacy-bridge 1.2.0 passes (TsBridge) -> the published messages, in order, -> metrics-service decode/apply
on PostgreSQL -> the service's legacy rows must equal SQLite (digest equality and bit-equal values), also after deletes (anti-entropy repairs through
the real request/sync protocol), restarts with a lost cursor (duplicates) and phantom rows.

Run (repository root; packages importable):
    MS_TEST_DB_URL=postgresql://... PYTHONPATH=services/legacy-bridge/src:services/metrics-service/src:src python -m unittest discover -s tests/cycle9 -p "test_bridge*.py"
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from streamscope.store import Store

from legacy_bridge import log as lb_log
from legacy_bridge.config import Config as BridgeConfig
from legacy_bridge.metrics import Metrics as BridgeMetrics
from legacy_bridge.state import MemoryState
from legacy_bridge.tstail import TsBridge, TsResyncQueue, digest as sqlite_digest, ts_reply_for
from metrics_service import log as ms_log
from metrics_service import schema as S
from metrics_service.antientropy import AntiEntropy
from metrics_service.applier import Applier
from metrics_service.config import Config
from metrics_service.ingest import Delivered, decode
from metrics_service.metrics import Metrics
from metrics_service.partitions import Partitions
from metrics_service.store import PgStore

lb_log.QUIET = ms_log.QUIET = True
PG_URL = os.environ.get("MS_TEST_DB_URL")
TABLES = ("metrics", "pid_metrics", "srt_metrics")
STREAMS = ["alpha", "we.ird id", "SRT-1"]


class Pub:
    def __init__(self):
        self.messages = []
        self.fail = None

    def publish(self, messages):
        if self.fail:
            raise self.fail
        self.messages.extend(messages)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="c9-e2e-"))
        self.legacy = Store(self.tmp / "streamscope.db")
        self.legacy.db.execute("PRAGMA synchronous=OFF")
        self.base = float(int(time.time()) - 2 * 3600)
        self.clock = Clock(self.base - 1)
        self.pub = Pub()
        self.stores = {t: MemoryState() for t in TABLES}
        self.queue = TsResyncQueue()
        self.make_bridge()
        self.store = PgStore(PG_URL, "test_e2e_" + os.urandom(4).hex(), pool_size=2)
        self.store.migrate()
        self.cfg = Config.from_env({"MS_DB_URL": "x", "MS_ANTI_ENTROPY_ALL_S": "0"})
        self.applier = Applier(self.store, Partitions(self.store, 192, 30))
        self.seq = 0
        self.fed = 0
        self.rng = random.Random(4)
        self.bridge.run_pass()                       # first start: window = base - 1

    def tearDown(self):
        self.applier.reset()
        self.store.close_pool()
        self.store.drop_schema()

    def make_bridge(self):
        cfg = BridgeConfig.from_env({"BRIDGE_DB": str(self.tmp / "streamscope.db"), "BRIDGE_TABLES": ",".join(TABLES), "BRIDGE_VERSION": "1.2.0-test"})
        self.bridge = TsBridge(cfg, self.pub, self.stores, self.queue, BridgeMetrics("b_"), self.clock)

    # ------------------------------------------------------------------ legacy writer
    def write(self, seconds, start):
        for i in range(seconds):
            ts = start + i
            for k, sid in enumerate(STREAMS):
                t = ts + 0.0003 * (k + 1)
                net = {c: self.rng.uniform(0, 1e4) for c in Store.NETWORK_COLUMNS}
                self.legacy.metric(sid, {"sampled_at": t, "bitrate_bps": self.rng.uniform(1e6, 8e6), "packets": i, "cc_errors": self.rng.randrange(3),
                                         "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": self.rng.uniform(0, 40), "network": net})
                if sid == "SRT-1":
                    self.legacy.srt_metric(sid, {"connected": True, "stale": False, "t": t, "rtt_ms": self.rng.uniform(1, 80), "buffer_ms": self.rng.uniform(0, 5000),
                                                 "latency_ms": 120.0, "rate_mbps": self.rng.uniform(1, 40), "packetsUnique": self.rng.randrange(2000),
                                                 "packetsLost": self.rng.randrange(3), "packetsDropped": 0, "packetsRetransmitted": self.rng.randrange(4),
                                                 "packetsBelated": 0})
            if i % 60 == 59:
                for sid in STREAMS:
                    self.legacy.pid_metrics(sid, ts + 0.5, {p: self.rng.uniform(1e3, 1e6) for p in (0, 256, 257, 4096)})

    def pump(self, until):
        """Run bridge passes up to `until` (fake time), feeding every published message to the service in stream order."""
        while self.clock.t < until:
            self.clock.t += 5
            self.bridge.run_pass()
        self.feed()

    def feed(self):
        msgs = self.pub.messages[self.fed:]
        self.fed = len(self.pub.messages)
        for i in range(0, len(msgs), 500):
            ops = []
            for m in msgs[i:i + 500]:
                self.seq += 1
                op = decode(Delivered(m.subject, self.seq, m.payload))
                if op is not None:
                    ops.append(op)
            self.applier.apply_batch(ops, self.seq)

    # ------------------------------------------------------------------ comparison
    def sqlite_ro(self):
        return sqlite3.connect(f"file:{self.tmp / 'streamscope.db'}?mode=ro", uri=True)

    def digests(self, floor, upto, table):
        local = sqlite_digest(self.sqlite_ro(), table, floor, upto, None)
        remote = self.store.digest(table, floor, upto, None)
        return local, remote

    def assert_equal_state(self, upto=None, tables=("metrics", "pid_metrics")):
        window = self.bridge.window_start_ts("metrics")
        upto = upto or self.clock.t - 10
        for table in tables:
            local, remote = self.digests(window, upto, table)
            self.assertEqual(local, remote, table)
            self.assertGreater(len(local), 0, table)

    def repair(self, rounds=2):
        """The anti-entropy protocol through the real request path: service digest -> bridge parse/reply -> bridge pass -> sync parts -> service."""
        class Source:
            def request(_, subject, payload, timeout):
                return ts_reply_for(payload, self.queue, TABLES, self.bridge.window_start_ts)
        ae = AntiEntropy(self.cfg, self.store, Source(), Metrics("ae_"), self.clock)
        for _ in range(rounds):
            for t in TABLES:
                ae.run(t, None, recent=False)
            self.clock.t += 1
            self.bridge.run_pass()
            self.feed()

    # ------------------------------------------------------------------ tests
    def test_rows_flow_and_equal_sqlite(self):
        self.write(600, self.base)
        self.pump(self.base + 700)
        self.assert_equal_state()
        with self.store._conn() as c:
            rows = c.execute("SELECT s.source_id, count(*) FROM samples_1s t JOIN sources s USING (source_key) GROUP BY 1 ORDER BY 1").fetchall()
        self.assertEqual({r[0] for r in rows}, set(STREAMS))
        self.assertTrue(all(r[1] == 600 for r in rows))
        # values bit-equal, not just keys
        db = self.sqlite_ro()
        cols = ", ".join(S.ROW_COLUMNS)
        for sid in STREAMS:
            want = db.execute(f"SELECT ts, {cols} FROM metrics WHERE stream_id=? ORDER BY ts", (sid,)).fetchall()
            with self.store._conn() as c:
                got = c.execute(f"SELECT t.ts, {', '.join('t.' + x for x in S.ROW_COLUMNS)} FROM samples_1s t JOIN sources s USING (source_key) "
                                f"WHERE s.source_id = %s ORDER BY t.ts", (sid,)).fetchall()
            self.assertEqual([tuple(r) for r in want], [tuple(r) for r in got], sid)

    def test_srt_rows_including_the_open_minute_equal_sqlite(self):
        self.write(300, self.base)
        self.pump(self.base + 400)
        db = self.sqlite_ro()
        want = db.execute(f"SELECT ts, {', '.join(S.SRT_COLUMNS)} FROM srt_metrics WHERE stream_id='SRT-1' ORDER BY ts").fetchall()
        with self.store._conn() as c:
            got = c.execute(f"SELECT t.ts, {', '.join('t.' + x for x in S.SRT_COLUMNS)} FROM srt_1m t JOIN sources s USING (source_key) "
                            f"WHERE s.source_id = 'SRT-1' ORDER BY t.ts").fetchall()
        self.assertEqual(len(want), len(got))
        self.assertEqual([tuple(r) for r in want], [tuple(r) for r in got])

    def test_bridge_restart_with_a_lost_cursor_republishes_without_changing_the_service(self):
        self.write(300, self.base)
        self.pump(self.base + 400)
        before = self.store.digest("metrics", 0, self.clock.t + 1)
        for t in TABLES:                                                  # the KV state was lost after the PubAcks: the cursors restart at the window
            self.stores[t].state = type(self.stores[t].state)(self.stores[t].state.window_start_ts, {})
        self.make_bridge()
        self.pump(self.base + 410)
        self.assertEqual(self.store.digest("metrics", 0, self.clock.t + 1), before)
        self.assert_equal_state()
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM (SELECT 1 FROM samples_1s GROUP BY source_key, ts HAVING count(*) > 1) d").fetchone()[0], 0)

    def test_deleted_stream_history_and_phantom_rows_are_repaired(self):
        self.write(900, self.base)
        self.pump(self.base + 1000)
        self.assert_equal_state()
        self.legacy.delete_stream_history("alpha")                        # the real baseline methods
        self.legacy.db.execute("DELETE FROM metrics WHERE stream_id='we.ird id' AND ts BETWEEN ? AND ?", (self.base + 100, self.base + 160))
        self.legacy.db.commit()
        with self.store._conn() as c:                                     # a phantom row the legacy never had
            key = c.execute("SELECT source_key FROM sources WHERE source_id='SRT-1'").fetchone()[0]
            c.execute("INSERT INTO samples_1s (source_key, ts, origin, bitrate_bps, packets, cc_errors, tei_errors, sync_errors, rtp_loss, pcr_interval_max_ms) "
                      "VALUES (%s, %s, 1, 1, 1, 0, 0, 0, 0, 0)", (key, self.base + 500.5))
        local, remote = self.digests(self.bridge.window_start_ts("metrics"), self.clock.t - 10, "metrics")
        self.assertNotEqual(local, remote)
        self.repair(rounds=2)
        self.assert_equal_state()
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM samples_1s t JOIN sources s USING (source_key) WHERE s.source_id = 'alpha'").fetchone()[0], 0)

    def test_the_whole_table_cleaned_in_legacy_is_repaired(self):
        self.write(300, self.base)
        self.pump(self.base + 400)
        self.legacy.clean_database()                                      # DELETE of every table, then VACUUM
        self.repair(rounds=1)
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM samples_1s WHERE origin = 1").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT count(*) FROM pid_1m WHERE origin = 1").fetchone()[0], 0)

    def test_probe_rows_are_never_touched_by_anti_entropy(self):
        self.write(300, self.base)
        self.pump(self.base + 400)
        op = {"op": "sample", "seq": self.seq + 1, "source_id": "alpha", "origin": 2, "ts": self.base + 450.5, "active": True, "boot": "b",
              "row": {"bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0}, "srt": None}
        self.applier.apply_batch([op], op["seq"])
        self.seq += 1
        self.repair(rounds=1)
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM samples_1s WHERE origin = 2").fetchone()[0], 1)

    def test_publish_failure_loses_nothing(self):
        self.write(200, self.base)
        self.pub.fail = RuntimeError("nats down")
        self.clock.t = self.base + 100
        for _ in range(3):
            self.bridge.run_pass()
        self.pub.fail = None
        self.pump(self.base + 300)
        self.assert_equal_state()


if __name__ == "__main__":
    unittest.main()
