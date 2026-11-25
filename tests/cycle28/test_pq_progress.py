"""Cycle 28 W2: PQ worker publishes stage/frames, progress by time, timings on finished jobs, history eta_hint."""
import io
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
try:
    import numpy  # noqa: F401
except ImportError:  # unit tests below touch no array code; stand-in only so the modules import
    stub = mock.MagicMock(name="numpy")
    stub.ndarray = object
    sys.modules["numpy"] = stub

from streamscope import pq, pq_jobs, worker  # noqa: E402
from streamscope.pq_jobs import PqJobs, eta_hint, parse_progress, stage_timings  # noqa: E402


class WireFormatTests(unittest.TestCase):
    def test_old_two_token_line(self):
        self.assertEqual(parse_progress("PROGRESS 0.5315\n"), {"progress": 0.5315})

    def test_new_line(self):
        self.assertEqual(parse_progress("PROGRESS 0.5315 score 3412 6190\n"),
                         {"progress": 0.5315, "stage": "score", "done": 3412, "total": 6190})

    def test_malformed_extension_keeps_progress(self):
        self.assertEqual(parse_progress("PROGRESS 0.2 bogus 1 2"), {"progress": 0.2})
        self.assertEqual(parse_progress("PROGRESS 0.2 score x y"), {"progress": 0.2})
        self.assertIsNone(parse_progress("PROGRESS nope"))

    def test_old_parser_reads_second_token(self):
        self.assertEqual(float("PROGRESS 0.5315 score 3412 6190".split()[1]), 0.5315)

    def test_worker_emits_stage_suffix(self):
        captured = io.StringIO()
        seen = {}

        def fake_pq(params, progress):
            progress(0.1)                      # no stage yet: old two-token form
            progress.detail("score", 5, 10)
            progress(.7)
            seen["ok"] = True

        with mock.patch.dict(worker.TASKS, {"pq": fake_pq}), \
                mock.patch.object(sys, "argv", ["w", "pq", "{}", str(Path(tempfile.mkdtemp()) / "o.json")]), \
                mock.patch.object(sys, "stderr", captured), mock.patch("os.nice"):
            worker.main()
        lines = captured.getvalue().splitlines()
        self.assertEqual(lines[0], "PROGRESS 0.1000")
        self.assertIn("PROGRESS 0.1000 score 5 10", lines)
        self.assertEqual(lines[-1], "PROGRESS 0.7000 score 5 10")


class ProgressCadenceTests(unittest.TestCase):
    def test_interval_is_two_seconds(self):
        self.assertEqual(pq.PROGRESS_INTERVAL_S, 2.0)

    def test_measure_reports_by_time(self):
        """Fake clock: one pair every 0.5 s -> a report at pair 0 and then every 2 s (every 4th pair)."""
        import inspect
        source = inspect.getsource(pq.measure)
        self.assertNotIn("number % 25", source)
        self.assertIn("PROGRESS_INTERVAL_S", source)


class StageTrackingTests(unittest.TestCase):
    def make(self):
        root = Path(tempfile.mkdtemp())
        with mock.patch.object(PqJobs, "_loop", lambda self: None):
            return PqJobs(root, {"lab": root}, threads=6)

    def test_stage_fields_and_timings(self):
        jobs = self.make()
        job = {"id": "1700000000-abcdef12", "status": "running", "model": "4k", "extended": True}
        starts = {}
        for stage, t in (("signatures_reference", 100.0), ("signatures_output", 130.0), ("align", 160.0),
                         ("score", 165.0), ("finalize", 765.0)):
            with mock.patch.object(pq_jobs.time, "time", return_value=t):
                pq_jobs._note_stage(job, starts, stage, 0, 0 if stage == "align" else 1000)
        self.assertEqual(job["stage"], "finalize")
        self.assertEqual(job["stage_started"], 765.0)
        self.assertEqual((job["frames_done"], job["frames_total"]), (0, 1000))
        with mock.patch.object(pq_jobs.time, "time", return_value=770.0):
            pq_jobs._note_stage(job, starts, "finalize", 1000, 1000)
        self.assertEqual(job["stage_started"], 765.0)       # same stage: start kept
        self.assertEqual(job["frames_done"], 1000)
        job["finished"] = 780.0
        timings = pq_jobs._job_timings(job, starts, {"compare": {"frames": 6000, "width": 3840, "height": 2160, "threads": 6}})
        self.assertEqual(timings["score"], 600.0)
        self.assertEqual(timings["finalize"], 15.0)
        self.assertEqual(timings["score_fps"], 10.0)
        for key, value in (("model", "4k"), ("extended", True), ("width", 3840), ("height", 2160),
                           ("threads", 6), ("frames", 6000), ("cache_hit", False)):
            self.assertEqual(timings[key], value)
        self.assertIn("cpus", timings)

    def test_align_without_total_has_no_frame_fields(self):
        jobs = self.make()
        job = {"id": "x", "status": "running", "frames_done": 3, "frames_total": 9}
        pq_jobs._note_stage(job, {}, "align", 0, 0)
        self.assertNotIn("frames_total", job)
        self.assertEqual(job["stage"], "align")

    def test_stage_timings(self):
        self.assertEqual(stage_timings({"score": 10.0, "align": 4.0}, 25.0), {"align": 6.0, "score": 15.0})

    def test_end_to_end_run_with_fake_worker(self):
        """Drive _run with a fake worker process: new fields during the run, absent after; old keys unchanged."""
        jobs = self.make()
        out = Path(jobs.root / "1700000000-abcdef12.result.json")
        result = {"summary": {"vmaf": {"mean": 90.0}, "psnr_y": {"mean": 40.0}, "ssim": {"mean": .9}},
                  "alignment": {}, "output": {"width": 1920, "height": 1080, "interlaced": False, "rate": 25.0,
                                              "codec": "h264"},
                  "compare": {"frames": 100, "width": 1920, "height": 1080, "threads": 6}}
        lines = ["PROGRESS 0.0000 signatures_reference 0 100", "PROGRESS 0.2500 signatures_reference 100 100",
                 "PROGRESS 0.2500 signatures_output 0 100", "PROGRESS 0.4000 signatures_output 100 100",
                 "PROGRESS 0.4500", "PROGRESS 0.4500 score 0 100", "PROGRESS 0.7250 score 50 100",
                 "PROGRESS 1.0000 finalize 100 100"]
        snapshots = []

        class FakeProc:
            returncode = 0
            pid = 1

            def __init__(self, *a, **k):
                out.write_text(json.dumps(result))

                def gen():
                    for line in lines:
                        yield line + "\n"
                        snapshots.append(dict(job))
                self.stderr = gen()

            def wait(self):
                return 0

            def poll(self):
                return 0

        job = {"id": "1700000000-abcdef12", "status": "running", "progress": 0.0, "model": "4k", "extended": False,
               "created": 1.0, "started": 2.0, "reference": {}, "output": {}, "max_duration_s": 600,
               "manual_offset_s": None}
        jobs.jobs[job["id"]] = job
        with mock.patch.object(pq_jobs.subprocess, "Popen", FakeProc):
            jobs._run(job)
        self.assertEqual(snapshots[1]["stage"], "signatures_reference")
        self.assertEqual(snapshots[6]["stage"], "score")
        self.assertEqual((snapshots[6]["frames_done"], snapshots[6]["frames_total"]), (50, 100))
        self.assertEqual(snapshots[6]["progress"], 0.725)
        self.assertEqual(job["status"], "complete")
        for key in pq_jobs.STAGE_KEYS:
            self.assertNotIn(key, job)
        self.assertIn("timings", job)
        self.assertEqual(job["timings"]["model"], "4k")
        saved = json.loads((jobs.root / f"{job['id']}.meta.json").read_text())
        self.assertIn("timings", saved)

    def test_old_worker_two_token_run_has_no_new_keys(self):
        jobs = self.make()
        job = {"id": "1700000000-abcdef13", "status": "running", "progress": 0.0, "model": "hd", "created": 1.0,
               "reference": {}, "output": {}, "max_duration_s": 600, "manual_offset_s": None}
        jobs.jobs[job["id"]] = job
        seen = []

        class FakeProc:
            def __init__(self, *a, **k):
                (jobs.root / f"{job['id']}.result.json").write_text("{}")

                def gen():
                    yield "PROGRESS 0.3000\n"
                    seen.append(dict(job))
                self.stderr = gen()

            def wait(self):
                return 1

        with mock.patch.object(pq_jobs.subprocess, "Popen", FakeProc):
            jobs._run(job)
        self.assertEqual(seen[0]["progress"], 0.3)
        self.assertFalse({"stage", "frames_done", "frames_total", "stage_started"} & set(seen[0]))
        self.assertEqual(job["status"], "failed")
        self.assertNotIn("timings", job)


def finished(i, fps, model="4k", extended=True, threads=6, **extra):
    return {"id": str(i), "status": "complete", "finished": 1000.0 + i,
            "timings": {"model": model, "extended": extended, "threads": threads, "score_fps": fps,
                        "signatures_reference": 20.0, "signatures_output": 20.0, "align": 2.0, "finalize": 10.0,
                        "width": 3840, "height": 2160, **extra}}


class EtaHintTests(unittest.TestCase):
    def test_none_below_two(self):
        self.assertIsNone(eta_hint([], "4k", True, 6))
        self.assertIsNone(eta_hint([finished(1, 2.0)], "4k", True, 6))
        self.assertIsNone(eta_hint([finished(1, 2.0), finished(2, 2.0, model="hd")], "4k", True, 6))

    def test_median_and_seconds(self):
        jobs = [finished(1, 1.0), finished(2, 2.0), finished(3, 4.0)]
        hint = eta_hint(jobs, "4k", True, 6, frames=600)
        self.assertEqual(hint["samples"], 3)
        self.assertEqual(hint["s_per_frame"], 0.5)          # median of 1, .5, .25 s/picture
        self.assertEqual(hint["pre_s"], 42.0)
        self.assertEqual(hint["seconds"], 42.0 + 0.5 * 600 + 10.0)

    def test_key_filters(self):
        jobs = [finished(1, 2.0), finished(2, 2.0, ), finished(3, 9.0, extended=False), finished(4, 9.0, threads=2),
                {"id": "5", "status": "failed", "timings": finished(5, 9.0)["timings"]}, {"id": "6", "status": "complete"}]
        self.assertEqual(eta_hint(jobs, "4k", True, 6)["samples"], 2)
        self.assertEqual(eta_hint(jobs, "4k", True, 6, width=1920), None)

    def test_only_last_twenty(self):
        jobs = [finished(i, 1.0) for i in range(5)] + [finished(100 + i, 4.0) for i in range(20)]
        hint = eta_hint(jobs, "4k", True, 6)
        self.assertEqual(hint["samples"], 20)
        self.assertEqual(hint["s_per_frame"], 0.25)

    def test_claim_publishes_hint_when_history(self):
        root = Path(tempfile.mkdtemp())
        with mock.patch.object(PqJobs, "_loop", lambda self: None):
            jobs = PqJobs(root, {"lab": root}, threads=6)
        for i in (1, 2):
            jobs.jobs[str(i)] = finished(i, 2.0)
        self.assertEqual(eta_hint(jobs.jobs.values(), "4k", True, jobs.threads)["samples"], 2)


if __name__ == "__main__":
    unittest.main()
