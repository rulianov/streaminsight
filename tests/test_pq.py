import csv
import io
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

from streamscope import pq
from streamscope.pq_jobs import PqJobs


def moving_texture(count: int, seed: int = 1) -> np.ndarray:
    """48x27 thumbnails of a random texture panning with varying speed: distinct, natural-like motion."""
    rng = np.random.default_rng(seed)
    texture = rng.integers(0, 255, (300, 8000)).astype(np.float32)
    texture = (texture + np.roll(texture, 1, 0) + np.roll(texture, 1, 1) + np.roll(texture, 2, 1)) / 4
    x = np.cumsum(rng.uniform(2, 6, count)).astype(int)
    y = (50 + 40 * np.sin(np.arange(count) / 40)).astype(int)
    frames = np.stack([texture[y[i]:y[i] + 27 * 4:4, x[i]:x[i] + 48 * 4:4] for i in range(count)])
    return frames.reshape(count, -1).clip(0, 255).astype(np.uint8)


def side(frames: np.ndarray, rate: float) -> dict:
    return {"fp": frames, "times": np.arange(len(frames)) / rate, "rate": rate}


class AlignmentTests(unittest.TestCase):
    def test_global_offset_and_noise(self):
        ref = moving_texture(900)
        noisy = np.clip(ref[137:737].astype(int) + np.random.default_rng(2).normal(0, 12, (600, 1296)), 0, 255)
        found = pq.align(side(ref, 30), side(noisy.astype(np.uint8), 30), None)  # framealign (cycle 21)
        self.assertEqual(found["lag"], 137)
        self.assertEqual(found["ref_frames"][:2], [137, 138])
        self.assertGreater(found["similarity"], .9)
        self.assertGreater(found["separation"], .02)

    def test_missing_and_repeated_pictures_are_tracked(self):
        ref = moving_texture(1200)
        dropped = np.concatenate([ref[50:350], ref[362:900]])
        result = pq.align(side(ref, 30), side(dropped, 30), None)
        self.assertEqual([(e["kind"], e["frames"], e["output_frame"]) for e in result["events"]], [("missing", 12, 300)])
        pairs = dict(zip(result["dis_frames"], result["ref_frames"]))
        self.assertEqual((pairs[0], pairs[299], pairs[300], pairs[837]), (50, 349, 362, 899))
        repeated = np.concatenate([ref[100:400], ref[380:700]])
        result = pq.align(side(ref, 30), side(repeated, 30), None)
        self.assertEqual([(e["kind"], e["frames"]) for e in result["events"]], [("repeated", 20)])
        long_gap = np.concatenate([ref[0:300], ref[600:900]])  # a 10 s outage in a capture
        result = pq.align(side(ref, 30), side(long_gap, 30), None)
        self.assertEqual([(e["kind"], e["frames"]) for e in result["events"]], [("jump", 300)])  # >= 1 s: outage

    def test_field_rate_reference_and_phase(self):
        ref = moving_texture(1200)  # e.g. 1080i deinterlaced to 59.94 pictures/s
        for phase in (0, 1):
            output = ref[phase + 200::2][:400]  # a 29.97p encode made from one field phase
            result = pq.align(side(ref, 59.94), side(output, 29.97), None)
            self.assertEqual((result["ref_step"], result["dis_step"], result["phase"]), (2, 1, phase))
            self.assertEqual(result["ref_frames"][:3], [200 + phase, 202 + phase, 204 + phase])
            self.assertAlmostEqual(result["offset_s"], (200 + phase) / 59.94, places=3)

    def test_non_integer_rates_and_unrelated_content_are_refused(self):
        ref = moving_texture(600)
        with self.assertRaisesRegex(ValueError, "integer multiples"):
            pq.align(side(ref, 25), side(ref[:300], 29.97), None)
        with self.assertRaisesRegex(ValueError, "not reliable"):
            pq.align(side(ref, 30), side(moving_texture(300, seed=9), 30), None)

    def test_pooling(self):
        result = pq.summary([100, 100, 0, 100], harmonic=True)
        self.assertEqual(result["mean"], 75)
        self.assertAlmostEqual(result["harmonic_mean"], 4 / (3 / 101 + 1) - 1, places=3)
        self.assertEqual(result["min"], 0)


def has_libvmaf() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    filters = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return " libvmaf " in filters and " bwdif " in filters and "libx264" in encoders and "prores_ks" in encoders


@unittest.skipUnless(has_libvmaf(), "FFmpeg with libvmaf, libx264 and prores_ks is required")
class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        root = Path(cls.directory.name)
        (root / "references").mkdir()
        (root / "outputs").mkdir()
        cls.root = root
        cls.reference = root / "references" / "master-540i.mov"
        ff = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        subprocess.run(ff + ["-f", "lavfi", "-i", "testsrc2=size=960x540:rate=60000/1001", "-f", "lavfi",
                             "-i", "mandelbrot=size=960x540:rate=60000/1001", "-t", "8", "-filter_complex",
                             "[0:v][1:v]blend=all_mode=average,tinterlace=mode=interleave_top,setfield=tff",
                             "-c:v", "prores_ks", "-profile:v", "1", "-flags", "+ildct+ilme", "-field_order", "tt",
                             str(cls.reference)], check=True)
        cls.output = root / "outputs" / "encode-270p.ts"
        subprocess.run(ff + ["-ss", "1", "-i", str(cls.reference), "-vf", "bwdif=mode=send_frame,scale=480:270",
                             "-c:v", "libx264", "-crf", "24", "-r", "30000/1001", "-an", str(cls.output)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def params(self, output: Path, **extra) -> dict:
        return {"model": "hd", "reference": {"path": str(self.reference), "stream": 0, "scan": "auto"},
                "output": {"path": str(output), "stream": 0, "scan": "auto"}, "threads": 4,
                "work_dir": str(self.root), **extra}

    def test_identity_scores_near_perfect(self):
        result = pq.run(self.params(self.reference, max_duration_s=5, extended=True), lambda v: None)
        self.assertEqual(result["alignment"]["offset_s"], 0)
        self.assertGreater(result["summary"]["vmaf"]["mean"], 97)
        self.assertGreater(result["summary"]["vmaf_neg"]["mean"], 97)
        self.assertGreater(result["summary"]["ms_ssim"]["mean"], .999)
        self.assertGreater(result["summary"]["psnr_y"]["mean"], 60)
        self.assertTrue(result["reference"]["interlaced"])
        self.assertIn("bwdif=mode=send_field:parity=tff", result["reference"]["filters"])

    def test_interlaced_master_against_late_low_resolution_encode(self):
        result = pq.run(self.params(self.output), lambda v: None)
        alignment = result["alignment"]
        self.assertEqual((alignment["ref_step"], alignment["dis_step"]), (2, 1))
        self.assertAlmostEqual(alignment["offset_s"], 1.0, delta=0.04)
        self.assertEqual(alignment["events"], [])
        self.assertEqual((result["compare"]["width"], result["compare"]["height"]), (1920, 1080))
        frames = result["frames"]
        self.assertEqual(len(frames["vmaf"]), result["compare"]["frames"])
        self.assertEqual(set(result["summary"]), {"vmaf", "psnr_y", "psnr_cb", "psnr_cr", "ssim"})
        self.assertGreater(result["compare"]["frames"], 180)
        self.assertTrue(30 < result["summary"]["psnr_y"]["mean"] < 60)
        self.assertTrue(0 < result["summary"]["vmaf"]["mean"] < 100)

    def test_job_queue_csv_and_cancel(self):
        cache = self.root / "cache"
        jobs = PqJobs(cache, {"PQ references": self.root / "references", "PQ outputs": self.root / "outputs"}, 4)
        try:
            listing = jobs.files()
            self.assertEqual({f["name"] for f in listing["files"]}, {"master-540i.mov", "encode-270p.ts"})
            with self.assertRaisesRegex(ValueError, "outside"):
                jobs.resolve("/etc/passwd")
            created = jobs.submit({"reference": {"path": str(self.reference)},
                                   "outputs": [{"path": str(self.output)}, {"path": str(self.output)}],
                                   "model": "hd", "max_duration_s": 5})
            first, second = (job["id"] for job in created)
            deadline = time.time() + 300
            while jobs.get(first)["status"] in ("queued", "running") and time.time() < deadline:
                if jobs.get(first)["status"] == "running":
                    self.assertIn(jobs.get(second)["status"], ("queued",))
                time.sleep(.5)
            job = jobs.get(first)
            self.assertEqual(job["status"], "complete", job.get("error"))
            self.assertIsNotNone(job["summary"]["vmaf"])
            name, body = jobs.csv(first)
            rows = list(csv.reader(io.StringIO(body.decode())))
            self.assertTrue(name.endswith(".csv"))
            self.assertEqual(len(rows) - 1, job["result"]["compare"]["frames"])
            deadline = time.time() + 30
            while jobs.get(second)["status"] != "running" and time.time() < deadline:
                time.sleep(.2)
            jobs.delete(second)
            self.assertNotIn(second, {j["id"] for j in jobs.list()})
            jobs.delete(first)
            self.assertFalse(list((cache / "pq-jobs").glob(f"{first}*")))
        finally:
            jobs.stop()


if __name__ == "__main__":
    unittest.main()
