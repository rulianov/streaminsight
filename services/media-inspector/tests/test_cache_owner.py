"""Cycle 24 W5: media-inspector as a cache owner (PostgreSQL catalog, leader cleaner, per-pod frames cleaner, owner API).

Needs MI_TEST_DB_URL (a scratch PostgreSQL) and a baseline with streamscope.cachectl; skipped otherwise.
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

try:
    from streamscope import cachectl
except ImportError:  # baseline before cycle 24
    cachectl = None

from media_inspector import cache as cachemod
from media_inspector.config import Config

DB = os.environ.get("MI_TEST_DB_URL", "")


def cfg_for(root: Path, schema: str, **extra) -> Config:
    env = {"MI_DB_URL": DB, "MI_DB_SCHEMA": schema, "MI_CACHE_DIR": str(root), "MI_FRAMES_SIZE_LIMIT": "30Mi",
           "POD_NAME": "pod-a", **extra}
    return Config.from_env(env)


@unittest.skipUnless(DB and cachectl is not None, "MI_TEST_DB_URL and a cycle 24 baseline needed")
class OwnerTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.schema = "mi_c24_" + uuid.uuid4().hex[:8]
        with psycopg.connect(DB, autocommit=True) as conn:
            conn.execute(f'CREATE SCHEMA "{self.schema}"')
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "cache"
        for sub in ("proxy", "index", "hdr", "frames"):
            (self.root / sub).mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        cachectl.reset_registry()
        self.cfg = cfg_for(self.root, self.schema)
        cachemod.migrate(self.cfg)
        self.owner = cachectl.ContainerOwner(self.root, DB, self.schema, cachemod.SHARED_CLASSES, pod="pod-a",
                                             local_frames=True, frames_budget=cachemod.frames_budget(self.cfg),
                                             log=lambda *a, **k: None)

    def tearDown(self):
        import psycopg
        self.owner.stop()
        cachectl.reset_registry()
        self.env.stop()
        with psycopg.connect(DB, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        self.tmp.cleanup()

    def proxy(self, name: str, size: int = 200_000, age: float = 86400 * 3) -> str:
        path = self.root / "proxy" / f"{name * 40}.mp4"
        path.write_bytes(b"p" * size)
        os.utime(path, (time.time() - age, time.time() - age))
        return f"proxy/{path.name}"

    def test_frames_budget_below_the_emptydir_limit(self):
        self.assertEqual(cachemod.frames_budget(self.cfg), int(30 * (1 << 20) * 0.66))
        for i in range(8):
            folder = self.root / "frames" / f"f{i}"
            folder.mkdir()
            (folder / "1.jpg").write_bytes(b"j" * (4 << 20))
            os.utime(folder / "1.jpg", (time.time() - 3600 * (10 - i),) * 2)
            os.utime(folder, (time.time() - 3600 * (10 - i),) * 2)
        self.owner.frames_cleaner.run_cycle("test")
        total = sum(f.stat().st_size for f in (self.root / "frames").rglob("*.jpg") if ".trash" not in f.parts)
        self.assertLessEqual(total, cachemod.frames_budget(self.cfg))
        self.assertTrue((self.root / "frames" / "f7").exists())          # most recently used kept
        self.assertFalse((self.root / "frames" / "f0").exists())
        self.assertTrue((self.root / "frames" / cachectl.CATALOG_FILE).exists())     # local SQLite on the emptyDir

    def test_lease_from_another_pod_is_honoured_and_plans_cross_replicas(self):
        key = self.proxy("a")
        self.owner.handle("PUT", "/v1/cache/settings", {"grace_s": {"proxy": 0}})   # the playback just touched it
        other = cachectl.Catalog(self.root, cachectl.PgBackend.from_url(DB, self.schema))   # "pod-b" serving playback
        self.assertTrue(other.acquire(key, "session", "playback@pod-b"))
        status, plan = self.owner.handle("POST", "/v1/cache/plan", {"classes": ["proxy"]})
        self.assertEqual(status, 200)
        self.assertEqual(plan["remove_count"], 0)
        self.assertIn("proxy playback", plan["skipped"][0]["reason"])
        other.release(key, "playback@pod-b")
        status, plan = self.owner.handle("POST", "/v1/cache/plan", {"classes": ["proxy"]})
        self.assertEqual(plan["remove_count"], 1)
        # the clean reaches another replica: plans live in the catalog, not in the pod that previewed
        replica = cachectl.Cleaner(other, self.owner.settings, classes=cachemod.SHARED_CLASSES, log=lambda *a, **k: None)
        replica.shared_plans = True
        status, done = cachectl.owner_api(replica, "POST", "/v1/cache/clean", {"plan_id": plan["id"]})
        self.assertEqual((status, done["removed"]), (200, 1))
        self.assertFalse((self.root / key).exists())
        status, again = self.owner.handle("POST", "/v1/cache/clean", {"plan_id": plan["id"]})
        self.assertEqual(status, 400)                                        # a plan runs once

    def test_settings_shared_and_validated(self):
        status, out = self.owner.handle("PUT", "/v1/cache/settings", {"budgets": {"proxy": "1MiB"}})
        self.assertEqual(status, 200)
        other = cachectl.MetaSettings(cachectl.Catalog(self.root, cachectl.PgBackend.from_url(DB, self.schema)))
        self.assertEqual(other()["budgets"]["proxy"], "1MiB")                 # every replica sees it, no restart
        self.assertEqual(self.owner.handle("PUT", "/v1/cache/settings", {"low_watermark": "1%"})[0], 400)
        for name in "bcd":
            self.proxy(name, 600_000)
        self.owner.settings._cached = None
        self.owner.cleaner.run_cycle("test")
        left = list((self.root / "proxy").glob("*.mp4"))
        self.assertLessEqual(sum(p.stat().st_size for p in left), 1 << 20)

    def test_leader_election_single(self):
        backend = self.owner.catalog.backend
        a = cachectl.PgLeader(backend.connect, 991)
        b = cachectl.PgLeader(backend.connect, 991)
        self.assertTrue(a())
        self.assertFalse(b())
        a.conn.close()
        self.assertTrue(b())

    def test_remote_leases_through_the_owner_api(self):
        key = self.proxy("e")
        status, out = self.owner.handle("POST", "/v1/cache/leases", {"op": "acquire", "key": key, "holder": "pq:x@pq-pod",
                                                                     "kind": "job"})
        self.assertEqual((status, out["leased"]), (200, True))
        status, plan = self.owner.handle("POST", "/v1/cache/plan", {"classes": ["proxy"]})
        self.assertEqual(plan["remove_count"], 0)
        self.assertEqual(self.owner.handle("POST", "/v1/cache/leases", {"op": "release_holder", "holder": "pq:x@pq-pod"})[0], 200)
        self.assertEqual(self.owner.handle("POST", "/v1/cache/leases", {"op": "acquire", "key": "../etc", "holder": "h"})[0], 400)

    def test_usage_reports_frames_per_pod(self):
        (self.root / "frames" / "x").mkdir()
        (self.root / "frames" / "x" / "1.jpg").write_bytes(b"j" * 1000)
        status, usage = self.owner.handle("GET", "/v1/cache/usage", None)
        self.assertEqual(status, 200)
        frames = next(c for c in usage["classes"] if c["class"] == "frames")
        self.assertEqual(frames["entries"], 1)
        self.assertTrue(frames.get("per_pod"))


class NoOwner(unittest.TestCase):
    def test_501_without_owner(self):
        self.assertEqual(cachemod.handle(None, "GET", "/v1/cache/usage", None)[0], 501)


if __name__ == "__main__":
    unittest.main()
