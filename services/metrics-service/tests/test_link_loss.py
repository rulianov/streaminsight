"""2.8.0 `GET /api/link-loss` on PostgreSQL: the migration, the link counters of probe samples, and the same answer as the
single application for the same rows. Needs MS_TEST_DB_URL."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from metrics_service import channels
from metrics_service import schema as S
from metrics_service.api import make_context, make_handler
from metrics_service.applier import Applier
from metrics_service.config import Config
from metrics_service.ingest import Delivered, decode
from metrics_service.store import ERROR_INDEX, ERROR_PREDICATE
from streamscope import link_loss, service_state as ss
from streamscope.store import Store

from .helpers import PG_URL, partitions_for, scratch_store
from .parity import _serve, get

ROW = {"bitrate_bps": 1e6, "packets": 100, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
       "pcr_interval_max_ms": 10.0, "loss_ts_packets": 0, "socket_drops": 0, "ses_flags": 0}


def samples(base: float, seconds: int = 600):
    """``(row, srt)``: CC errors at 100 (with 2 unrecovered packets), 300 and 301; a stale second and one without `srt`."""
    cc = 0
    for i in range(seconds):
        error = i in (100, 300, 301)
        cc += error
        row = {**ROW, "ts": base + i, "cc_errors": cc, "loss_ts_packets": 14 if error else 0, "ses_flags": ss.ERRORED if error else 0}
        point = {"t": base + i, "connected": True, "stale": i == 200, "rtt_ms": 21.5, "buffer_ms": 100, "latency_ms": 120,
                 "rate_mbps": 5.0, "packetsUnique": 100, "packetsLost": 3 if i == 100 else 0,
                 "packetsDropped": 2 if i == 100 else 0, "packetsRetransmitted": 0, "packetsBelated": 0}
        yield row, None if i == 201 else point


def message(seq: int, row: dict, srt: dict | None) -> Delivered:
    data = {"origin": "probe", "shadow": False, "active": True, "boot": "b", "row": row, "srt": srt}
    env = {"schema": "si.telemetry.sample", "v": 1, "id": str(seq), "ts": row["ts"], "source_id": "ch-a",
           "producer": "probe-worker@2.7.1", "data": data}
    return Delivered("si.v1.telemetry.sample.ch-a", seq, json.dumps(env).encode())


class FakeRegistry:
    def __init__(self, url: str | None = "srt://192.0.2.1:9000") -> None:
        self.url = url

    def lookup(self, source_id: str):
        if self.url is None:
            return None, None
        return (True, self.url) if source_id == "ch-a" else (False, None)


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class LinkLoss(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = float(int(time.time()) - 900)
        cls.store = scratch_store()
        cls.applier = Applier(cls.store, partitions_for(cls.store))
        ops = [decode(message(i + 1, row, srt)) for i, (row, srt) in enumerate(samples(cls.base))]
        cls.applier.apply_batch(ops, len(ops))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.sqlite = Store(Path(cls.tmp.name) / "a.db")
        for row, srt in samples(cls.base):
            cls.sqlite.metric("ch-a", {**row, "sampled_at": row["ts"], "srt": srt})
        cls.ctx = make_context(Config.from_env({"MS_DB_URL": PG_URL, "MS_DB_SCHEMA": cls.store.schema, "MS_LEGACY_URL": ""}), cls.store)
        cls.ctx.registry = FakeRegistry()
        cls.httpd, cls.url = _serve(make_handler(cls.ctx))

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.applier.reset()
        cls.store.close_pool()
        cls.store.drop_schema()
        cls.sqlite.db.close()
        cls.tmp.cleanup()

    def setUp(self):
        self.ctx.registry = FakeRegistry()

    def call(self, query: str):
        status, _, body = get(self.url, f"/api/link-loss?{query}")
        return status, json.loads(body)

    def window(self, step: int = 1) -> str:
        return f"channel=ch-a&since={self.base}&until={self.base + 600}&step={step}"

    def test_migration_twice_and_link_columns(self):
        self.assertEqual((self.store.migrate(), self.store.migrate()), (4, 4))
        with self.store._conn() as c:
            rows = c.execute("SELECT ts - %s, link_lost, link_dropped, link_rtt_ms FROM samples_1s "
                             "WHERE ts - %s IN (100, 200, 201) ORDER BY ts", (self.base, self.base)).fetchall()
        self.assertEqual([tuple(r) for r in rows], [(100, 3, 2, 21.5), (200, None, None, None), (201, None, None, None)])
        self.assertNotIn("link_lost", self.store.rows("metrics", "ch-a", limit=1)[0])
        self.assertEqual(list(self.store.rows("metrics", "ch-a", limit=1)[0]), list(S.LEGACY_KEYS))

    def index_state(self, store):
        """``(parent index valid, partitions of samples_1s without an index of their own in it)``."""
        with store._conn() as c:
            valid = c.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)",
                              (f"{store.schema}.{ERROR_INDEX}",)).fetchone()
            parts, indexed = (c.execute("SELECT count(*) FROM pg_inherits WHERE inhparent = to_regclass(%s)",
                                        (f"{store.schema}.{name}",)).fetchone()[0] for name in (S.RAW_TABLE, ERROR_INDEX))
        return valid and valid[0], parts - indexed

    def test_error_seconds_are_read_from_the_partial_index(self):
        self.assertEqual(self.index_state(self.store), (True, 0))     # also the partitions created after the migration
        with self.store._conn() as c:
            c.execute("SET enable_seqscan = off")                     # a few rows: a full scan would be cheaper
            plan = "\n".join(r[0] for r in c.execute(
                f"EXPLAIN SELECT ts FROM samples_1s WHERE source_key = 1 AND ts >= 0 AND ({ERROR_PREDICATE}) ORDER BY ts").fetchall())
            c.execute("RESET enable_seqscan")
        self.assertIn("_source_key_ts_idx", plan)
        self.assertNotIn("Filter:", plan)                             # the index answers the whole condition
        self.assertEqual(self.store.link_errors("ch-a", self.base, self.base + 600), [self.base + 100, self.base + 300, self.base + 301])

    def test_index_is_added_to_existing_partitions_and_after_an_interrupted_run(self):
        store = scratch_store()
        try:
            with store._conn() as c:
                c.execute(f"DROP INDEX {ERROR_INDEX}")                # as 2.8.0 left the database: partitions, no index
                starts = [S.align(S.RAW_TABLE, time.time()) - i * S.HOUR for i in range(3)]
                for start in starts:
                    c.execute(S.create_partition_sql(store.schema, S.RAW_TABLE, start))
                # an earlier run stopped after the parent index and left one partition index invalid
                c.execute(f"CREATE INDEX {ERROR_INDEX} ON ONLY {S.RAW_TABLE} (source_key, ts) WHERE {ERROR_PREDICATE}")
                part = S.part_name(S.RAW_TABLE, starts[0])
                c.execute(f"CREATE INDEX {part}_errors ON {part} (source_key, ts) WHERE {ERROR_PREDICATE}")
                c.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(%s)",
                          (f"{store.schema}.{part}_errors",))
            self.assertEqual(self.index_state(store), (False, 3))
            store.migrate()
            self.assertEqual(self.index_state(store), (True, 0))
            store.migrate()
            self.assertEqual(self.index_state(store), (True, 0))
        finally:
            store.close_pool()
            store.drop_schema()

    def test_same_answer_as_sqlite(self):
        for step, resolution in ((1, "second"), (7, "second"), (60, "minute")):
            status, doc = self.call(self.window(step))
            same = link_loss.report(self.sqlite, "ch-a", "srt", self.base, self.base + 600, step)
            self.assertEqual((status, doc["resolution"]), (200, resolution))
            self.assertEqual(doc, json.loads(json.dumps(same)))
        self.assertEqual(doc["causes"]["totals"], {**dict.fromkeys(link_loss.CAUSES, 0), "link": 1, "source": 2})

    def test_seven_and_thirty_days(self):
        for days, available in ((7, True), (30, False)):
            status, doc = self.call(f"channel=ch-a&since={self.base + 600 - days * 86400}&until={self.base + 600}")
            self.assertEqual((status, doc["causes"]["available"]), (200, available))
            self.assertEqual(sum(filter(None, doc["columns"]["dropped"])), 2)

    def test_errors(self):
        for query in ("channel=ch-a&since=2&until=1", "channel=ch-a&since=x", "since=1&until=2"):
            status, doc = self.call(query)
            self.assertEqual((status, list(doc)), (400, ["error"]), query)
        self.assertEqual(self.call("channel=ch-z"), (404, {"error": "unknown input"}))

    def test_registry_not_available(self):
        self.ctx.registry = FakeRegistry(None)
        status, doc = self.call(self.window())
        self.assertEqual((status, doc["protocol"], doc["causes"]["totals"]["link"]), (200, "srt", 1))     # minute rows exist
        status, doc = self.call("channel=ch-z")
        self.assertEqual((status, doc["protocol"], doc["causes"]["events"], doc["resolution"]), (200, "", [], "none"))


class RegistryAddress(unittest.TestCase):
    def test_lookup(self):
        def client(status, doc):
            return SimpleNamespace(request=lambda *a, **k: (status, {}, json.dumps(doc).encode()))
        for status, doc, answer in ((200, {"id": "ch-a", "url": "rist://192.0.2.1:8000"}, (True, "rist://192.0.2.1:8000")),
                                    (404, {"error": "unknown input"}, (False, None)), (404, {"error": "not found"}, (None, None)),
                                    (500, {}, (None, None))):
            self.assertEqual(channels.Registry(client(status, doc)).lookup("ch-a"), answer)
        self.assertEqual(channels.Registry(None).lookup("ch-a"), (None, None))


if __name__ == "__main__":
    unittest.main()
