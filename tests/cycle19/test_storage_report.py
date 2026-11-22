"""Cycle 19 WS2: the `storage` block of GET /api/health (design B.2 contract) and the StorageScanner runner."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from streamscope import diskusage as D
from streamscope.health import HealthSampler, StorageScanner, storage_spec

STORAGE_KEYS = ["state", "error", "scanned_at", "duration_s", "entries", "complete", "interval_s", "next_at", "app_bytes", "filesystems", "categories"]
FS_KEYS = ["id", "mount", "fstype", "total_bytes", "used_bytes", "free_bytes", "reserved_bytes", "used_percent", "attributed_bytes", "other_bytes",
           "categories"]
CATEGORY_KEYS = {"key", "label", "path", "fs", "bytes", "apparent_bytes", "files", "complete", "unreadable", "live", "share_fs_percent",
                 "share_app_percent"}
DISK_KEYS = ["label", "path", "total_bytes", "free_bytes", "used_percent"]          # unchanged since cycle 0: DISK_LOW rules and health-service use it


def write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))


class Report(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(self.dir.name))
        self.root = root
        write(root / "lib" / "captures" / "c.ts", 200_000)
        write(root / "lib" / "cache" / "proxy" / "p.mp4", 300_000)
        write(root / "lib" / "pq" / "references" / "r.yuv", 100_000)
        write(root / "lib" / "streamscope.db", 50_000)
        write(root / "lib" / "deployment-backup-1" / "x", 40_000)
        write(root / "extra" / "backup.tar", 10_000)
        self.settings = {"database": str(root / "lib" / "streamscope.db"), "media_dirs": [],
                         "storage_extra_paths": [{"label": "Backups", "path": str(root / "extra")}]}
        self.spec = storage_spec(self.settings, root / "lib" / "captures", root / "lib" / "captures" / "uploads", root / "lib" / "cache")

    def tearDown(self):
        self.dir.cleanup()

    def test_contract_keys_one_filesystem_shares_and_not_attributed(self):
        scan = D.scan(self.spec, 30, 100000)
        block = D.report(scan, self.spec, "ok", "", 300.0, 123.0, [])
        self.assertEqual(list(block), STORAGE_KEYS)
        self.assertEqual(len(block["filesystems"]), 1)                      # every category is on the same filesystem: listed once
        fs = block["filesystems"][0]
        self.assertEqual(list(fs), FS_KEYS)
        self.assertTrue(fs["id"].startswith("fs:"))
        for c in block["categories"]:
            self.assertLessEqual(CATEGORY_KEYS, set(c), c["key"])
            self.assertEqual(c["fs"], fs["id"])
        keys = [c["key"] for c in block["categories"]]
        self.assertEqual(keys, ["captures", "uploads", "pq", "cache", "database", "data_other", "extra:0"])
        app = sum(c["bytes"] for c in block["categories"] if not c["key"].startswith("extra:"))
        self.assertEqual(block["app_bytes"], app)
        self.assertEqual(fs["attributed_bytes"], app + next(c["bytes"] for c in block["categories"] if c["key"] == "extra:0"))
        self.assertEqual(fs["other_bytes"], max(0, fs["used_bytes"] - fs["attributed_bytes"]))
        cache = next(c for c in block["categories"] if c["key"] == "cache")
        self.assertAlmostEqual(cache["share_app_percent"], round(100 * cache["bytes"] / app, 1))
        self.assertAlmostEqual(cache["share_fs_percent"], round(100 * cache["bytes"] / fs["total_bytes"], 1))
        self.assertIsNone(next(c for c in block["categories"] if c["key"] == "extra:0")["share_app_percent"])
        self.assertEqual([k["label"] for k in cache["children"]], ["MP4 proxies"])
        db = next(c for c in block["categories"] if c["key"] == "database")
        self.assertTrue(db["live"])
        self.assertEqual([k["label"] for k in db["children"]], ["Main database"])
        json.dumps(block)

    def test_database_is_live_and_other_bytes_are_clamped(self):
        scan = D.scan(self.spec, 30, 100000)
        write(self.root / "lib" / "streamscope.db-wal", 64_000)             # after the scan: the live stat sees it
        fake = {"total_bytes": 10_000_000, "used_bytes": 1_000, "free_bytes": 9_000_000, "reserved_bytes": 0, "used_percent": 0.0}
        with mock.patch.object(D, "statfs", lambda p: dict(fake)):
            block = D.report(scan, self.spec, "ok", "", 300.0, None, [])
        db = next(c for c in block["categories"] if c["key"] == "database")
        self.assertEqual(db["files"], 2)
        self.assertEqual(block["filesystems"][0]["other_bytes"], 0)       # used < attributed (e.g. a sparse or just deleted file): never negative

    def test_two_filesystems_are_grouped_by_device(self):
        scan = D.scan(self.spec, 30, 100000)
        real_stat = os.stat
        extra = str(self.root / "extra")

        class Fake:
            def __init__(self, st, dev):
                self.st, self.st_dev = st, dev

            def __getattr__(self, name):
                return getattr(self.st, name)

        def fake_stat(path, *a, **k):
            st = real_stat(path, *a, **k)
            return Fake(st, 4242) if str(path).startswith(extra) else st
        with mock.patch.object(D.os, "stat", fake_stat):
            block = D.report(scan, self.spec, "ok", "", 300.0, None, [])
        ids = [f["id"] for f in block["filesystems"]]
        self.assertEqual(len(ids), 2)
        self.assertIn("fs:4242", ids)
        self.assertEqual(next(f for f in block["filesystems"] if f["id"] == "fs:4242")["categories"], ["extra:0"])

    def test_partitions_name_the_mount_and_fstype(self):
        scan = D.scan(self.spec, 30, 100000)
        block = D.report(scan, self.spec, "ok", "", 300.0, None, [{"mount": str(self.root), "fstype": "ext4"}, {"mount": "/", "fstype": "apfs"}])
        self.assertEqual((block["filesystems"][0]["mount"], block["filesystems"][0]["fstype"]), (str(self.root), "ext4"))

    def test_pending_before_the_first_scan(self):
        block = D.report(None, self.spec, "pending", "", 300.0, 99.0, [])
        self.assertEqual((block["state"], block["scanned_at"], block["complete"]), ("pending", None, False))
        self.assertEqual([c["key"] for c in block["categories"]], ["database"])     # only the live stat


class Scanner(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(self.dir.name))
        write(root / "captures" / "a", 1000)
        self.spec = {"categories": [{"key": "captures", "label": "Captures", "path": str(root / "captures"), "kind": "dir"}]}

    def tearDown(self):
        self.dir.cleanup()

    def test_real_child_process_isolated_low_priority(self):
        s = StorageScanner(self.spec, first_delay_s=0, timeout_s=10)
        cmd = s.command()
        self.assertIn("-I", cmd)
        self.assertEqual(cmd[-1], os.path.abspath(D.__file__))
        s.run_once()
        self.assertEqual((s.state, s.error), ("ok", ""))
        self.assertEqual(s.result["categories"][0]["files"], 1)
        block = s.report()
        self.assertEqual((block["state"], block["interval_s"]), ("ok", 300.0))

    def test_timeout_sets_error_and_keeps_the_previous_result(self):
        s = StorageScanner(self.spec, first_delay_s=0, timeout_s=1)
        s.run_once()
        previous = s.result

        def hang(*a, **k):
            raise subprocess.TimeoutExpired(a[0], k["timeout"])
        s.runner = hang
        s.run_once()
        self.assertEqual(s.state, "error")
        self.assertIn("did not finish", s.error)
        self.assertIs(s.result, previous)
        block = s.report()
        self.assertEqual(block["state"], "error")
        self.assertEqual(block["categories"][0]["key"], "captures")

    def test_failing_child_reports_its_last_stderr_line(self):
        s = StorageScanner(self.spec, first_delay_s=0)
        s.runner = lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "Traceback\nValueError: boom\n")
        s.run_once()
        self.assertEqual((s.state, s.error), ("error", "disk usage scan failed: ValueError: boom"))

    def test_interval_and_first_delay(self):
        clock = [1000.0]
        s = StorageScanner(self.spec, interval_s=300, first_delay_s=30, clock=lambda: clock[0])
        self.assertEqual(s.next_at, 1030.0)
        s.run_once()
        self.assertEqual(s.next_at, 1300.0)


class Sampler(unittest.TestCase):
    def test_disks_unchanged_and_storage_added_to_the_report(self):
        with tempfile.TemporaryDirectory() as d:
            spec = {"categories": [{"key": "captures", "label": "Captures", "path": d, "kind": "dir"}]}
            sampler = HealthSampler({"Captures": Path(d)}, storage=StorageScanner(spec, first_delay_s=0))
            report = sampler.collect()
            self.assertEqual([list(x) for x in report["disks"]], [DISK_KEYS])
            self.assertNotIn("storage", report)                              # collect() is the cycle 15 parity shape
            block = sampler.storage_report()
            self.assertEqual(list(block), STORAGE_KEYS)
            self.assertEqual(block["state"], "pending")

    def test_spec_defaults_and_optional_paths(self):
        settings = {"database": "/data/lib/streamscope.db", "media_dirs": ["/media/a"], "pq_dir": "/pq", "access_log": "/var/log/si.log",
                    "storage_extra_paths": [{"label": "Backups", "path": "/tsanalyser/backups"}, {"label": "no path"}]}
        spec = storage_spec(settings, Path("/data/captures"), Path("/data/captures/uploads"), Path("/data/cache"))
        cats = {c["key"]: c for c in spec["categories"]}
        self.assertEqual(list(cats), ["captures", "uploads", "media:0", "pq", "cache", "database", "access_log", "data_other", "extra:0"])
        self.assertEqual(cats["pq"]["path"], "/pq")
        self.assertEqual(cats["database"]["files"], ["/data/lib/streamscope.db", "/data/lib/streamscope.db-wal", "/data/lib/streamscope.db-shm"])
        self.assertEqual(cats["data_other"]["path"], "/data/lib")
        self.assertEqual(cats["extra:0"]["label"], "Backups")
        self.assertEqual(cats["cache"]["labels"]["proxy"], "MP4 proxies")
        boolean = storage_spec({"database": "/d/x.db", "access_log": True}, Path("/c"), Path("/u"), Path("/k"))
        self.assertNotIn("access_log", [c["key"] for c in boolean["categories"]])
        self.assertEqual([c["path"] for c in boolean["categories"] if c["key"] == "pq"], ["/d/pq"])


if __name__ == "__main__":
    unittest.main()
