"""Worker lifecycle with the real PqJobs run loop, a fake comparison subprocess and the store (memory + PostgreSQL)."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from pq_service.config import Config
from pq_service.worker import run_worker

from .fakes import install_fake_worker, result_json
from .helpers import job_doc, make_store, store_kinds
from .sigprobe import needs_child_signals


def alive(pid: int) -> bool:
    """Running, not merely present: with python as PID 1 (the in-image run, no init reaper) a killed, orphaned grandchild
    stays a zombie (state Z) until the container ends, and os.kill(pid, 0) succeeds on a zombie."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):       # no /proc entry (gone, or not Linux): fall back to a signal-0 probe
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    return state not in ("Z", "X")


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
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-worker-")).resolve()
        (self.tmp / "work").mkdir()
        (self.tmp / "results").mkdir()
        self.pidfile = self.tmp / "pids"
        self.store = make_store(self.kind)
        self.cfg = Config.from_env({"PQ_DB_URL": "x", "PQ_WORK_DIR": str(self.tmp / "work"),
                                    "PQ_RESULTS_DIR": str(self.tmp / "results"), "PQ_HEARTBEAT_S": "0.1",
                                    "PQ_THREADS": "2", "POD_NAME": "pod-a"})
        self.env = mock.patch.dict(os.environ, {"FAKE_PQ_RESULT": result_json(), "FAKE_PQ_PIDFILE": str(self.pidfile)})
        self.env.start()
        self.popen = install_fake_worker(self.tmp)
        self.popen.start()

    def tearDown(self):
        self.popen.stop()
        self.env.stop()
        if self.pidfile.exists():
            for pid in map(int, self.pidfile.read_text().split()):
                if alive(pid):
                    try:
                        os.kill(pid, 9)
                    except PermissionError:      # signals refused (AppArmor): the fake sleeps end on their own
                        pass
        if hasattr(self.store, "drop"):
            self.store.drop()

    def add(self, n=1):
        docs = [job_doc(created=1_700_000_000.0 + i) for i in range(n)]
        self.store.insert_jobs(docs)
        return [d["id"] for d in docs]

    def run_bg(self, pod="pod-a"):
        """Run the worker in a thread; returns (thread, adapter holder)."""
        cfg = Config.from_env({"PQ_DB_URL": "x", "PQ_WORK_DIR": str(self.tmp / "work"), "PQ_THREADS": "2",
                               "PQ_RESULTS_DIR": str(self.tmp / "results"), "PQ_HEARTBEAT_S": "0.1", "POD_NAME": pod})
        holder = {}
        thread = threading.Thread(target=lambda: holder.update(rc=run_worker(
            cfg, self.store, install_signals=False, on_adapter=lambda a: holder.update(adapter=a))), daemon=True)
        thread.start()
        return thread, holder

    def wait_running(self):
        self.assertTrue(wait_for(lambda: self.pidfile.exists() and len(self.pidfile.read_text().split()) == 2))
        return list(map(int, self.pidfile.read_text().split()))

    # ------------------------------------------------------------------
    def test_idle_exits_zero(self):
        self.assertEqual(run_worker(self.cfg, self.store, install_signals=False), 0)

    def test_success_publishes_result_before_complete(self):
        [jid] = self.add()
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "ok"}):
            self.assertEqual(run_worker(self.cfg, self.store, install_signals=False), 0)
        doc = self.store.get_doc(jid)
        self.assertEqual((doc["status"], doc["progress"]), ("complete", 1.0))
        self.assertEqual(doc["summary"]["vmaf"], 93.5)
        self.assertEqual(doc["summary"]["frames"], 3)
        self.assertEqual(doc["summary"]["output_format"], "480x270p 29.970 fps h264")
        self.assertIn("started", doc)
        self.assertIn("finished", doc)
        self.assertNotIn("cancel", doc)
        self.assertEqual((self.tmp / "results" / f"{jid}.result.json").read_text(), result_json())
        self.assertEqual(list((self.tmp / "results").glob(".*.tmp")), [])

    def test_failure_is_recorded_and_pod_succeeds(self):
        [jid] = self.add()
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "fail"}):
            self.assertEqual(run_worker(self.cfg, self.store, install_signals=False), 0)
        doc = self.store.get_doc(jid)
        self.assertEqual((doc["status"], doc["error"]), ("failed", "libvmaf exploded"))
        self.assertFalse((self.tmp / "results" / f"{jid}.result.json").exists())

    def test_only_one_job_per_pod(self):
        ids = self.add(3)
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "ok"}):
            run_worker(self.cfg, self.store, install_signals=False)
        statuses = [self.store.get_doc(i)["status"] for i in ids]
        self.assertEqual(statuses, ["complete", "queued", "queued"])

    def test_live_fields_from_progress_line_and_old_monolith(self):
        from pq_service.worker import Heartbeat
        job = {"id": "x", "stage": "score", "stage_started": 12, "frames_done": 3, "frames_total": 10.0}
        beat = Heartbeat(mock.Mock(), job, self.store, "pod-a", 1.0)
        self.assertEqual(beat.live(), {"stage": "score", "stage_started": 12.0, "frames_done": 3, "frames_total": 10})
        job.update(stage="", frames_done="3", frames_total=-1, stage_started=True)     # malformed: dropped
        self.assertEqual(beat.live(), {})
        self.assertEqual(Heartbeat(mock.Mock(), {"id": "x"}, self.store, "pod-a", 1.0).live(), {})   # old: progress only

    def test_heartbeat_passes_live_fields_to_the_store(self):
        [jid] = self.add()
        job = self.store.claim("pod-a")
        job.update(progress=0.6, stage="score", stage_started=5.0, frames_done=7, frames_total=9)
        from pq_service.worker import Heartbeat
        Heartbeat(mock.Mock(), job, self.store, "pod-a", 1.0).beat()
        doc = self.store.get_doc(jid)
        self.assertEqual((doc["progress"], doc["stage"], doc["stage_started"], doc["frames_done"], doc["frames_total"],
                          doc["attempt"]), (0.6, "score", 5.0, 7, 9, 1))

    @needs_child_signals
    def test_heartbeat_writes_progress(self):
        [jid] = self.add()
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "hang"}):
            thread, holder = self.run_bg()
            self.wait_running()
            self.assertTrue(wait_for(lambda: self.store.get_doc(jid)["progress"] == 0.3))
            self.store.delete(jid)                       # end the test
            thread.join(10)

    @needs_child_signals
    def test_cancel_kills_process_group_within_2s(self):
        [jid] = self.add()
        (self.tmp / "results" / f"{jid}.result.json").write_text("{}")
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "hang"}):
            thread, holder = self.run_bg()
            worker_pid, child_pid = self.wait_running()
            self.assertEqual(self.store.get_doc(jid)["status"], "running")
            t0 = time.time()
            self.assertEqual(self.store.delete(jid), "running")           # what DELETE /api/pq/jobs/{id} does
            self.assertTrue(wait_for(lambda: not alive(worker_pid) and not alive(child_pid), timeout=2.0),
                            "comparison process group still alive 2 s after the row was deleted")
            thread.join(5)
            self.assertLess(time.time() - t0, 2.5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(holder["rc"], 0)
        self.assertIsNone(self.store.get_doc(jid))                         # nothing resurrected the row
        self.assertEqual(self.store.list_docs(), [])

    def test_cancel_before_process_starts_never_runs(self):
        from pq_service.adapters import RunAdapter
        adapter = RunAdapter(job_doc(), self.tmp / "work", 2, self.store, self.tmp / "results", "pod-a")
        job = adapter.jobs[next(iter(adapter.jobs))]
        adapter.cancel()
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "hang"}):
            adapter._run(job)
        self.assertFalse(self.pidfile.exists())

    @needs_child_signals
    def test_sigterm_requeues_without_counting_an_attempt(self):
        [jid] = self.add()
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "hang"}):
            thread, holder = self.run_bg()
            self.wait_running()
            holder["adapter"].stopping.set()              # what the SIGTERM handler does
            holder["adapter"]._kill()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        doc = self.store.get_doc(jid)
        self.assertEqual((doc["status"], doc["progress"]), ("queued", 0.0))
        self.assertEqual(self.store.attempts(jid), 0)
        self.assertEqual(self.store.claim("pod-b")["id"], jid)

    def test_crash_then_reaper_then_new_pod_completes(self):
        [jid] = self.add()
        self.store.claim("pod-dead")                      # the pod was killed -9 right after claiming
        self.store.age_heartbeat(jid, 100)
        self.assertEqual(self.store.reap(90, 3), ([jid], []))
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "ok"}):
            run_worker(self.cfg, self.store, install_signals=False)
        self.assertEqual(self.store.get_doc(jid)["status"], "complete")
        self.assertEqual(self.store.attempts(jid), 1)

    def test_three_crashes_end_in_failed(self):
        [jid] = self.add()
        for i in range(3):
            self.assertEqual(self.store.claim(f"dead-{i}")["id"], jid)
            self.store.age_heartbeat(jid, 100)
            self.store.reap(90, 3)
        doc = self.store.get_doc(jid)
        self.assertEqual((doc["status"], doc["error"]),
                         ("failed", "the comparison worker stopped unexpectedly 3 times"))

    @needs_child_signals
    def test_worker_taken_over_by_reaper_does_not_overwrite(self):
        """A worker that lost its heartbeat (reaped, row re-queued) must stop and must not write its result."""
        [jid] = self.add()
        with mock.patch.dict(os.environ, {"FAKE_PQ_MODE": "hang"}):
            thread, holder = self.run_bg()
            worker_pid, child_pid = self.wait_running()
            # API reaper decides the worker is dead. A 0.1 s heartbeat can land between aging and reaping (seen
            # with PostgreSQL), so age and reap until the row is re-queued.
            self.assertTrue(wait_for(lambda: (self.store.age_heartbeat(jid, 1000), self.store.reap(90, 3))[1][0]
                                     == [jid], timeout=5))
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(alive(worker_pid) or alive(child_pid))
        doc = self.store.get_doc(jid)
        self.assertEqual(doc["status"], "queued")


for _kind in store_kinds():
    globals()[f"Worker_{_kind}"] = type(f"Worker_{_kind}", (WorkerBase, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
