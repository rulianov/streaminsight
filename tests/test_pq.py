import csv
import io
import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np

from streamscope import pq
from unittest import mock

from streamscope import pq_jobs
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


class IdlePqJobs(PqJobs):
    """PqJobs without the run thread: jobs stay queued (no FFmpeg needed)."""

    def _loop(self) -> None:
        pass


FAKE_PROBE = {"format": "mov", "duration": 10.0, "streams": [{"index": 0, "codec": "h264", "width": 1920,
                                                              "height": 1080, "rate": 25.0}]}


class ComparisonSetTests(unittest.TestCase):
    """Cycle 20 W4: batch, batch_name, metadata snapshots, set rename/delete, in-use check."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name).resolve()
        for name in ("references", "outputs", "cache"):
            (self.root / name).mkdir()
        self.ref = self.root / "references" / "master.mov"
        self.outs = [self.root / "outputs" / f"enc-{n}.mp4" for n in range(3)]
        for path in (self.ref, *self.outs):
            path.write_bytes(b"x")
        patcher = mock.patch.object(pq_jobs, "probe", return_value=FAKE_PROBE)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.jobs = self.make()

    def tearDown(self):
        self.directory.cleanup()

    def make(self) -> PqJobs:
        return IdlePqJobs(self.root / "cache", {"PQ references": self.root / "references",
                                                "PQ outputs": self.root / "outputs"})

    def submit(self, outputs=None, **extra):
        data = {"reference": {"path": str(self.ref)},
                "outputs": [{"path": str(p)} for p in (outputs or self.outs[:2])], **extra}
        return self.jobs.submit(data)

    def test_one_submit_is_one_set(self):
        created = self.submit(batch_name="  Ladder\x07 A ")
        self.assertEqual({job["batch"] for job in created}, {created[0]["id"]})
        self.assertEqual({job["batch_name"] for job in created}, {"Ladder A"})
        self.assertNotIn("meta", created[0]["reference"])
        listed = {job["id"]: job for job in self.jobs.list()}
        self.assertEqual(listed[created[1]["id"]]["batch"], created[0]["id"])
        single = self.submit(outputs=[self.outs[2]])  # default name is empty, the batch is still the first job
        self.assertEqual((single[0]["batch"], single[0]["batch_name"]), (single[0]["id"], ""))

    def test_append_to_a_set_takes_its_name(self):
        first = self.submit(batch_name="Campaign")
        more = self.submit(outputs=[self.outs[2]], batch=first[0]["id"], batch_name="ignored")
        self.assertEqual((more[0]["batch"], more[0]["batch_name"]), (first[0]["id"], "Campaign"))
        for bad in ("1234567890-deadbeef", "nonsense", 7):
            with self.assertRaisesRegex(ValueError, "^comparison set not found$"):
                self.submit(batch=bad)
        self.assertEqual(len(self.jobs.list()), 3)  # nothing created by the refused calls

    def test_batch_name_limits(self):
        with self.assertRaisesRegex(ValueError, "longer than 120"):
            self.submit(batch_name="x" * 121)
        with self.assertRaisesRegex(ValueError, "must be text"):
            self.submit(batch_name=5)

    def test_metadata_snapshot(self):
        meta = {"title": "Master\n 4K", "role": "reference", "tags": ["UHD", "uhd", " ladder "],
                "settings": [["encoder", "x265"], ["bitrate", "12M"]], "description": "ignored"}
        created = self.jobs.submit({"reference": {"path": str(self.ref), "meta": meta},
                                    "outputs": [{"path": str(self.outs[0]), "meta": {"title": "Enc 0"}},
                                                {"path": str(self.outs[1])}]})
        self.assertEqual(created[0]["reference"]["meta"], {"title": "Master 4K", "role": "reference",
                                                           "tags": ["UHD", "ladder"],
                                                           "settings": [["encoder", "x265"], ["bitrate", "12M"]]})
        self.assertEqual(created[0]["output"]["meta"], {"title": "Enc 0"})  # partial: only the keys sent
        self.assertNotIn("meta", created[1]["output"])
        saved = json.loads((self.root / "cache" / "pq-jobs" / f"{created[0]['id']}.meta.json").read_text())
        self.assertEqual(saved["output"]["meta"]["title"], "Enc 0")

    def test_metadata_snapshot_errors(self):
        cases = [({"settings": [[f"k{n}", "v" * 200] for n in range(20)]}, "^metadata snapshot too large$"),
                 ({"title": "x" * 121}, "^title is longer than 120 characters$"),
                 ({"role": "boss"}, "^role must be one of: reference, encode, capture, other$"),
                 ({"tags": [str(n) for n in range(17)]}, "^at most 16 tags$"),
                 ({"tags": ["bad;tag"]}, '^tag "bad;tag" is not allowed$'),
                 ({"settings": [["k", "v"]] * 25}, "^at most 24 encoder settings$"),
                 ({"settings": [["k"]]}, "pair"),
                 ("text", "must be an object")]
        for meta, error in cases:
            with self.subTest(meta=meta), self.assertRaisesRegex(ValueError, error):
                self.jobs.submit({"reference": {"path": str(self.ref)},
                                  "outputs": [{"path": str(self.outs[0]), "meta": meta}]})
        self.assertEqual(self.jobs.list(), [])

    def test_rename_and_delete_set(self):
        first = self.submit(batch_name="Old")
        other = self.submit(outputs=[self.outs[2]])
        batch = first[0]["batch"]
        result = self.jobs.rename_batch(batch, {"name": "New\x00 name"})
        self.assertEqual(result, {"batch": batch, "batch_name": "New name", "jobs": sorted(j["id"] for j in first)})
        self.assertEqual({j["batch_name"] for j in self.jobs.list() if j["batch"] == batch}, {"New name"})
        self.assertEqual(self.jobs.get(other[0]["id"])["batch_name"], "")
        reloaded = self.make()  # persisted in *.meta.json
        self.assertEqual({reloaded.get(j["id"])["batch_name"] for j in first}, {"New name"})
        with self.assertRaisesRegex(ValueError, "^name is required$"):
            self.jobs.rename_batch(batch, {})
        for bad in ("1234567890-deadbeef", "../x"):
            with self.assertRaisesRegex(ValueError, "^comparison set not found$"):
                self.jobs.rename_batch(bad, {"name": "x"})
            with self.assertRaisesRegex(ValueError, "^comparison set not found$"):
                self.jobs.delete_batch(bad)
        deleted = self.jobs.delete_batch(batch)
        self.assertEqual(deleted, {"batch": batch, "deleted": sorted(j["id"] for j in first)})
        self.assertEqual([j["id"] for j in self.jobs.list()], [other[0]["id"]])
        self.assertFalse(list((self.root / "cache" / "pq-jobs").glob(f"{first[0]['id']}*")))

    def test_delete_set_cancels_the_running_job(self):
        first = self.submit()
        running = first[0]["id"]
        self.jobs.jobs[running]["status"] = "running"
        self.jobs.current = running
        with mock.patch.object(self.jobs, "_kill") as kill:
            self.jobs.delete_batch(first[0]["batch"])
        kill.assert_called_once()
        self.assertEqual(self.jobs.list(), [])

    def test_old_job_docs_load_and_list(self):
        old = {"id": "1700000000-abcdef12", "status": "complete", "progress": 1.0, "created": 1700000000.0,
               "reference": {"path": str(self.ref), "name": "master.mov", "stream": 0, "scan": "auto"},
               "output": {"path": str(self.outs[0]), "name": "enc-0.mp4", "stream": 0, "scan": "auto"},
               "model": "hd", "max_duration_s": 3600, "manual_offset_s": None, "extended": False}
        (self.root / "cache" / "pq-jobs" / f"{old['id']}.meta.json").write_text(json.dumps(old))
        jobs = self.make()
        self.assertEqual(jobs.list(), [old])
        self.assertEqual(pq_jobs.csv_name(old), "vmaf-enc-0-vs-master.csv")
        with self.assertRaisesRegex(ValueError, "comparison set not found"):
            jobs.rename_batch(old["id"], {"name": "x"})  # an old job is not a set

    def test_csv_name_uses_snapshot_titles(self):
        job = {"reference": {"name": "m.mov", "meta": {"title": "Master: 4K / HDR"}},
               "output": {"name": "e.mp4", "meta": {"title": "Encode #1 (6 Mb/s)"}}}
        self.assertEqual(pq_jobs.csv_name(job), "vmaf-Encode-1-6-Mb-s-vs-Master-4K-HDR.csv")
        job["output"]["meta"]["title"] = "///"
        self.assertEqual(pq_jobs.csv_name(job), "vmaf-e-vs-Master-4K-HDR.csv")

    def test_in_use(self):
        self.assertEqual(self.jobs.in_use(str(self.ref)), {"in_use": False, "reason": "", "jobs": []})
        created = self.submit()
        result = self.jobs.in_use(str(self.root / "references" / "." / "master.mov"))
        self.assertTrue(result["in_use"])
        self.assertEqual(result["reason"], "wait for the picture-quality comparison that uses this file")
        self.assertEqual(result["jobs"], sorted(j["id"] for j in created))
        self.assertEqual(self.jobs.in_use(str(self.outs[1]))["jobs"], [created[1]["id"]])
        for job in self.jobs.jobs.values():
            job["status"] = "complete"
        self.assertFalse(self.jobs.in_use(str(self.ref))["in_use"])
        with self.assertRaisesRegex(ValueError, "path is required"):
            self.jobs.in_use("")


class ComparisonSetRouteTests(unittest.TestCase):
    """PUT/DELETE /api/pq/batches/{batch} in app.py."""

    def test_routes(self):
        import http.client
        from http.server import ThreadingHTTPServer
        from streamscope.app import ApiHandler

        calls = []

        class FakePq:
            def rename_batch(self, batch, data):
                calls.append(("rename", batch, data))
                if batch == "1234567890-deadbeef":
                    raise ValueError("comparison set not found")
                return {"batch": batch, "batch_name": data["name"], "jobs": [batch]}

            def delete_batch(self, batch):
                calls.append(("delete", batch))
                return {"batch": batch, "deleted": [batch]}

        from types import SimpleNamespace
        with mock.patch.object(ApiHandler, "pq", FakePq(), create=True), \
                mock.patch.object(ApiHandler, "manager", SimpleNamespace(settings={}), create=True):
            server = ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                def call(method, path, body=None):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request(method, path, body=json.dumps(body) if body is not None else None,
                                 headers={"Content-Type": "application/json"})
                    response = conn.getresponse()
                    result = response.status, json.loads(response.read())
                    conn.close()
                    return result

                self.assertEqual(call("PUT", "/api/pq/batches/1700000000-abcdef12", {"name": "Set"}),
                                 (200, {"batch": "1700000000-abcdef12", "batch_name": "Set",
                                        "jobs": ["1700000000-abcdef12"]}))
                self.assertEqual(call("PUT", "/api/pq/batches/1234567890-deadbeef", {"name": "x"}),
                                 (400, {"error": "comparison set not found"}))
                self.assertEqual(call("DELETE", "/api/pq/batches/1700000000-abcdef12"),
                                 (200, {"batch": "1700000000-abcdef12", "deleted": ["1700000000-abcdef12"]}))
                self.assertEqual(call("PUT", "/api/pq/other", {})[0], 404)
            finally:
                server.shutdown()
                server.server_close()
        self.assertEqual([c[0] for c in calls], ["rename", "rename", "delete"])

if __name__ == "__main__":
    unittest.main()
