"""Cycle 24: media-batch cache ownership (results of deleted files, job lease parameter, owner API without cachectl)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from media_batch import cache
from media_batch.config import Config

from .memory_store import MemoryStore


class FakeCatalog:
    def __init__(self):
        self.events = []

    def event(self, *args, **kwargs):
        self.events.append(args)


class FakeOwner:
    def __init__(self):
        self.catalog = FakeCatalog()

    def handle(self, method, path, body):
        return 200, {"owner": True, "path": path}


class Results(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cfg = Config.from_env({"MB_DB_URL": "x", "MB_CACHE_DIR": str(root / "cache")})
        jobs = root / "cache" / "media-jobs"
        (jobs / "artifacts").mkdir(parents=True)
        self.kept = root / "kept.ts"
        self.kept.write_bytes(b"x")
        self.gone = "a" * 64
        self.half = "b" * 64
        self.caps = "c" * 64
        (jobs / f"{self.gone}.json").write_text(json.dumps({"a": str(root / "x.ts"), "b": str(root / "y.ts")}))
        (jobs / "artifacts" / self.gone).mkdir()
        (jobs / "artifacts" / self.gone / "e.srt").write_text("1")
        (jobs / f"{self.half}.json").write_text(json.dumps({"a": str(self.kept), "b": str(root / "y.ts")}))
        (jobs / f"{self.caps}.json").write_text(json.dumps({"cues": []}))
        self.store = MemoryStore()
        self.owner = FakeOwner()

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_results_of_deleted_files(self):
        status, listing = cache.handle(self.owner, self.cfg, self.store, "GET", "/v1/cache/results", None)
        self.assertEqual(status, 200)
        self.assertEqual(listing["eligible"], [f"align:{self.gone}"])
        self.assertEqual(cache.handle(self.owner, self.cfg, self.store, "POST", "/v1/cache/results/clean",
                                      {"ids": [f"align:{self.gone}"], "confirmation": "yes"})[0], 400)
        status, out = cache.handle(self.owner, self.cfg, self.store, "POST", "/v1/cache/results/clean",
                                   {"ids": [f"align:{self.gone}", f"align:{self.half}", f"captions:{self.caps}"],
                                    "confirmation": "DELETE"})
        self.assertEqual(out["removed"], 1)
        self.assertEqual({s["id"]: s["reason"] for s in out["skipped"]},
                         {f"align:{self.half}": "its source files exist", f"captions:{self.caps}": "its source files exist"})
        root = self.cfg.cache_path / "media-jobs"
        self.assertFalse((root / f"{self.gone}.json").exists())
        self.assertFalse((root / "artifacts" / self.gone).exists())
        self.assertTrue((root / f"{self.half}.json").exists())

    def test_other_paths_go_to_the_owner_and_501_without_one(self):
        self.assertEqual(cache.handle(self.owner, self.cfg, self.store, "GET", "/v1/cache/usage", None)[1]["owner"], True)
        self.assertEqual(cache.handle(None, self.cfg, self.store, "GET", "/v1/cache/usage", None)[0], 501)

    def test_job_spec(self):
        spec = cache.job_spec("align", "f" * 64)
        if cache.cachectl is None:
            self.assertIsNone(spec)
        else:
            self.assertEqual(spec, {"holder": "align:ffffffff", "pin_days": 0})
        self.assertIsNone(cache.job_spec("audio", "f" * 40))


if __name__ == "__main__":
    unittest.main()
