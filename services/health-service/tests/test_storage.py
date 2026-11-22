"""Cycle 19 (design B.3): disk usage in the cluster. Leader-only bounded walk + PostgreSQL / JetStream sizes stored in `storage_report`; every replica
serves the `storage` block from it. Pure parts use fakes; the store, the leader path and the API need PostgreSQL (HS_TEST_DB_URL)."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

import psycopg

from health_service import storage as S
from health_service.config import Config
from health_service.store import FencedError

from .helpers import Stack, needs_db

CATS = [{"key": "captures", "label": "Captures", "claim": "si-media", "mount": "MNT", "subdir": "captures"},
        {"key": "pq", "label": "PQ files", "claim": "si-media", "mount": "MNT", "subdir": "pq", "breakdown": True, "labels": {"references": "References"}},
        {"key": "media_other", "label": "Other on si-media", "claim": "si-media", "mount": "MNT", "subdir": "", "breakdown": True}]


def tree() -> tuple[tempfile.TemporaryDirectory, list[dict]]:
    d = tempfile.TemporaryDirectory()
    root = Path(os.path.realpath(d.name))
    for rel, size in (("captures/a.ts", 300_000), ("pq/references/r.yuv", 100_000), ("staging/x", 20_000)):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(os.urandom(size))
    return d, [{**c, "mount": str(root)} for c in CATS]


class FakeStore:
    def __init__(self, dbs=(("health", 9_000_000), ("metrics", 2_000_000_000)), fail=False):
        self.dbs, self.fail, self.put, self.row = list(dbs), fail, [], None

    def q(self, sql, params=None):
        if self.fail:
            raise psycopg.OperationalError("down")
        if "pg_database" in sql:
            return self.dbs
        return [("public", 8_000_000), ("hs15scratch", 100)]

    def storage_put(self, epoch, rid, body):
        self.put.append((epoch, rid, body))
        self.row = {"id": rid, "at": body["at"], "body": json.loads(json.dumps(body)), "epoch": epoch}

    def storage_get(self, rid):
        if self.fail:
            raise psycopg.OperationalError("down")
        return self.row


class Spec(unittest.TestCase):
    def test_logical_paths_and_pvc_filesystem_ids(self):
        spec = S.build_spec([{"key": "captures", "label": "Captures", "claim": "si-media", "mount": "/mnt/si-media", "subdir": "captures"},
                             {"key": "media_other", "claim": "si-media", "mount": "/mnt/si-media/", "subdir": ""}])
        a, b = spec["categories"]
        self.assertEqual((a["path"], a["display_path"], a["fs_id"], a["kind"]), ("/mnt/si-media/captures", "pvc:si-media/captures", "pvc:si-media", "dir"))
        self.assertEqual((b["path"], b["display_path"], b["label"]), ("/mnt/si-media", "pvc:si-media", "media_other"))

    def test_config_defaults_15_minutes_and_the_chart_shape(self):
        cfg = Config.from_env({})
        self.assertEqual((cfg.storage_interval_s, cfg.storage_timeout_s, cfg.storage_max_entries, cfg.telemetry_recent_s), (900.0, 120.0, 2_000_000, 600.0))
        self.assertEqual([c["key"] for c in cfg.storage], ["captures", "uploads", "pq", "media_other", "cache"])
        self.assertEqual(Config.from_env({"HS_STORAGE_CATEGORIES": "[]"}).storage, ())
        with self.assertRaises(ValueError):
            Config.from_env({"HS_STORAGE_CATEGORIES": '[{"key": "x"}]'})


class Runner(unittest.TestCase):
    def setUp(self):
        self.d, cats = tree()
        self.spec = S.build_spec(cats)
        self.store = FakeStore()
        self.clock = [1000.0]
        self.js = lambda url: {"key": "jetstream", "label": "NATS JetStream", "path": "JetStream file storage", "kind": "service", "bytes": 5_000_000,
                               "files": None, "children": [{"name": "EVENTS", "label": "stream EVENTS", "bytes": 5_000_000}]}
        self.r = S.StorageRunner(self.store, self.spec, interval_s=900, timeout_s=20, nats_url="nats://x", clock=lambda: self.clock[0], threaded=False,
                                 jetstream_fn=self.js)

    def tearDown(self):
        self.d.cleanup()

    def test_first_scan_after_the_delay_then_every_interval(self):
        self.assertFalse(self.r.due(1000.0, 7))
        self.assertFalse(self.r.due(1029.0, 7))
        self.assertTrue(self.r.due(1030.0, 7))
        self.assertFalse(self.r.due(1500.0, 7))
        self.assertTrue(self.r.due(1930.0, 7))
        self.assertEqual(len(self.store.put), 2)
        epoch, rid, body = self.store.put[0]
        self.assertEqual((epoch, rid, body["errors"], body["next_at"]), (7, "cluster", [], 1930.0))
        self.assertEqual([c["key"] for c in body["scan"]["categories"]], ["captures", "pq", "media_other"])
        self.assertEqual([e["key"] for e in body["extra"]], ["postgres", "jetstream"])
        pg = body["extra"][0]
        self.assertEqual((pg["bytes"], [k["label"] for k in pg["children"]]), (2_009_000_000, ["database metrics", "database health"]))

    def test_partial_failures_are_reported_not_fatal(self):
        self.store.fail = True

        def broken(url):
            raise TimeoutError()
        self.r.jetstream_fn = broken
        body = None
        self.store.storage_put = lambda e, i, b: self.store.put.append(b)
        self.r.run_once(1)
        body = self.store.put[0]
        self.assertEqual(body["errors"], ["PostgreSQL sizes unavailable: down", "JetStream usage unavailable: TimeoutError"])
        self.assertIsNotNone(body["scan"])

    def test_a_fenced_leader_stores_nothing_and_does_not_raise(self):
        def fenced(*a):
            raise FencedError("epoch changed")
        self.store.storage_put = fenced
        self.assertIsNone(self.r.run_once(1))
        self.assertEqual(self.r.runs, 0)

    def test_threaded_runs_never_overlap(self):
        gate = threading.Event()
        calls = []

        def slow(spec, deadline, max_entries):
            calls.append(1)
            gate.wait(5)
            return {"scanned_at": 1.0, "duration_s": 0.1, "entries": 0, "complete": True, "categories": []}
        r = S.StorageRunner(self.store, self.spec, interval_s=1, postgres=False, jetstream=False, clock=lambda: self.clock[0], threaded=True,
                            first_delay_s=0, scan_fn=slow)
        self.assertTrue(r.due(1000.0, 1))
        self.assertFalse(r.due(1005.0, 1))                                  # still running: not started again
        gate.set()
        r.thread.join(5)
        self.assertEqual(len(calls), 1)

    def test_pg_sizes_falls_back_to_schemas_when_only_the_own_database_is_visible(self):
        pg = S.pg_sizes(FakeStore(dbs=[("health", 9_000_000)]))
        self.assertEqual([k["label"] for k in pg["children"]], ["schema public", "schema hs15scratch"])


class View(unittest.TestCase):
    def setUp(self):
        self.d, cats = tree()
        self.spec = S.build_spec(cats)
        self.store = FakeStore()
        self.clock = [1000.0]
        self.view = S.StorageView(self.store, self.spec, 900.0, lambda: self.clock[0], ttl_s=30, parts=lambda: [])

    def tearDown(self):
        self.d.cleanup()

    def test_pending_then_the_leaders_report_with_pvc_filesystem_and_services(self):
        b = self.view.block()
        self.assertEqual((b["state"], b["categories"], b["filesystems"]), ("pending", [], []))
        S.StorageRunner(self.store, self.spec, postgres=True, jetstream=False, threaded=False, first_delay_s=0, clock=lambda: 1000.0).due(1000.0, 1)
        self.assertEqual(self.view.block()["state"], "pending")             # 30 s cache
        self.clock[0] += 31
        b = self.view.block()
        self.assertEqual(b["state"], "ok")
        self.assertEqual([f["id"] for f in b["filesystems"]], ["pvc:si-media"])
        self.assertEqual(b["filesystems"][0]["label"], "pvc:si-media")
        cats = {c["key"]: c for c in b["categories"]}
        self.assertEqual(cats["captures"]["path"], "pvc:si-media/captures")
        self.assertEqual(cats["media_other"]["files"], 1)                    # staging/x only: captures and pq are their own categories
        self.assertIsNone(cats["postgres"]["fs"])
        self.assertEqual(b["app_bytes"], sum(c["bytes"] for c in b["categories"]))

    def test_database_down_serves_the_last_block(self):
        S.StorageRunner(self.store, self.spec, postgres=False, jetstream=False, threaded=False, first_delay_s=0).due(1000.0, 1)
        first = self.view.block()
        self.store.fail = True
        self.clock[0] += 60
        self.assertIs(self.view.block(), first)


@needs_db
class Cluster(unittest.TestCase):
    def setUp(self):
        self.d, cats = tree()
        self.s = Stack(env={"HS_STORAGE_CATEGORIES": json.dumps(cats), "HS_STORAGE_JETSTREAM": "false"})

    def tearDown(self):
        self.s.close()
        self.d.cleanup()

    def test_only_the_leader_scans_and_every_replica_reads_the_stored_report(self):
        standby = Stack(schema=self.s.schema, pod="pod-b", clock=self.s.clock, kube=self.s.kube, store=self.s.store,
                        env={"HS_STORAGE_CATEGORIES": self.s.cfg and json.dumps([dict(c) for c in self.s.cfg.storage]), "HS_STORAGE_JETSTREAM": "false"})
        self.s.activate()
        self.assertFalse(standby.runtime.elector.try_acquire_or_renew())
        self.assertFalse(standby.runtime.active)                           # a standby never reaches periodic(), so it never scans
        self.s.runtime.periodic(self.s.clock(), "s")
        self.assertIsNone(self.s.store.storage_get("cluster"))              # first scan only 30 s after taking over
        self.s.clock.t += 31
        self.s.runtime.periodic(self.s.clock(), "s")
        row = self.s.store.storage_get("cluster")
        self.assertEqual(row["epoch"], self.s.runtime.epoch)
        self.assertEqual([e["key"] for e in row["body"]["extra"]], ["postgres"])
        self.assertGreater(row["body"]["extra"][0]["bytes"], 0)              # real pg_database_size
        block = standby.context().storage.block()                           # the standby's API serves it
        self.assertEqual(block["state"], "ok")
        self.assertEqual({c["key"] for c in block["categories"]}, {"captures", "pq", "media_other", "postgres"})

    def test_a_stale_epoch_cannot_write_the_report(self):
        self.s.activate()
        self.s.store.become_leader("someone-else")
        with self.assertRaises(FencedError):
            self.s.store.storage_put(self.s.runtime.epoch, "cluster", {"scan": None})
        self.assertIsNone(self.s.store.storage_get("cluster"))


if __name__ == "__main__":
    unittest.main()
