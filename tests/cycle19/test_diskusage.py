"""Cycle 19 WS2: the bounded disk-usage walk (src/streamscope/diskusage.py, design B.2)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

from streamscope import diskusage as D


def write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    return path


def du(path: Path) -> int:
    """Allocated bytes the way `du -s -x` counts them (each inode once)."""
    seen, total = set(), 0
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            st = os.lstat(os.path.join(root, name))
            if (st.st_dev, st.st_ino) in seen:
                continue
            seen.add((st.st_dev, st.st_ino))
            total += st.st_blocks * 512
    return total + os.lstat(path).st_blocks * 512


class Walk(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.dir.name))
        data = self.root / "data"
        write(data / "captures" / "a.ts", 300_000)
        write(data / "captures" / "uploads" / "u.ts", 200_000)       # default upload_dir is inside capture_dir
        write(data / "cache" / "proxy" / "p.mp4", 500_000)
        write(data / "cache" / "frames" / "f.png", 40_000)
        write(data / "db.sqlite", 120_000)
        write(data / "db.sqlite-wal", 30_000)
        write(data / "notifications.json", 5_000)
        write(data / "old-backup" / "x.tar", 70_000)
        self.data = data
        self.spec = {"categories": [
            {"key": "captures", "label": "Captures", "path": str(data / "captures"), "kind": "dir"},
            {"key": "uploads", "label": "Uploads", "path": str(data / "captures" / "uploads"), "kind": "dir"},
            {"key": "cache", "label": "Media cache", "path": str(data / "cache"), "kind": "dir", "breakdown": True,
             "labels": {"proxy": "MP4 proxies"}},
            {"key": "database", "label": "Database", "path": str(data / "db.sqlite"), "kind": "files", "breakdown": True,
             "files": [str(data / "db.sqlite"), str(data / "db.sqlite-wal"), str(data / "db.sqlite-shm")],
             "names": {str(data / "db.sqlite"): "main", str(data / "db.sqlite-wal"): "wal"}, "labels": {"main": "Main database"}},
            {"key": "data_other", "label": "Other", "path": str(data), "kind": "dir", "breakdown": True},
        ]}

    def tearDown(self):
        self.dir.cleanup()

    def cats(self, result):
        return {c["key"]: c for c in result["categories"]}

    def test_nested_roots_are_owned_by_the_most_specific_category_and_nothing_is_counted_twice(self):
        r = D.scan(self.spec, 30, 100000)
        c = self.cats(r)
        self.assertTrue(r["complete"])
        self.assertEqual(c["captures"]["apparent_bytes"] - os.lstat(self.data / "captures").st_size, 300_000)
        self.assertEqual(c["uploads"]["files"], 1)
        self.assertEqual(c["captures"]["files"], 1)
        self.assertEqual(c["database"]["files"], 2)
        self.assertEqual(c["data_other"]["files"], 2)                     # notifications.json + old-backup/x.tar, not the database or the nested roots
        self.assertEqual(sum(x["bytes"] for x in c.values()), du(self.data))
        self.assertEqual({k["name"] for k in c["data_other"]["children"]}, {"notifications.json", "old-backup"})
        proxy = next(k for k in c["cache"]["children"] if k["name"] == "proxy")
        self.assertEqual(proxy["label"], "MP4 proxies")
        self.assertEqual(proxy["apparent_bytes"] - os.lstat(self.data / "cache" / "proxy").st_size, 500_000)
        self.assertEqual({k["name"]: k["label"] for k in c["database"]["children"]}, {"main": "Main database", "wal": "wal"})

    def test_hard_links_are_counted_once(self):
        os.link(self.data / "captures" / "a.ts", self.data / "captures" / "b.ts")
        c = self.cats(D.scan(self.spec, 30, 100000))
        self.assertEqual(c["captures"]["files"], 1)
        self.assertEqual(sum(x["bytes"] for x in c.values()), du(self.data))

    def test_symlinks_are_not_followed_even_in_a_loop(self):
        os.symlink(self.root, self.data / "captures" / "loop")
        os.symlink("/", self.data / "captures" / "root")
        c = self.cats(D.scan(self.spec, 30, 100000))
        self.assertEqual(c["captures"]["files"], 3)                       # a.ts + the two links themselves
        self.assertLess(c["captures"]["apparent_bytes"], 400_000)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_directory_is_counted_not_fatal(self):
        locked = self.data / "old-backup"
        os.chmod(locked, 0)
        try:
            r = D.scan(self.spec, 30, 100000)
        finally:
            os.chmod(locked, 0o755)
        self.assertEqual(self.cats(r)["data_other"]["unreadable"], 1)
        self.assertTrue(r["complete"])

    def test_deadline_gives_a_lower_bound_and_complete_false(self):
        ticks = iter(range(1000))
        r = D.scan(self.spec, 2.5, 100000, clock=lambda: next(ticks))
        self.assertFalse(r["complete"])
        self.assertTrue(any(not c["complete"] for c in r["categories"]))
        self.assertLessEqual(sum(c["bytes"] for c in r["categories"]), du(self.data))

    def test_max_entries_cut(self):
        r = D.scan(self.spec, 30, 2)
        self.assertFalse(r["complete"])
        self.assertLessEqual(r["entries"], 3)

    def test_sparse_file_allocated_is_less_than_apparent(self):
        sparse = self.data / "captures" / "sparse.bin"
        with open(sparse, "wb") as f:
            f.truncate(50_000_000)
        c = self.cats(D.scan(self.spec, 30, 100000))
        if os.lstat(sparse).st_blocks * 512 >= 50_000_000:
            self.skipTest("this filesystem does not support sparse files")
        self.assertGreater(c["captures"]["apparent_bytes"], 50_000_000)
        self.assertLess(c["captures"]["bytes"], 5_000_000)

    def test_missing_root_and_duplicate_root(self):
        spec = {"categories": [*self.spec["categories"], {"key": "pq", "path": str(self.data / "pq"), "kind": "dir"},
                               {"key": "media:0", "path": str(self.data / "captures"), "kind": "dir"}]}
        c = self.cats(D.scan(spec, 30, 100000))
        self.assertTrue(c["pq"]["missing"])
        self.assertEqual(c["media:0"]["duplicate_of"], "captures")
        self.assertEqual(c["media:0"]["bytes"], 0)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.geteuid() == 0 and Path("/proc/mounts").exists(), "needs Linux root to mount a tmpfs")
    def test_a_mount_point_is_not_crossed(self):
        import subprocess
        mnt = self.data / "captures" / "mnt"
        mnt.mkdir()
        subprocess.run(["mount", "-t", "tmpfs", "-o", "size=4m", "tmpfs", str(mnt)], check=True)
        try:
            write(mnt / "inside.bin", 1_000_000)
            c = self.cats(D.scan(self.spec, 30, 100000))
            self.assertLess(c["captures"]["apparent_bytes"], 800_000)
        finally:
            subprocess.run(["umount", str(mnt)], check=True)

    def test_runs_as_an_isolated_program(self):
        import json
        import subprocess
        out = subprocess.run([sys.executable, "-I", D.__file__], input=json.dumps({"spec": self.spec, "deadline_s": 10, "max_entries": 1000}),
                             capture_output=True, text=True, timeout=30, check=True)
        result = json.loads(out.stdout)
        self.assertEqual(sum(c["bytes"] for c in result["categories"]), du(self.data))

    def test_standard_library_only(self):
        import ast
        tree = ast.parse(Path(D.__file__).read_text())
        modules = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        modules |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        self.assertLessEqual(modules, {"__future__", "json", "os", "stat", "sys", "time", "typing"})


if __name__ == "__main__":
    unittest.main()
