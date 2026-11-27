"""Cycle 24 W1: cachectl (catalog, leases, pins, policy, scan allowlist, trash, races). docs/design/cycle24-media-cache-cleaning.md 6.

    PYTHONPATH=src python -m pytest tests/cycle24/test_cachectl.py
    C24_RACE_S=60 ... -k race          # the design's 60 s race (default 8 s)
    C24_PG_URL=postgresql://postgres@127.0.0.1:55524/postgres ... -k Pg   # PostgreSQL backend (containers)
"""
from __future__ import annotations

import json
import multiprocessing
import os
import random
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from streamscope import cachectl as cc

GB = 10 ** 9


def make_tree(root: Path) -> None:
    for d in ("proxy", "frames/f1", "frames/f2", "index", "alignment", "align", "hdr", "audio", "pq-jobs",
              "media-jobs/artifacts/" + "a" * 64, "unknown-dir"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "proxy" / ("1" * 40 + ".mp4")).write_bytes(b"p" * 50_000)
    (root / "proxy" / ("1" * 40 + ".json")).write_text("{}")
    (root / "proxy" / ("2" * 40 + ".json")).write_text("{}")          # meta of a proxy that is gone
    (root / "proxy" / ("3" * 40 + ".tmp.mp4")).write_bytes(b"")
    (root / "frames/f1/1.jpg").write_bytes(b"j" * 9000)
    (root / "frames/f1/1.json").write_text("{}")
    (root / "frames/f2/1.jpg").write_bytes(b"j" * 3000)
    (root / "index/i1.json").write_text("{}")
    (root / "index/.i2.json.123.tmp").write_text("{")
    (root / "alignment/x.npy").write_bytes(b"n" * 4000)
    (root / "align/s1-2.npz").write_bytes(b"s" * 4000)
    (root / "hdr/h1.json").write_text("{}")
    (root / "audio/a1.json").write_text("{}")
    (root / "pq-jobs/1700000000-abcdef01.meta.json").write_text("{}")
    (root / "pq-jobs/1700000000-abcdef01.result.json").write_text("{}")
    (root / ("media-jobs/" + "a" * 64 + ".json")).write_text("{}")
    (root / "unknown-dir/x").write_text("keep")
    (root / "stray.txt").write_text("keep")


class Sizes(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(cc.parse_size("2GiB"), 2 << 30)
        self.assertEqual(cc.parse_size("500 MB"), 500 * 10 ** 6)
        self.assertEqual(cc.parse_size("10%", 98 * GB), int(9.8 * GB))
        self.assertEqual(cc.parse_size(1234), 1234)
        self.assertEqual(cc.parse_size("0"), 0)
        for bad in ("-1", "lots", "120%", True, "2 parsecs"):
            with self.assertRaises(ValueError):
                cc.parse_size(bad, 100)

    def test_lab_defaults_resolve_as_designed(self):
        r = cc.resolve({}, 98 * GB)
        self.assertEqual(r["max_total"], int(19.6 * GB))
        self.assertEqual(r["budgets"]["proxy"], int(9.8 * GB))
        self.assertEqual(r["budgets"]["frames"], 2 << 30)
        self.assertEqual(r["high_free"], int(14.7 * GB))
        self.assertEqual(r["low_free"], int(19.6 * GB))
        self.assertEqual(r["floor"], int(4.9 * GB))             # max(5 %, 4 GiB)
        self.assertEqual(cc.resolve({}, 40 * GB)["floor"], 3 * GB)             # 4 GiB capped at half of 15 %
        self.assertEqual(cc.resolve({}, 1 << 30)["floor"], int((1 << 30) * 0.15) // 2)   # small disks still work
        self.assertEqual(cc.resolve({}, 2000 * GB)["max_total"], 200 << 30)   # capped

    def test_validate(self):
        ok = cc.validate_settings({"budgets": {"proxy": "5GiB"}, "mode": "dry-run"}, 98 * GB)
        self.assertEqual(ok["budgets"]["proxy"], "5GiB")
        self.assertEqual(ok["budgets"]["frames"], "2GiB")      # merged with the defaults
        for bad, text in (({"mode": "sometimes"}, "mode"), ({"low_watermark": "10%"}, "low watermark"),
                          ({"floor": "20%"}, "floor"), ({"budgets": {"pq": "1G"}}, "per class"),
                          ({"interval_s": 5}, "interval"), ({"grace_s": {"proxy": -1}}, "grace"),
                          ({"bogus": 1}, "unknown"), ({"high_watermark": "95%", "low_watermark": "96%"}, "90%")):
            with self.assertRaises(ValueError) as cm:
                cc.validate_settings(bad, 98 * GB)
            self.assertIn(text, str(cm.exception), bad)


class Classify(unittest.TestCase):
    def test_table(self):
        cases = {"proxy/" + "a" * 40 + ".mp4": "proxy", "proxy/x.tmp.mp4": "garbage", "frames/abc": "frames",
                 "frames/abc-f0": "frames", "index/k.json": "index", "index/.k.json.12.tmp": "garbage",
                 "align/k-2.npz": "signature", "align/k-2.tmp.npz": "garbage", "hdr/k.json": "probe",
                 "audio/k.json": "probe", "alignment/x.npy": "legacy", "pq-jobs/x.meta.json": "results",
                 "media-jobs/k.json": "results", ".trash/proxy/x": "garbage", "frames/.trash": "garbage",
                 "unknown/x": None, ".catalog.sqlite": None, "proxy/sub/deeper.mp4": None, "index": None}
        for key, cls in cases.items():
            self.assertEqual(cc.classify(key), cls, key)


class ScanAllowlist(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "cache"
        make_tree(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_items_and_unmanaged(self):
        result = cc.scan(self.root, legacy_before=0)
        by = {i["key"]: i for i in result["items"]}
        self.assertEqual(by["proxy/" + "1" * 40 + ".mp4"]["cls"], "proxy")
        self.assertEqual(len(by["proxy/" + "1" * 40 + ".mp4"]["paths"]), 2)       # mp4 + json, one entry
        self.assertEqual(by["proxy/" + "2" * 40 + ".json"]["cls"], "garbage")       # meta without its mp4
        self.assertEqual(by["frames/f1"]["files"], 2)
        self.assertEqual(by["alignment/x.npy"]["cls"], "legacy")
        self.assertEqual(by["pq-jobs/1700000000-abcdef01.meta.json"]["cls"], "results")
        self.assertEqual(len(by["pq-jobs/1700000000-abcdef01.meta.json"]["paths"]), 2)
        self.assertEqual(by["media-jobs/" + "a" * 64 + ".json"]["cls"], "results")
        self.assertIn("unknown-dir", result["unmanaged"])
        self.assertIn("stray.txt", result["unmanaged"])
        self.assertFalse(any(k.startswith("unknown") or k == "stray.txt" for k in by))

    def test_temp_files_before_the_catalog_are_legacy(self):
        old = time.time() - 7200
        os.utime(self.root / "proxy" / ("3" * 40 + ".tmp.mp4"), (old, old))
        before = {i["key"]: i["cls"] for i in cc.scan(self.root, legacy_before=time.time())["items"]}
        after = {i["key"]: i["cls"] for i in cc.scan(self.root, legacy_before=old - 10)["items"]}
        key = "proxy/" + "3" * 40 + ".tmp.mp4"
        self.assertEqual(before[key], "legacy")       # leftover from before cache management: manual only
        self.assertEqual(after[key], "garbage")       # a crash leftover since: removed automatically

    def test_symlinks_refused(self):
        outside = Path(self.tmp.name) / "precious"
        outside.mkdir()
        (outside / "capture.ts").write_bytes(b"x" * 100)
        os.symlink(outside, self.root / "frames" / "evil")
        os.symlink(outside / "capture.ts", self.root / "proxy" / ("4" * 40 + ".mp4"))
        os.symlink(outside, self.root / "index2")
        result = cc.scan(self.root)
        keys = {i["key"] for i in result["items"]}
        self.assertNotIn("frames/evil", keys)
        self.assertNotIn("proxy/" + "4" * 40 + ".mp4", keys)
        self.assertIn("index2", result["refused"])
        cat = cc.Catalog(self.root)
        with self.assertRaises(ValueError):
            cat.safe_path("frames/evil")
        for bad in ("../x", "/etc/passwd", "frames/../../precious"):
            with self.assertRaises(ValueError):
                cat.safe_path(bad)
        ok, why = cat.evict({"key": "frames/evil", "cls": "frames", "paths": ["frames/evil"], "bytes": 1,
                             "mtime": 0}, "test", "test")
        self.assertFalse(ok)
        self.assertIn("symbolic link", why)
        self.assertTrue((outside / "capture.ts").exists())

    def test_planner_never_lists_results_unmanaged_or_symlinks(self):
        os.symlink(self.root / "proxy", self.root / "frames" / "loop")
        cat = cc.Catalog(self.root)
        cl = cc.Cleaner(cat, lambda: {"budgets": {c: 0 for c in cc.AUTO_CLASSES}, "max_total": 0,
                                      "grace_s": {c: 0 for c in cc.AUTO_CLASSES}}, log=lambda *a, **k: None)
        plan = cl._plan(None)
        auto = {c["key"] for c in plan["remove"]}
        manual = {c["key"] for c in cl._plan({"classes": [c for c in cc.CLASSES if c != "results"]})["remove"]}
        for keys in (auto, manual):
            self.assertFalse(any(k.startswith(("pq-jobs", "media-jobs", "unknown")) or k == "stray.txt" for k in keys))
            self.assertNotIn("frames/loop", keys)
        self.assertIn("alignment/x.npy", manual)
        self.assertNotIn("alignment/x.npy", auto)       # legacy: manual only (user answer 4)
        cl.run_cycle("test")
        self.assertTrue((self.root / "pq-jobs/1700000000-abcdef01.result.json").exists())
        self.assertTrue((self.root / ("media-jobs/" + "a" * 64 + ".json")).exists())
        self.assertTrue((self.root / "unknown-dir/x").exists())
        self.assertTrue((self.root / "alignment/x.npy").exists())
        self.assertFalse((self.root / "frames/f1").exists())


def item(key, cls, size, mtime, kind="entry"):
    return {"key": key, "cls": cls, "kind": kind, "bytes": size, "files": 1, "mtime": mtime, "atime": mtime,
            "paths": [key]}


class Policy(unittest.TestCase):
    now = 1_800_000_000.0
    fs = {"total": 100 * GB, "free": 50 * GB, "used": 50 * GB}

    def plan(self, items, rows=None, leases=None, settings=None, fs=None, options=None, revision=None, pressure=False):
        return cc.plan(items, rows or {}, leases or {}, settings or {}, fs or self.fs, self.now, options, revision,
                       pressure)

    def test_budget_lru_by_recorded_access_not_mtime(self):
        items = [item(f"proxy/{i}.mp4", "proxy", 4 * GB, self.now - 86400 * 30) for i in range(4)]
        rows = {f"proxy/{i}.mp4": {"last_access": self.now - 86400 * (10 - i)} for i in range(4)}
        p = self.plan(items, rows)                       # 16 GB of proxies, budget 10 GB -> remove the 2 oldest
        self.assertEqual([c["key"] for c in p["remove"]], ["proxy/0.mp4", "proxy/1.mp4"])
        self.assertTrue(all(c["reason"] == "over the class limit" for c in p["remove"]))

    def test_grace_lease_pin(self):
        items = [item(f"proxy/{i}.mp4", "proxy", 6 * GB, self.now - 86400) for i in range(3)]
        rows = {"proxy/0.mp4": {"last_access": self.now - 60},                          # within 2 h grace
                "proxy/1.mp4": {"last_access": self.now - 86400, "pinned_until": self.now + 99, "pin_reason": "PQ"},
                "proxy/2.mp4": {"last_access": self.now - 86400}}
        leases = {"proxy/2.mp4": [{"label": "proxy playback", "kind": "session"}]}
        p = self.plan(items, rows, leases)
        self.assertEqual(p["remove"], [])
        why = {c["key"]: c["reason"] for c in p["skipped"]}
        self.assertIn("ago", why["proxy/0.mp4"])
        self.assertIn("pinned", why["proxy/1.mp4"])
        self.assertIn("in use by proxy playback", why["proxy/2.mp4"])

    def test_orphans_first_and_without_grace(self):
        with tempfile.NamedTemporaryFile() as src:
            items = [item("index/a.json", "index", 1000, self.now), item("index/b.json", "index", 1000, self.now),
                     item("frames/c", "frames", 1000, self.now)]
            rows = {"index/a.json": {"last_access": self.now, "source": "/no/such/file", "source_size": 1},
                    "index/b.json": {"last_access": self.now, "source": src.name, "rev": "old"},
                    "frames/c": {"last_access": self.now, "source": src.name, "rev": "new",
                                 "source_size": os.stat(src.name).st_size,
                                 "source_mtime_ns": os.stat(src.name).st_mtime_ns}}
            p = self.plan(items, rows, revision="new")
        reasons = {c["key"]: c["reason"] for c in p["remove"]}
        self.assertEqual(reasons["index/a.json"], "orphan: source file deleted")
        self.assertEqual(reasons["index/b.json"], "orphan: decoder changed")
        self.assertNotIn("frames/c", reasons)

    def test_watermarks_hysteresis_and_weights(self):
        old = self.now - 86400 * 3
        items = [item("frames/a", "frames", 2 * GB, old), item("proxy/b.mp4", "proxy", 2 * GB, old),
                 item("index/c.json", "index", 2 * GB, old), item("align/d.npz", "signature", 2 * GB, old)]
        rows = {i["key"]: {"last_access": old} for i in items}
        roomy = {"budgets": {c: "100GiB" for c in cc.AUTO_CLASSES}, "max_total": "100%"}
        # free 16 % (between the 15 % start and the 20 % stop): no cleaning unless already cleaning
        mid = {"total": 100 * GB, "free": 16 * GB, "used": 84 * GB}
        self.assertEqual(self.plan(items, rows, settings=roomy, fs=mid)["remove"], [])
        p = self.plan(items, rows, settings=roomy, fs=mid, pressure=True)
        self.assertEqual(p["target"], 4 * GB)
        self.assertEqual([c["key"] for c in p["remove"]], ["frames/a", "proxy/b.mp4"])   # cheapest rebuild first
        low = {"total": 100 * GB, "free": 14 * GB, "used": 86 * GB}
        p = self.plan(items, rows, settings=roomy, fs=low)
        self.assertEqual(p["state"], "high")
        self.assertEqual(sum(c["bytes"] for c in p["remove"]), 6 * GB)             # back to 20 % free

    def test_emergency_shortens_grace_but_keeps_leases_and_pins(self):
        items = [item(f"proxy/{k}.mp4", "proxy", GB, self.now - 86400) for k in "abc"]
        rows = {"proxy/a.mp4": {"last_access": self.now - 300}, "proxy/b.mp4": {"last_access": self.now - 300,
                                                                                "pinned_until": 1e18},
                "proxy/c.mp4": {"last_access": self.now - 300}}
        leases = {"proxy/c.mp4": [{"label": "proxy playback"}]}
        full = {"total": 100 * GB, "free": 2 * GB, "used": 98 * GB}
        p = self.plan(items, rows, leases, fs=full)
        self.assertEqual(p["state"], "emergency")
        self.assertEqual([c["key"] for c in p["remove"]], ["proxy/a.mp4"])         # 5 min idle > 2 min grace

    def test_total_cap(self):
        items = [item(f"frames/{i}", "frames", GB, self.now - 86400 - i) for i in range(5)]
        p = self.plan(items, {}, settings={"max_total": "3GB", "budgets": {"frames": "100GB"}})
        self.assertEqual(len(p["remove"]), 2)
        self.assertTrue(all(c["reason"] == "cache over its total limit" for c in p["remove"]))

    def test_manual_filters(self):
        items = [item("proxy/new.mp4", "proxy", GB, self.now), item("proxy/old.mp4", "proxy", GB, self.now - 86400 * 9),
                 item("alignment/x.npy", "legacy", 10, self.now), item("frames/x", "frames", 10, self.now - 86400)]
        rows = {"proxy/new.mp4": {"last_access": self.now - 86400 * 3}, "proxy/old.mp4": {"last_access": self.now - 86400 * 9,
                                                                                            "pinned_until": 1e18}}
        p = self.plan(items, rows, options={"classes": ["proxy", "legacy"], "older_than_days": 5})
        self.assertEqual([c["key"] for c in p["remove"]], ["alignment/x.npy"])     # old one pinned, new one too young
        p = self.plan(items, rows, options={"classes": ["proxy"], "older_than_days": 5, "include_pinned": True})
        self.assertEqual([c["key"] for c in p["remove"]], ["proxy/old.mp4"])

    def test_no_atime(self):
        # noatime/relatime: a fresh atime must not save an entry the catalog says is unused, and an old atime must not
        # doom an entry the catalog saw used.
        items = [item("frames/a", "frames", GB, self.now - 86400), item("frames/b", "frames", GB, self.now - 86400)]
        items[0]["atime"] = self.now                     # "read" a second ago according to atime
        items[1]["atime"] = self.now - 86400 * 365
        rows = {"frames/a": {"last_access": self.now - 86400}, "frames/b": {"last_access": self.now - 30}}
        p = self.plan(items, rows, settings={"budgets": {"frames": "1GB"}})
        self.assertEqual([c["key"] for c in p["remove"]], ["frames/a"])


class CatalogBasics(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "cache"
        make_tree(self.root)
        self.cat = cc.Catalog(self.root)

    def tearDown(self):
        self.cat.backend.close()
        self.tmp.cleanup()

    def test_lease_blocks_evict_and_miss_after(self):
        key = "proxy/" + "1" * 40 + ".mp4"
        it = {"key": key, "cls": "proxy", "paths": [key, "proxy/" + "1" * 40 + ".json"], "bytes": 1, "mtime": 0}
        self.assertTrue(self.cat.acquire(key, "session", "playback@t"))
        ok, why = self.cat.evict(it, "test", "test")
        self.assertFalse(ok)
        self.assertIn("in use", why)
        self.cat.release(key, "playback@t")
        ok, why = self.cat.evict(it, "test", "test")
        self.assertTrue(ok, why)
        self.assertFalse((self.root / key).exists())
        self.assertFalse(self.cat.acquire(key, "session", "playback@t"))            # a miss: rebuild
        self.assertTrue(any(p.name.startswith("1" * 40) for p in (self.root / ".trash/proxy").iterdir()))
        cc.purge_trash(self.root, sleep=lambda s: None)
        self.assertEqual(list((self.root / ".trash").rglob("*.mp4*")), [])

    def test_expired_lease_does_not_block(self):
        key = "frames/f1"
        clock = [time.time()]
        cat = cc.Catalog(self.root, clock=lambda: clock[0])
        cat.acquire(key, "session", "viewer@t", ttl=10)
        clock[0] += 11
        ok, _ = cat.evict({"key": key, "cls": "frames", "paths": [key], "bytes": 1, "mtime": 0}, "t", "t")
        self.assertTrue(ok)

    def test_pins_and_sources(self):
        src = Path(self.tmp.name) / "a.ts"
        src.write_bytes(b"x")
        self.cat.note("index/i1.json", src, "r")
        self.cat.note("frames/f1", src, "r")
        self.assertEqual(self.cat.keys_for_source(str(src)), ["frames/f1", "index/i1.json"])
        self.cat.pin(self.cat.keys_for_source(str(src)), None, "kept")
        ok, why = self.cat.evict({"key": "frames/f1", "cls": "frames", "paths": ["frames/f1"], "bytes": 1,
                                  "mtime": 0}, "t", "t")
        self.assertFalse(ok)
        self.assertIn("pinned (kept)", why)
        self.cat.unpin(["frames/f1"])
        self.assertTrue(self.cat.evict({"key": "frames/f1", "cls": "frames", "paths": ["frames/f1"], "bytes": 1,
                                        "mtime": 0}, "t", "t")[0])

    def test_touch_is_batched_and_counted(self):
        for _ in range(5):
            self.cat.touch("index/i1.json")
        self.assertNotIn("index/i1.json", self.cat.rows())              # nothing written per hit
        self.cat.flush()
        row = self.cat.rows()["index/i1.json"]
        self.assertEqual(row["hits"], 5)
        self.assertEqual(self.cat.stats()["index"]["hits"], 5)

    def test_crash_between_rename_and_commit_is_repaired(self):
        key = "frames/f2"
        self.cat.note(key, None, None)
        real_rename = os.rename

        def rename_then_die(src, dst):
            real_rename(src, dst)
            raise cc.CatalogError("killed")                 # the process dies before COMMIT

        with mock.patch.object(cc.os, "rename", rename_then_die):
            ok, why = self.cat.evict({"key": key, "cls": "frames", "paths": [key], "bytes": 1, "mtime": 0}, "t", "t")
        self.assertFalse(ok)
        self.assertIn(key, self.cat.rows())                  # rolled back: the row says present, the file is in trash
        result = cc.scan(self.root)
        self.cat.reconcile(result["items"], result["complete"])
        self.assertNotIn(key, self.cat.rows())               # reconcile drops the row of the vanished file
        cc.purge_trash(self.root, sleep=lambda s: None)      # and the trash is purged (at start)
        self.assertFalse(any((self.root / ".trash").rglob("1.jpg")))

    def test_purge_rate_limit(self):
        (self.root / ".trash/frames/x").mkdir(parents=True)
        for i in range(10):
            (self.root / f".trash/frames/x/{i}.jpg").write_bytes(b"x" * 4096)
        slept = []
        got = cc.purge_trash(self.root, rate_bytes=4096 * 2, rate_files=1000, sleep=slept.append)
        self.assertEqual(got["files"], 10)
        self.assertTrue(all(s >= 0.49 for s in slept))           # 4 KiB at 8 KiB/s

    def test_write_admission(self):
        fs = {"total": 100 * GB, "free": 3 * GB, "used": 97 * GB}
        with mock.patch.object(cc, "fs_stats", return_value=fs):
            self.cat._fs = None
            self.assertFalse(self.cat.writes_allowed("proxy")[0])
            self.assertFalse(self.cat.writes_allowed("frames")[0])
            self.assertTrue(self.cat.writes_allowed("index")[0])               # indexes until 1 GiB free
            fs["free"] = 6 * GB
            self.cat._fs = None
            self.assertTrue(self.cat.writes_allowed("proxy")[0])
            self.assertFalse(self.cat.writes_allowed("proxy", need=2 * GB)[0])  # would cross the floor


# ----------------------------------------------------------------------------------------------- the race
def _proc_reader(root: str, seconds: float, out: "multiprocessing.Queue") -> None:
    cc.reset_registry()
    errors, reads = _hammer(Path(root), seconds, threads=4, evict=False)
    out.put((errors, reads))


def _expected(key: str) -> bytes:
    return (key.encode() * 4000)[:64_000]


def _hammer(root: Path, seconds: float, threads: int, evict: bool) -> tuple[list[str], int]:
    """Readers lease and read whole files (must be complete), builders rebuild misses (tmp + rename + note),
    evictors evict everything with grace 0."""
    cat = cc.catalog_for(root)
    keys = [f"frames/k{i}" for i in range(6)] + [f"proxy/{i:040d}.mp4" for i in range(3)]
    stop = time.monotonic() + seconds
    errors: list[str] = []
    reads = [0]

    def build(key: str) -> None:
        path = root / key
        if key.startswith("frames/"):
            tmp = root / "frames" / f".{path.name}.{os.getpid()}.{threading.get_ident()}"
            tmp.mkdir(parents=True, exist_ok=True)
            (tmp / "0.jpg").write_bytes(_expected(key))
            try:
                os.rename(tmp, path)
            except OSError:
                shutil.rmtree(tmp, ignore_errors=True)
        else:
            tmp = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.mp4")
            tmp.write_bytes(_expected(key))
            os.replace(tmp, path)
        cat.note(key, None, None)

    def reader(n: int) -> None:
        holder = f"viewer:{os.getpid()}-{n}"
        rnd = random.Random(n)
        while time.monotonic() < stop:
            key = rnd.choice(keys)
            if not cat.acquire(key, "session", holder, ttl=30):
                build(key)
                continue
            target = root / key / "0.jpg" if key.startswith("frames/") else root / key
            try:
                data = target.read_bytes()
                if data != _expected(key):
                    errors.append(f"partial {key}: {len(data)} bytes")
                reads[0] += 1
            except FileNotFoundError as exc:
                errors.append(f"ENOENT after a successful acquire: {key} {exc}")
            finally:
                cat.release(key, holder)

    def evictor() -> None:
        while time.monotonic() < stop:
            for key in keys:
                paths = [key]
                cat.evict({"key": key, "cls": cc.classify(key), "paths": paths, "bytes": 1, "mtime": 0},
                          "race", "test")
            cc.purge_trash(root, rate_bytes=1e12, rate_files=1e9, sleep=lambda s: None)

    workers = [threading.Thread(target=reader, args=(i,)) for i in range(threads)]
    if evict:
        workers += [threading.Thread(target=evictor) for _ in range(2)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    return errors, reads[0]


class Race(unittest.TestCase):
    def test_race_threads_and_processes(self):
        seconds = float(os.environ.get("C24_RACE_S", "8"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            (root / "frames").mkdir(parents=True)
            (root / "proxy").mkdir()
            cc.Catalog(root).backend.close()
            ctx = multiprocessing.get_context("spawn")
            queue = ctx.Queue()
            procs = [ctx.Process(target=_proc_reader, args=(str(root), seconds, queue)) for _ in range(4)]
            for p in procs:
                p.start()
            cc.reset_registry()
            errors, reads = _hammer(root, seconds, threads=16, evict=True)
            for p in procs:
                p.join(seconds + 60)
            for _ in procs:
                e, r = queue.get(timeout=10)
                errors += e
                reads += r
            cc.reset_registry()
            events = cc.Catalog(root).events(5000)
        self.assertEqual(errors[:5], [])
        self.assertGreater(reads, 100)
        self.assertTrue(any(e["action"] == "evict" for e in events))


# ----------------------------------------------------------------------------------------------- PostgreSQL backend
@unittest.skipUnless(os.environ.get("C24_PG_URL"), "C24_PG_URL not set (scratch PostgreSQL)")
class PgCatalog(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.schema = f"c24t_{os.getpid()}"
        with psycopg.connect(os.environ["C24_PG_URL"], autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
            conn.execute(f'CREATE SCHEMA "{self.schema}"')
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "cache"
        make_tree(self.root)

    def tearDown(self):
        import psycopg
        with psycopg.connect(os.environ["C24_PG_URL"], autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        self.tmp.cleanup()

    def backend(self):
        return cc.PgBackend.from_url(os.environ["C24_PG_URL"], self.schema)

    def test_leases_across_catalogs_like_pods(self):
        pod_a, pod_b = cc.Catalog(self.root, self.backend()), cc.Catalog(self.root, self.backend())
        key = "proxy/" + "1" * 40 + ".mp4"
        self.assertTrue(pod_a.acquire(key, "session", "playback@pod-a"))
        it = {"key": key, "cls": "proxy", "paths": [key], "bytes": 1, "mtime": 0}
        ok, why = pod_b.evict(it, "t", "leader")
        self.assertFalse(ok)
        self.assertIn("proxy playback", why)
        pod_a.release(key, "playback@pod-a")
        self.assertTrue(pod_b.evict(it, "t", "leader")[0])
        self.assertFalse(pod_a.acquire(key, "session", "playback@pod-a"))
        pod_a.touch("index/i1.json")
        pod_a.flush()
        self.assertEqual(pod_b.rows()["index/i1.json"]["hits"], 1)
        cl = cc.Cleaner(pod_b, lambda: {}, log=lambda *a, **k: None)
        u = cl.usage(0)
        self.assertTrue(u["available"])
        self.assertEqual(pod_b.events(1)[0]["action"], "evict")

    def test_local_frames_catalog_routes(self):
        main = cc.Catalog(self.root, self.backend(), local={
            "frames": cc.Catalog(self.root, cc.SqliteBackend(self.root / "frames" / cc.CATALOG_FILE),
                                 mounts=("frames",))}, mounts=("frames",))
        self.assertTrue(main.acquire("frames/f1", "session", "viewer@x"))
        self.assertIn("frames/f1", main.local["frames"].rows())
        self.assertNotIn("frames/f1", main.rows())


if __name__ == "__main__":
    unittest.main()
