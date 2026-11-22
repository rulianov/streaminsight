"""Cycle 24 W0/W2: every reader treats a removed cache entry as a miss and rebuilds the same result; writers record
provenance, take build/session leases and refuse to write below the emergency floor; jobs lease and pin.

    PYTHONPATH=src python -m pytest tests/cycle24/test_readers.py     (needs ffmpeg/ffprobe)
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from streamscope import cachectl, framealign, media
from streamscope.mediacache import MediaCache

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_clip(path: Path, seconds: int = 3) -> Path:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=size=320x240:rate=25:duration={seconds}", "-c:v", "libx264", "-g", "25",
                    "-pix_fmt", "yuv420p", "-f", "mpegts", str(path)], check=True)
    return path


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        cachectl.reset_registry()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cache = self.dir / "cache"
        self.cache.mkdir()
        self.clip = make_clip(self.dir / "clip.ts")

    def tearDown(self):
        media.reset_sessions()
        cachectl.reset_registry()
        self.tmp.cleanup()

    def cleaner(self, **settings):
        base = {"budgets": {c: 0 for c in cachectl.AUTO_CLASSES}, "grace_s": {c: 0 for c in cachectl.AUTO_CLASSES},
                "max_total": 0}
        base.update(settings)
        return cachectl.Cleaner(cachectl.catalog_for(self.cache), lambda: base, log=lambda *a, **k: None)


@unittest.skipUnless(HAVE_FFMPEG, "FFmpeg not installed")
class FrameIndex(Base):
    def test_removed_between_check_and_read_is_rebuilt(self):
        first = media.frame_index(self.clip, 0, self.cache)
        rel = f"index/{media._index_key(self.clip, 0)}.json"
        self.assertTrue((self.cache / rel).is_file())
        row = cachectl.catalog_for(self.cache).rows()[rel]
        self.assertEqual(row["source"], str(self.clip))           # provenance recorded by the writer
        self.assertEqual(row["rev"], media.cache_revision())
        real = Path.read_text

        def vanish(self_path, *a, **k):            # the cleaner removes the file right before the read
            if self_path.name.endswith(".json") and self_path.parent.name == "index":
                self_path.unlink(missing_ok=True)
            return real(self_path, *a, **k)

        with mock.patch.object(Path, "read_text", vanish):
            again = media.frame_index(self.clip, 0, self.cache)
        self.assertEqual(again, first)
        self.assertEqual(media.frame_index(self.clip, 0, self.cache), first)

    def test_damaged_index_is_a_miss(self):
        first = media.frame_index(self.clip, 0, self.cache)
        path = self.cache / f"index/{media._index_key(self.clip, 0)}.json"
        path.write_text('{"half')
        self.assertEqual(media.frame_index(self.clip, 0, self.cache), first)

    def test_probe_gop_survives_a_missing_index(self):
        info = media.probe(self.clip, self.cache)
        self.assertNotIn("gop", info["streams"][0])


@unittest.skipUnless(HAVE_FFMPEG, "FFmpeg not installed")
class Frames(Base):
    def test_viewer_lease_keeps_folder_and_removed_folder_rebuilds_identically(self):
        index = media.frame_index(self.clip, 0, self.cache)
        data, info = media.extract_frame(self.clip, index, 10, "png", cache_dir=self.cache)
        hit, hit_info = media.extract_frame(self.clip, index, 10, "png", cache_dir=self.cache)
        self.assertTrue(hit_info["cached"])
        self.assertEqual(sha(hit), sha(data))
        folder = next((self.cache / "frames").iterdir())
        # the viewer holds a session lease (renewed by each request): the cleaner keeps the folder
        self.cleaner().run_cycle("test")
        self.assertTrue(folder.is_dir())
        # the lease expires (viewer closed): the cleaner removes it, the next request decodes the same picture
        media.reset_sessions()          # first stop the decoder (a running decoder renews its own lease)
        cachectl.catalog_for(self.cache).release_holder(cachectl._holder("viewer"))
        cachectl.catalog_for(self.cache).release_holder(cachectl._holder("decoder"))
        self.cleaner().run_cycle("test")
        self.assertFalse(folder.exists())
        again, again_info = media.extract_frame(self.clip, index, 10, "png", cache_dir=self.cache)
        self.assertFalse(again_info["cached"])
        self.assertEqual(sha(again), sha(data))
        self.assertEqual(again_info["checksum"], info["checksum"])

    def test_emergency_serves_frames_without_writing(self):
        index = media.frame_index(self.clip, 0, self.cache)
        reference, _ = media.extract_frame(self.clip, index, 7, "png", cache_dir=self.dir / "other-cache")
        with mock.patch.object(cachectl.Catalog, "writes_allowed", return_value=(False, "full")):
            data, info = media.extract_frame(self.clip, index, 7, "png", cache_dir=self.cache)
        self.assertEqual(sha(data), sha(reference))
        self.assertFalse((self.cache / "frames").exists())


@unittest.skipUnless(HAVE_FFMPEG, "FFmpeg not installed")
class Proxies(Base):
    def wait(self, pm, key, timeout=120):
        end = time.time() + timeout
        while time.time() < end:
            status = pm.status(key)
            if status["status"] in ("complete", "failed"):
                return status
            time.sleep(0.2)
        raise AssertionError("proxy did not finish")

    def test_playback_lease_then_rebuild_after_removal(self):
        pm = media.ProxyManager(self.cache)
        job = pm.request(self.clip, 0, "off", "auto", 960)
        self.assertEqual(self.wait(pm, job["key"])["status"], "complete")
        key = f"proxy/{job['key']}.mp4"
        row = cachectl.catalog_for(self.cache).rows()[key]
        self.assertEqual(row["source"], str(self.clip))
        handle = pm.open(job["key"])                      # first range request: playback session lease
        self.assertIsNotNone(handle)
        self.cleaner().run_cycle("test")                  # proxy budget 0, grace 0: still kept while playing
        self.assertTrue((self.cache / key).exists())
        handle.seek(1000)
        self.assertTrue(handle.read(1000))
        handle.close()
        cachectl.catalog_for(self.cache).release_holder(cachectl._holder("playback"))
        self.cleaner().run_cycle("test")
        self.assertFalse((self.cache / key).exists())
        self.assertIsNone(pm.open(job["key"]))           # the player gets 404 {"missing": true} ...
        self.assertEqual(pm.status(job["key"])["status"], "missing")
        again = pm.request(self.clip, 0, "off", "auto", 960)   # ... and requests it again: rebuilt
        self.assertEqual(again["key"], job["key"])
        self.assertEqual(self.wait(pm, job["key"])["status"], "complete")
        self.assertEqual(list((self.cache / "proxy").glob("*.tmp.mp4")), [])

    def test_no_space_refuses_the_build(self):
        pm = media.ProxyManager(self.cache)
        with mock.patch.object(cachectl.Catalog, "writes_allowed", return_value=(False, "not enough disk space")):
            with self.assertRaises(media.NoSpace):
                pm.request(self.clip, 0, "off", "auto", 960)
        self.assertFalse((self.cache / "proxy").exists() and any((self.cache / "proxy").iterdir()))

    def test_build_stops_when_the_disk_fills(self):
        pm = media.ProxyManager(self.cache)
        clip = make_clip(self.dir / "long.ts", 20)
        calls = [0]

        def allowed(self_cat, cls, need=0):
            calls[0] += 1
            return (calls[0] < 2, "not enough disk space")

        with mock.patch.object(cachectl.Catalog, "writes_allowed", allowed), \
                mock.patch.object(media.time, "monotonic", side_effect=lambda c=[0.0]: c.__setitem__(0, c[0] + 3) or c[0]):
            job = pm.request(clip, 0, "auto", "auto", 0)
            status = self.wait(pm, job["key"])
        self.assertEqual(status["status"], "failed")
        self.assertIn("disk space", status["error"])
        self.assertEqual(list((self.cache / "proxy").glob("*.tmp.mp4")), [])


@unittest.skipUnless(HAVE_FFMPEG, "FFmpeg not installed")
class ProbesAndSignatures(Base):
    def test_hdr_probe_rebuilds(self):
        first = media._hdr_frames(self.clip, 0, self.cache)
        files = list((self.cache / "hdr").glob("*.json"))
        self.assertEqual(len(files), 1)
        files[0].unlink()
        self.assertEqual(media._hdr_frames(self.clip, 0, self.cache), first)

    def test_job_leases_and_pins_signatures(self):
        spec = {"holder": "pq:1790000000-abcdef01", "pin_days": 14, "reason": "PQ comparison 1790000000-abcdef01"}
        seen = {}
        with cachectl.job_scope(spec):
            sig = framealign.signatures(self.clip, 0, mode="pq", cache_dir=self.cache)
            cat = cachectl.catalog_for(self.cache)
            seen["leases"] = cat.leases()
        key = next(k for k in seen["leases"] if k.startswith("align/"))
        self.assertTrue(any(lease["label"].startswith("PQ comparison 1790000000") for lease in seen["leases"][key]))
        row = cat.rows()[key]
        self.assertGreater(row["pinned_until"], time.time() + 13 * 86400)
        self.assertIn("PQ comparison", row["pin_reason"])
        self.assertNotIn(key, cat.leases())              # released at the end of the job
        (self.cache / key).unlink()                       # removed: the next comparison decodes the same signatures
        again = framealign.signatures(self.clip, 0, mode="pq", cache_dir=self.cache)
        self.assertEqual(sig.times.tolist(), again.times.tolist())
        self.assertEqual(sig.frames.tobytes() if hasattr(sig, "frames") else len(sig), again.frames.tobytes()
                         if hasattr(again, "frames") else len(again))


class FakeStore:
    def __init__(self):
        self.events = []

    def event(self, severity, source, code, message, timestamp=None):
        self.events.append((severity, source, code, message))


class FakeManager:
    def __init__(self, root: Path):
        self.cache_dir = root / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = root / "config.json"
        self.settings = {"cache_log": False}
        self.lock = threading.Lock()
        self.store = FakeStore()
        self.written = 0

    def _write_config(self):
        self.written += 1
        self.config_path.write_text(json.dumps(self.settings))


class SettingsApi(unittest.TestCase):
    def setUp(self):
        cachectl.reset_registry()
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = FakeManager(Path(self.tmp.name))
        self.mc = MediaCache(self.manager)

    def tearDown(self):
        self.mc.stop()
        cachectl.reset_registry()
        self.tmp.cleanup()

    def test_validated_stored_and_applied_without_restart(self):
        with self.assertRaises(ValueError):
            self.mc.save_settings({"low_watermark": "1%"})
        self.assertEqual(self.manager.written, 0)
        out = self.mc.save_settings({"budgets": {"proxy": "5GiB"}, "mode": "dry-run"})
        self.assertEqual(out["resolved"]["budgets"]["proxy"], 5 << 30)
        self.assertEqual(json.loads(self.manager.config_path.read_text())["cache"]["budgets"]["proxy"], "5GiB")
        self.assertEqual(self.mc.cleaner.settings()["mode"], "dry-run")         # the running cleaner reads it
        usage = self.mc.usage()
        self.assertEqual(usage["mode"], "dry-run")
        self.assertEqual(usage["resolved"]["budgets"]["proxy"], 5 << 30)

    def test_dry_run_mode_removes_nothing(self):
        (self.manager.cache_dir / "frames/x").mkdir(parents=True)
        (self.manager.cache_dir / "frames/x/1.jpg").write_bytes(b"x" * 1000)
        self.mc.save_settings({"mode": "dry-run", "budgets": {"frames": "0"}, "grace_s": {"frames": 0}})
        self.mc.cleaner.run_cycle("test")
        self.assertTrue((self.manager.cache_dir / "frames/x/1.jpg").exists())
        self.assertEqual(self.mc.catalog.events(5)[0]["action"], "dry-run")
        self.mc.save_settings({"mode": "on", "budgets": {"frames": "0"}, "grace_s": {"frames": 0}})
        self.mc.cleaner.run_cycle("test")
        self.assertFalse((self.manager.cache_dir / "frames/x").exists())

    def test_manual_plan_then_clean_and_stale_plan(self):
        (self.manager.cache_dir / "alignment").mkdir()
        (self.manager.cache_dir / "alignment/old.npy").write_bytes(b"x" * 100)
        plan = self.mc.plan({"classes": ["legacy"]})
        self.assertEqual([c["key"] for c in plan["remove"]], ["alignment/old.npy"])
        self.assertTrue((self.manager.cache_dir / "alignment/old.npy").exists())    # preview removes nothing
        done = self.mc.clean({"plan_id": plan["id"]})
        self.assertEqual(done["removed"], 1)
        with self.assertRaises(ValueError):
            self.mc.clean({"plan_id": plan["id"]})                                  # a plan runs once
        with self.assertRaises(ValueError):
            self.mc.plan({"classes": ["results"]})                                  # results: separate, typed DELETE

    def test_emergency_event(self):
        fs = {"total": 100 << 30, "free": 1 << 30, "used": 99 << 30}
        with mock.patch.object(cachectl, "fs_stats", return_value=fs):
            self.mc.cleaner.run_cycle("test")
        codes = [e[2] for e in self.manager.store.events]
        self.assertIn("CACHE_EMERGENCY", codes)
        self.assertEqual(self.mc.cleaner.state, "emergency")
        fs["free"] = 30 << 30
        with mock.patch.object(cachectl, "fs_stats", return_value=fs):
            self.mc.cleaner.run_cycle("test")
        self.assertIn("CACHE_EMERGENCY_CLEAR", [e[2] for e in self.manager.store.events])


class FakePq:
    def __init__(self, root: Path, jobs):
        self.root, self.jobs = root, jobs
        self.deleted = []

    def list(self):
        return self.jobs

    def delete(self, job_id):
        self.deleted.append(job_id)
        self.jobs[:] = [j for j in self.jobs if j["id"] != job_id]
        return {"deleted": job_id}


class ResultsApi(unittest.TestCase):
    def test_only_results_of_deleted_files_with_typed_delete(self):
        cachectl.reset_registry()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = FakeManager(root)
            kept = root / "kept.ts"
            kept.write_bytes(b"x")
            jobs = [{"id": "1-gone", "status": "complete", "reference": {"path": str(root / "gone-ref.ts"), "name": "r"},
                     "output": {"path": str(root / "gone-out.ts"), "name": "o"}},
                    {"id": "2-half", "status": "complete", "reference": {"path": str(kept), "name": "k"},
                     "output": {"path": str(root / "gone.ts"), "name": "g"}},
                    {"id": "3-busy", "status": "running", "reference": {"path": str(root / "a.ts"), "name": "a"},
                     "output": {"path": str(root / "b.ts"), "name": "b"}}]
            pq = FakePq(root, jobs)
            mc = MediaCache(manager, pq, None)
            listing = mc.results()
            self.assertEqual(listing["eligible"], ["pq:1-gone"])
            with self.assertRaises(ValueError):
                mc.clean_results({"ids": ["pq:1-gone"], "confirmation": "delete"})
            out = mc.clean_results({"ids": ["pq:1-gone", "pq:2-half", "pq:3-busy"], "confirmation": "DELETE"})
            self.assertEqual(pq.deleted, ["1-gone"])
            self.assertEqual(out["removed"], 1)
            self.assertEqual({s["id"]: s["reason"] for s in out["skipped"]},
                             {"pq:2-half": "its source files exist", "pq:3-busy": "in use"})
            self.assertEqual(mc.results(any_missing=True)["eligible"], ["pq:2-half"])
            mc.stop()
        cachectl.reset_registry()


if __name__ == "__main__":
    unittest.main()
