"""Worker lifecycle with a fake ProxyManager (all paths) and the real ProxyManager._build + ffmpeg (end to end)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from media_inspector.config import Config
from media_inspector.worker import kill_descendants, run_worker
from .sigprobe import needs_child_signals

from .helpers import HAVE_FFMPEG, Replica, fake_key, make_store, make_video, store_kinds

K1 = fake_key("w1")


def wait_for(cond, timeout=10.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


class FakeManager:
    """Same surface as ProxyManager for the worker: `dir`, `jobs`, `_build`. `behaviour` decides what a build does."""
    behaviour = "complete"
    release = threading.Event()
    built = []

    def __init__(self, cache_dir: Path) -> None:
        self.dir = cache_dir / "proxy"
        self.jobs = {}

    def _build(self, key, path, stream, deint, parity, width=1280):
        FakeManager.built.append((key, path, stream, deint, parity, width))
        job = self.jobs[key]
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f"{key}.tmp.mp4"
        tmp.write_bytes(b"partial")
        if self.behaviour == "blocked":
            job["progress"] = 0.3
            FakeManager.release.wait(10)
            job.update({"status": "failed", "error": "killed"})
            return
        if self.behaviour == "failed":
            job.update({"status": "failed", "error": "Invalid data found when processing input"})
            return
        if self.behaviour == "raises":
            raise RuntimeError("unexpected")
        meta = {"source_first_frame": 0.0, "source_picture_count": 5, "proxy_video_start": 0.0, "copied": False,
                "preview_width": width, "created": 1.0}
        (self.dir / f"{key}.json").write_text(json.dumps(meta))
        tmp.replace(self.dir / f"{key}.mp4")
        job.update({"status": "complete", "progress": 1.0, **meta})


class WorkerBase:
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-worker-")).resolve()
        self.cache = self.tmp / "cache"
        self.store = make_store(self.kind)
        self.killed = threading.Event()
        FakeManager.behaviour = "complete"
        FakeManager.release = threading.Event()
        FakeManager.built = []

    def tearDown(self):
        FakeManager.release.set()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def cfg(self, **env):
        return Config.from_env({"MI_DB_URL": "x", "MI_CACHE_DIR": str(self.cache), "POD_NAME": "pod-1",
                                "MI_HEARTBEAT_S": "0.05", **env})

    def add(self, key=K1, path="/m/a.ts", width=1280):
        params = {"path": path, "stream": 0, "deint": "off", "parity": "auto", "width": width}
        with self.store.locked("t") as tx:
            tx.upsert(key, params, {"key": key, "status": "running", "progress": 0.0})

    def go(self, **kw):
        def kill():
            self.killed.set()
            FakeManager.release.set()
            return 0
        return run_worker(self.cfg(), self.store, install_signals=False, kill=kill, manager_factory=FakeManager, **kw)

    def test_idle_when_nothing_is_queued(self):
        self.assertEqual(self.go(), 0)
        self.assertEqual(FakeManager.built, [])

    def test_complete_builds_with_the_stored_params_and_records_the_doc(self):
        self.add(width=960)
        self.assertEqual(self.go(), 0)
        self.assertEqual(FakeManager.built, [(K1, Path("/m/a.ts"), 0, "off", "auto", 960)])
        doc = self.store.get_doc(K1)
        self.assertIsNone(doc)                                           # complete rows are hidden from the API view
        self.assertEqual(self.store.status_of(K1), "complete")
        self.assertTrue((self.cache / "proxy" / f"{K1}.mp4").is_file())
        self.assertFalse((self.cache / "proxy" / f"{K1}.tmp.mp4").exists())

    def test_failed_build_is_a_successful_pod_and_cleans_the_temp_file(self):
        FakeManager.behaviour = "failed"
        self.add()
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.store.get_doc(K1), {"key": K1, "status": "failed", "progress": 0.0,
                                                  "error": "Invalid data found when processing input"})
        self.assertEqual(self.store.status_of(K1), "failed")
        self.assertFalse((self.cache / "proxy" / f"{K1}.tmp.mp4").exists())

    def test_unexpected_exception_is_recorded_as_failed(self):
        FakeManager.behaviour = "raises"
        self.add()
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.store.get_doc(K1)["error"], "unexpected")

    def test_progress_is_heartbeated_into_the_row_while_building(self):
        FakeManager.behaviour = "blocked"
        self.add()
        t = threading.Thread(target=self.go)
        t.start()
        self.assertTrue(wait_for(lambda: (self.store.get_doc(K1) or {}).get("progress") == 0.3))
        self.assertEqual(self.store.status_of(K1), "running")
        FakeManager.release.set()
        t.join(10)
        self.assertEqual(self.store.status_of(K1), "failed")

    def test_sigterm_releases_the_job_and_removes_the_partial_file(self):
        FakeManager.behaviour = "blocked"
        self.add()
        holder = {}
        t = threading.Thread(target=self.go, kwargs={"on_started": lambda st: holder.update(state=st)})
        t.start()
        self.assertTrue(wait_for(lambda: "state" in holder and self.store.status_of(K1) == "running"
                                 and (self.cache / "proxy" / f"{K1}.tmp.mp4").exists()))
        holder["state"].stopping.set()                                    # what the SIGTERM handler does (plus kill)
        self.assertTrue(wait_for(self.killed.is_set))                     # the heartbeat keeps killing descendants
        t.join(10)
        self.assertEqual((self.store.status_of(K1), self.store.attempts(K1)), ("queued", 0))
        self.assertEqual(self.store.get_doc(K1), {"key": K1, "status": "running", "progress": 0.0})
        self.assertFalse((self.cache / "proxy" / f"{K1}.tmp.mp4").exists())
        FakeManager.behaviour = "complete"
        self.assertEqual(self.go(), 0)                                    # re-run completes
        self.assertEqual(self.store.status_of(K1), "complete")

    def test_reaped_job_cancels_the_build_and_leaves_the_row_alone(self):
        FakeManager.behaviour = "blocked"
        self.add()
        t = threading.Thread(target=self.go)
        t.start()
        self.assertTrue(wait_for(lambda: self.store.status_of(K1) == "running"))
        # another API replica's reaper. The worker's 50 ms heartbeat can land between aging and reaping (the reaper then
        # rightly sees a live worker; flaky with PostgreSQL), so age and reap until the row is re-queued.
        self.assertTrue(wait_for(lambda: (self.store.age_heartbeat(K1, 500), self.store.reap(90, 3))[1][0] == [K1], timeout=5))
        self.assertTrue(wait_for(self.killed.is_set))
        t.join(10)
        self.assertEqual((self.store.status_of(K1), self.store.attempts(K1)), ("queued", 1))   # untouched by the dead worker


class WorkerRealBuildBase:
    """The real ProxyManager._build, real ffmpeg, then the API serves the result like the monolith."""
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-real-")).resolve()
        (self.tmp / "media").mkdir()
        self.store = make_store(self.kind)
        self.r = Replica(self.tmp, self.store, "pod-a")

    def tearDown(self):
        self.r.stop()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def run_queued(self):
        cfg = Config.from_env({"MI_DB_URL": "x", "MI_CACHE_DIR": str(self.r.cache), "POD_NAME": "worker-1", "MI_HEARTBEAT_S": "0.1"})
        return run_worker(cfg, self.store, install_signals=False)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not available")
    def test_transcoded_proxy_end_to_end(self):
        video = make_video(self.tmp / "media" / "v.ts")
        status, doc, _ = self.r.j("POST", "/api/media/proxy", {"path": str(video), "width": 960, "deint": "off"})
        key = doc["key"]
        self.assertEqual((status, doc["status"]), (202, "running"))
        self.assertEqual(self.run_queued(), 0)
        status, done, _ = self.r.j("GET", f"/api/media/proxy/{key}")
        self.assertEqual((status, done["status"], done["progress"]), (200, "complete", 1.0))
        self.assertEqual((done["copied"], done["preview_width"], done["source_picture_count"]), (False, 960, 50))
        self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(video), "width": 960, "deint": "off"})[1], done)
        status, headers, body = self.r.req("GET", f"/media/proxy/{key}.mp4", headers={"Range": "bytes=0-99"})
        self.assertEqual((status, len(body)), (206, 100))
        self.assertEqual(body[4:8], b"ftyp")
        self.assertEqual(sorted(p.name for p in (self.r.cache / "proxy").iterdir()), [f"{key}.json", f"{key}.mp4"])
        self.assertTrue(any((self.r.cache / "index").iterdir()))                    # the index landed in the shared cache

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not available")
    def test_copy_proxy_and_failed_source(self):
        video = make_video(self.tmp / "media" / "c.ts")
        key = self.r.j("POST", "/api/media/proxy", {"path": str(video), "width": 0})[1]["key"]
        bad = self.tmp / "media" / "bad.ts"
        bad.write_bytes(b"not a video" * 100)
        bad_key = self.r.j("POST", "/api/media/proxy", {"path": str(bad)})[1]["key"]
        self.assertEqual((self.run_queued(), self.run_queued()), (0, 0))
        self.assertEqual(self.r.j("GET", f"/api/media/proxy/{key}")[1]["copied"], True)
        failed = self.r.j("GET", f"/api/media/proxy/{bad_key}")[1]
        self.assertEqual((failed["status"], failed["key"]), ("failed", bad_key))
        self.assertTrue(failed["error"])
        self.assertEqual(self.r.j("POST", "/api/media/proxy", {"path": str(bad)})[1]["status"], "running")   # retry queues again
        self.assertEqual(self.store.status_of(bad_key), "queued")


@needs_child_signals
class KillDescendantsTest(unittest.TestCase):
    def test_kills_children_and_grandchildren(self):
        child = subprocess.Popen(["sh", "-c", "sleep 60 & wait"])
        time.sleep(0.3)
        self.assertGreaterEqual(kill_descendants(), 2)
        child.wait(5)
        self.assertEqual(child.returncode, -signal.SIGKILL)


for _kind in store_kinds():
    globals()[f"Worker_{_kind}"] = type(f"Worker_{_kind}", (WorkerBase, unittest.TestCase), {"kind": _kind})
    globals()[f"WorkerReal_{_kind}"] = type(f"WorkerReal_{_kind}", (WorkerRealBuildBase, unittest.TestCase), {"kind": _kind})
