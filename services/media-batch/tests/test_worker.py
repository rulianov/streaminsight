"""Worker lifecycle with a fake `run_job` (all paths) and the real run_job + ffmpeg (audio, align) when available."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from media_batch.config import Config
from media_batch.worker import publish_artifacts, run_worker

from .helpers import fake_key, make_store, store_kinds
from .sigprobe import needs_self_signals

A1, C1, AU1 = fake_key("w-a1"), fake_key("w-c1"), fake_key("w-au1", 40)


def wait_for(cond, timeout=10.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


class WorkerBase:
    kind = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-worker-")).resolve()
        self.cache, self.work = self.tmp / "cache", self.tmp / "work"
        self.store = make_store(self.kind)
        self.calls = []
        self.killed = threading.Event()

    def tearDown(self):
        if hasattr(self.store, "drop"):
            self.store.drop()

    def cfg(self, klass="media", **env):
        return Config.from_env({"MB_DB_URL": "x", "MB_CLASS": klass, "MB_CACHE_DIR": str(self.cache),
                                "MB_WORK_DIR": str(self.work), "POD_NAME": "pod-1", "MB_HEARTBEAT_S": "0.05", **env})

    def add(self, key, task, params=None):
        doc = ({"status": "running", "progress": 0.0, "key": key} if task == "audio"
               else {"key": key, "task": task, "status": "queued", "progress": 0})
        with self.store.locked("t") as tx:
            tx.upsert(key, task, params or {"path": "/p", "cache_dir": str(self.cache)}, doc)

    def go(self, runner, klass="media", signals=False, **kw):
        saved = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
        try:
            return run_worker(self.cfg(klass), self.store, install_signals=signals, runner=runner,
                              kill=lambda: (self.killed.set(), 0)[1], **kw)
        finally:
            signal.signal(signal.SIGTERM, saved[0])
            signal.signal(signal.SIGINT, saved[1])

    @staticmethod
    def sigterm_in(seconds):
        threading.Timer(seconds, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()

    def reap_now(self, key):
        """Age the heartbeat and reap. The worker's 50 ms heartbeat can refresh the row between the two calls (then the
        reaper rightly sees a live worker): retry until the reaper has taken the row (1.1.0 flaked under load here)."""
        for _ in range(100):
            self.store.age_heartbeat(key, 500)
            if key in self.store.reap(90, 3)[0]:
                return
        self.fail(f"{key} was never reaped")

    def fake(self, result=None, error=None, before=None):
        def runner(task, params, progress=None, timeout=None, isolate=False):
            self.calls.append((task, dict(params), timeout, isolate))
            if before:
                before(task, params, progress)
            if error:
                raise error
            return result if result is not None else {"ok": True}
        return runner

    # ------------------------------------------------------------------ happy paths
    def test_idle_exits_zero_and_does_not_touch_other_classes(self):
        self.assertEqual(self.go(self.fake()), 0)
        self.add(AU1, "audio")
        self.assertEqual(self.go(self.fake()), 0)                      # media class ignores audio
        self.assertEqual((self.calls, self.store.status_of(AU1)), ([], "queued"))

    def test_align_completes_publishes_json_and_calls_run_job_like_legacy(self):
        self.add(A1, "align", {"a": "/a", "b": "/b", "as": 0, "bs": 0, "search_s": 60.0, "cache_dir": str(self.cache)})
        seen = {}

        def during(task, params, progress):
            progress(0.5)
            seen["doc"] = wait_for(lambda: self.store.get_doc(A1)["progress"] == 0.5)
            seen["status"] = self.store.get_doc(A1)["status"]
        result = {"offset_frames": 3, "reliable": True}
        self.assertEqual(self.go(self.fake(result, before=during)), 0)
        task, params, timeout, isolate = self.calls[0]
        self.assertEqual((task, timeout, isolate), ("align", 1800, True))
        self.assertEqual(params["output_dir"], str(self.work / "artifacts" / A1))
        self.assertEqual({k: v for k, v in params.items() if k != "output_dir"}["search_s"], 60.0)
        self.assertEqual((seen["doc"], seen["status"]), (True, "running"))
        self.assertEqual(json.loads((self.cache / "media-jobs" / f"{A1}.json").read_text()), result)
        self.assertEqual(self.store.get_doc(A1), {"key": A1, "task": "align", "status": "complete", "progress": 1})
        self.assertFalse((self.work / "artifacts" / A1).exists())                  # scratch removed
        self.assertEqual(list((self.cache / "media-jobs").glob("*.tmp")), [])

    def test_captions_publishes_only_listed_artifacts_and_replaces_old_copy(self):
        self.add(C1, "captions", {"path": "/p", "cache_dir": str(self.cache)})
        old = self.cache / "media-jobs" / "artifacts" / C1
        old.mkdir(parents=True)
        (old / "stale.txt").write_text("from a previous run")

        def make(task, params, progress):
            out = Path(params["output_dir"])
            out.mkdir(parents=True, exist_ok=True)
            (out / "report.json").write_text("{}")
            (out / "captions.zip").write_bytes(b"PK")
            (out / "unlisted.tmp").write_text("scratch")
        result = {"artifacts": [{"file": "report.json", "bytes": 2}, {"file": "captions.zip", "bytes": 2}]}
        self.go(self.fake(result, before=make))
        self.assertEqual(sorted(p.name for p in old.iterdir()), ["captions.zip", "report.json"])
        self.assertEqual(list(old.parent.glob(".*")), [])
        self.assertEqual(self.store.get_doc(C1)["status"], "complete")
        self.assertTrue((self.cache / "media-jobs" / f"{C1}.json").is_file())

    def test_audio_runs_unisolated_with_one_hour_timeout_and_writes_audio_cache(self):
        self.add(AU1, "audio", {"path": "/x/y.ts"})
        self.go(self.fake({"streams": [{"i": 0}]}), klass="audio")
        self.assertEqual(self.calls, [("audio_levels", {"path": "/x/y.ts"}, 3600, False)])
        self.assertEqual(json.loads((self.cache / "audio" / f"{AU1}.json").read_text()), {"streams": [{"i": 0}]})
        self.assertEqual(self.store.get_doc(AU1), {"status": "complete", "progress": 1.0, "key": AU1})

    # ------------------------------------------------------------------ failure paths
    def test_failed_job_is_recorded_and_pod_succeeds(self):
        self.add(A1, "align")
        self.assertEqual(self.go(self.fake(error=ValueError("ccextractor not found"))), 0)
        self.assertEqual(self.store.get_doc(A1)["error"], "ccextractor not found")
        self.assertEqual(self.store.get_doc(A1)["status"], "failed")
        self.assertFalse((self.cache / "media-jobs" / f"{A1}.json").exists())

    def test_publish_error_fails_the_job_without_a_result_file(self):
        self.add(C1, "captions")
        result = {"artifacts": [{"file": "../escape", "bytes": 1}]}
        self.go(self.fake(result))
        doc = self.store.get_doc(C1)
        self.assertEqual((doc["status"], doc["error"]), ("failed", "unexpected artifact name '../escape'"))
        self.assertFalse((self.cache / "media-jobs" / f"{C1}.json").exists())

    @needs_self_signals
    def test_sigterm_requeues_the_job_and_kills_descendants(self):
        self.add(A1, "align"); self.add(AU1, "audio")
        states = []

        def block(task, params, progress):
            states[0].stopping.wait(10)
            raise ValueError("align job failed (exit -9)")          # what run_job raises when its child is killed
        self.sigterm_in(0.3)                                         # a real SIGTERM to this process
        self.go(self.fake(before=block), signals=True, on_started=states.append)
        self.assertEqual(self.store.status_of(A1), "queued")
        self.assertEqual(self.store.get_doc(A1), {"key": A1, "task": "align", "status": "queued", "progress": 0})
        self.assertEqual(self.store.attempts(A1), 0)
        self.assertTrue(self.killed.is_set())
        self.assertFalse((self.cache / "media-jobs" / f"{A1}.json").exists())
        # a new pod picks it up and completes it
        self.go(self.fake({"again": 1}))
        self.assertEqual(self.store.get_doc(A1)["status"], "complete")

    @needs_self_signals
    def test_sigterm_audio_keeps_running_doc(self):
        self.add(AU1, "audio")
        states = []

        def block(task, params, progress):
            states[0].stopping.wait(10)
            raise ValueError("killed")
        self.sigterm_in(0.2)
        self.go(self.fake(before=block), klass="audio", signals=True, on_started=states.append)
        self.assertEqual((self.store.status_of(AU1), self.store.get_doc(AU1)["status"]), ("queued", "running"))

    def test_reaped_worker_kills_its_job_and_writes_nothing(self):
        self.add(A1, "align")

        def block(task, params, progress):
            self.reap_now(A1)                                        # the API reaper takes the job away
            self.assertTrue(self.killed.wait(10))
            raise ValueError("killed")
        self.go(self.fake(before=block))
        self.assertEqual(self.store.status_of(A1), "queued")         # re-queued by the reaper, not failed by the worker
        self.assertFalse((self.cache / "media-jobs" / f"{A1}.json").exists())
        self.assertEqual(self.store.attempts(A1), 1)

    def test_late_completion_after_reap_does_not_overwrite(self):
        self.add(A1, "align")

        def reap_then_finish(task, params, progress):
            self.reap_now(A1)
        # the runner returns normally, but the row is not ours any more: complete() must report False
        self.go(self.fake({"x": 1}, before=reap_then_finish))
        self.assertEqual(self.store.status_of(A1), "queued")


for _kind in store_kinds():
    globals()[f"Worker_{_kind}"] = type(f"Worker_{_kind}", (WorkerBase, unittest.TestCase), {"kind": _kind})
del _kind


class PublishTest(unittest.TestCase):
    def test_publish_without_artifacts_is_a_noop(self):
        tmp = Path(tempfile.mkdtemp())
        publish_artifacts(tmp / "w", tmp / "c", "k" * 64, {"offset": 1})
        publish_artifacts(tmp / "w", tmp / "c", "k" * 64, {"artifacts": []})
        self.assertFalse((tmp / "c").exists())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not available")
class RealToolsTest(unittest.TestCase):
    """Unmodified streamscope.worker.run_job in a real subprocess (audio and align), memory store."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-real-")).resolve()
        self.cache, self.work = self.tmp / "cache", self.tmp / "work"
        self.store = make_store("memory")

    def cfg(self, klass):
        return Config.from_env({"MB_DB_URL": "x", "MB_CLASS": klass, "MB_CACHE_DIR": str(self.cache),
                                "MB_WORK_DIR": str(self.work), "POD_NAME": "pod-1", "MB_HEARTBEAT_S": "0.2"})

    def ffmpeg(self, *args):
        subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", *args], check=True)

    def test_audio_levels_end_to_end(self):
        wav = self.tmp / "tone.ts"
        self.ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:a", "aac", "-f", "mpegts", str(wav))
        with self.store.locked("a") as tx:
            tx.upsert(AU1, "audio", {"path": str(wav)}, {"status": "running", "progress": 0.0, "key": AU1})
        self.assertEqual(run_worker(self.cfg("audio"), self.store, install_signals=False), 0)
        self.assertEqual(self.store.status_of(AU1), "complete", self.store.get_doc(AU1))
        result = json.loads((self.cache / "audio" / f"{AU1}.json").read_text())
        self.assertIn("streams", result)
        from streamscope.audio import analyze_audio
        direct = analyze_audio(wav)
        self.assertEqual(json.dumps({k: v for k, v in result.items() if k != "generated"}, sort_keys=True),
                         json.dumps({k: v for k, v in direct.items() if k != "generated"}, sort_keys=True))

    def test_align_end_to_end_finds_the_offset(self):
        a, b = self.tmp / "a.ts", self.tmp / "b.ts"
        src = ["-f", "lavfi", "-i", "mandelbrot=size=320x240:rate=25"]
        self.ffmpeg(*src, "-t", "8", "-c:v", "libx264", "-g", "25", "-bf", "0", "-pix_fmt", "yuv420p", "-f", "mpegts", str(a))
        self.ffmpeg("-ss", "1", "-i", str(a), "-c:v", "libx264", "-g", "25", "-bf", "0", "-pix_fmt", "yuv420p",
                    "-f", "mpegts", str(b))
        params = {"a": str(a), "b": str(b), "as": 0, "bs": 0, "search_s": 5.0, "cache_dir": str(self.cache)}
        with self.store.locked("m") as tx:
            tx.upsert(A1, "align", params, {"key": A1, "task": "align", "status": "queued", "progress": 0})
        self.assertEqual(run_worker(self.cfg("media"), self.store, install_signals=False), 0)
        doc = self.store.get_doc(A1)
        self.assertEqual(doc["status"], "complete", doc)
        result = json.loads((self.cache / "media-jobs" / f"{A1}.json").read_text())
        self.assertIn("offset_frames", result)
        self.assertEqual(abs(result["offset_frames"]), 25, result)


if __name__ == "__main__":
    unittest.main()
