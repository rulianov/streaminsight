"""Cycle 24: pq-service and the media cache (signature lease routing, PQ results of deleted files)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pq_service import cache
from pq_service.config import Config


class FakeCatalog:
    def __init__(self, jobs):
        self.jobs = jobs
        self.deleted = []

    def list(self):
        return list(self.jobs)

    def delete(self, job_id):
        self.deleted.append(job_id)
        self.jobs = [j for j in self.jobs if j["id"] != job_id]
        return {"deleted": job_id}


def job(job_id, ref, out, status="complete"):
    return {"id": job_id, "status": status, "reference": {"path": ref, "name": Path(ref).name},
            "output": {"path": out, "name": Path(out).name}}


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kept = self.root / "kept.ts"
        self.kept.write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def cfg(self, **env):
        return Config.from_env({"PQ_DB_URL": "x", "PQ_RESULTS_DIR": str(self.root / "results"), **env})

    def test_results_of_deleted_files_only(self):
        gone = str(self.root / "gone.ts")
        catalog = FakeCatalog([job("1700000000-aaaaaaaa", gone, gone), job("1700000001-bbbbbbbb", str(self.kept), gone),
                               job("1700000002-cccccccc", gone, gone, "running")])
        status, listing = cache.handle(catalog, self.cfg(), "GET", "/v1/cache/results", None)
        self.assertEqual(listing["eligible"], ["pq:1700000000-aaaaaaaa"])
        status, out = cache.handle(catalog, self.cfg(), "POST", "/v1/cache/results/clean",
                                   {"ids": ["pq:1700000000-aaaaaaaa", "pq:1700000001-bbbbbbbb", "pq:1700000002-cccccccc"],
                                    "confirmation": "DELETE"})
        self.assertEqual((status, out["removed"], catalog.deleted), (200, 1, ["1700000000-aaaaaaaa"]))
        self.assertEqual(cache.handle(catalog, self.cfg(), "POST", "/v1/cache/results/clean", {"ids": []})[0], 400)

    def test_worker_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            cache.worker_env(self.cfg(PQ_CACHE_OWNER_URL="http://mb/"))
            self.assertEqual((os.environ["CACHECTL_BACKEND"], os.environ["CACHECTL_OWNER_URL"]), ("remote", "http://mb"))
        with mock.patch.dict(os.environ, {}, clear=False):
            readonly = self.root / "ro"
            readonly.mkdir()
            readonly.chmod(0o500)
            try:
                if not os.access(readonly, os.W_OK):     # (root can write anyway)
                    cache.worker_env(self.cfg(PQ_SIG_CACHE_DIR=str(readonly)))
                    self.assertEqual(os.environ.get("CACHECTL"), "off")
            finally:
                readonly.chmod(0o700)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CACHECTL", None)
            cache.worker_env(self.cfg(PQ_SIG_CACHE_DIR=str(self.root)))
            self.assertNotIn("CACHECTL", os.environ)
            self.assertNotEqual(os.environ.get("CACHECTL_BACKEND"), "remote")


if __name__ == "__main__":
    unittest.main()
