"""Config, entrypoint, reaper wiring and the process-group kill of the unmodified run_job."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from media_batch import __main__ as entry
from .sigprobe import needs_child_signals
from media_batch.api import Reaper
from media_batch.config import Config

from .helpers import fake_key, make_store


class ConfigTest(unittest.TestCase):
    def test_defaults_follow_the_design(self):
        c = Config.from_env({})
        self.assertEqual(c.media_roots, ("/var/lib/streamscope/captures", "/var/lib/streamscope/uploads"))
        self.assertEqual((c.cache_dir, c.work_dir, c.worker_class), ("/var/lib/media-batch/cache", "/work", "media"))
        self.assertEqual((c.heartbeat_s, c.stale_s, c.max_attempts, c.queue_limit), (2.0, 90.0, 3, 4))
        self.assertEqual(c.tasks, ("align", "captions"))
        self.assertEqual(Config.from_env({"MB_CLASS": "audio"}).tasks, ("audio",))

    def test_invalid_values(self):
        for env in ({"MB_CLASS": "x"}, {"MB_DB_SCHEMA": "a;b"}, {"MB_MEDIA_ROOTS": '"/x"'}, {"MB_MEDIA_ROOTS": "[1]"}):
            with self.assertRaises(ValueError, msg=env):
                Config.from_env(env)

    def test_require_db(self):
        with self.assertRaises(SystemExit):
            Config.from_env({}).require_db()
        Config.from_env({"MB_DB_URL": "postgresql://x"}).require_db()


class EntryTest(unittest.TestCase):
    def test_usage_errors(self):
        for argv in (["nope"], ["worker", "--class"], ["api", "x"], ["worker", "media"]):
            self.assertEqual(entry.main(argv), 2, argv)

    def test_class_flag_sets_the_worker_class(self):
        seen = {}

        def fake_worker(cfg, store):
            seen["class"] = cfg.worker_class
            return 0
        with mock.patch.dict(os.environ, {"MB_DB_URL": "postgresql://x/y", "MB_CLASS": "media"}), \
                mock.patch("media_batch.worker.run_worker", fake_worker):
            self.assertEqual(entry.main(["worker", "--class", "audio"]), 0)
        self.assertEqual(seen["class"], "audio")


class ReaperTest(unittest.TestCase):
    def test_once_requeues_then_fails(self):
        store = make_store("memory")
        key = fake_key("reap")
        with store.locked("m") as tx:
            tx.upsert(key, "align", {}, {"key": key, "task": "align", "status": "queued", "progress": 0})
        cfg = Config.from_env({"MB_STALE_S": "90", "MB_MAX_ATTEMPTS": "2"})
        reaper = Reaper(store, cfg)
        store.claim("p", ("align",))
        self.assertEqual(reaper.once(), ([], []))
        store.age_heartbeat(key, 100)
        self.assertEqual(reaper.once(), ([key], []))
        store.claim("p", ("align",)); store.age_heartbeat(key, 100)
        self.assertEqual(reaper.once(), ([], [key]))
        self.assertEqual(store.get_doc(key)["error"], "the media worker stopped unexpectedly 2 times")


@needs_child_signals
class ProcessGroupKillTest(unittest.TestCase):
    """The timeout of the unmodified run_job(isolate=True) must kill the whole process group (the tester repeats this
    in the cluster under the real AppArmor profile). The child command is swapped for a shell with a grandchild."""

    def test_timeout_kills_grandchildren(self):
        from streamscope import worker as legacy_worker
        pidfile = Path(tempfile.mkdtemp()) / "grandchild.pid"
        real_popen = subprocess.Popen

        def popen(command, **kwargs):
            return real_popen(["sh", "-c", f"sleep 300 & echo $! > {pidfile}; wait"], **kwargs)
        with mock.patch.object(legacy_worker.subprocess, "Popen", popen):
            started = time.time()
            with self.assertRaises(ValueError):
                legacy_worker.run_job("align", {}, None, timeout=1, isolate=True)
        self.assertLess(time.time() - started, 10)
        pid = int(pidfile.read_text())

        def alive() -> bool:
            """Running, not merely present: when python is PID 1 (container entrypoint, no reaper) the orphaned,
            killed grandchild stays a zombie (state Z) until the container ends, and os.kill(pid, 0) succeeds on a zombie."""
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            except (OSError, IndexError):       # no /proc entry (gone, or not Linux): fall back to a signal-0 probe
                try:
                    os.kill(pid, 0)
                except OSError:
                    return False
                return True
            return state not in ("Z", "X")

        for _ in range(50):
            if not alive():
                break
            time.sleep(0.1)
        else:
            os.kill(pid, 9)
            self.fail("grandchild survived the timeout")


if __name__ == "__main__":
    unittest.main()
