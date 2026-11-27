"""Cycle 26 tests with real FFmpeg (docs/design/cycle26-pq-mpts.md section 12): probe, jobs, parity with SPTS, PID mapping
of byte slices, deep probe, reports and old documents. Fixtures come from make_mpts.py (about 20 s to build).

Run: PYTHONPATH=src python -m pytest tests/cycle26
"""
from __future__ import annotations

import csv
import io
import json
import shutil
import struct
import sys
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from streamscope import media, mpts, pq, pq_jobs, pq_report
from streamscope.pq_jobs import PqJobs

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_mpts  # noqa: E402


def has_tools() -> bool:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return False
    filters = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return " libvmaf " in filters and "libx264" in encoders


def png_size(data: bytes) -> tuple[int, int]:
    return struct.unpack(">II", data[16:24])


@unittest.skipUnless(has_tools(), "FFmpeg with libvmaf and libx264 is required (make_mpts.py builds the fixtures)")
class MptsMedia(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name).resolve()
        cls.fx = root / "pq"
        cls.fx.mkdir()
        make_mpts.main_for(cls.fx)
        cls.cache = root / "cache"
        cls.cache.mkdir()
        cls.same, cls.ref, cls.enc = cls.fx / "same.ts", cls.fx / "ref.ts", cls.fx / "enc.ts"
        cls.reordered, cls.cut = cls.fx / "reordered.ts", cls.fx / "cut.ts"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def jobs(self) -> PqJobs:
        jobs = PqJobs(self.cache, {"PQ": self.fx}, 4)
        self.addCleanup(jobs.stop)
        return jobs

    def wait(self, jobs: PqJobs, job_id: str) -> dict:
        deadline = time.time() + 600
        while jobs.get(job_id)["status"] in ("queued", "running") and time.time() < deadline:
            time.sleep(.5)
        job = jobs.get(job_id)
        self.assertEqual(job["status"], "complete", job.get("error"))
        return job

    # ---------------------------------------------------------------- T1 discovery
    def test_probe_lists_services_names_and_pids(self):
        info = pq_jobs.probe(self.same)
        self.assertEqual((info["mpts"], info["probe"], info["format"]), (True, "default", "mpegts"))
        self.assertEqual([(p["service_id"], p["name"], p["pmt_pid"], p["pcr_pid"]) for p in info["programs"]],
                         [(101, "Ref", 4096, 257), (202, "Enc", 4097, 513), (303, "Radio", 4098, 769)])
        self.assertEqual([[v["pid"] for v in p["video"]] for p in info["programs"]], [[257], [513], []])
        self.assertEqual([[a["pid"] for a in p["audio"]] for p in info["programs"]], [[258], [514], [769]])
        self.assertEqual([(s["pid"], s["program"], s["width"]) for s in info["streams"]], [(257, 101, 1280), (513, 202, 960)])
        self.assertEqual(len(info["audio"]), 3)

    # ---------------------------------------------------------------- T2 SPTS unchanged
    def test_spts_probe_keeps_old_keys_and_commands(self):
        old = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=format_name,duration:stream=index,codec_type,codec_name,profile,width,height,sample_aspect_ratio,"
             "pix_fmt,field_order,r_frame_rate,avg_frame_rate,color_range,color_space,color_transfer,color_primaries,"
             "bits_per_raw_sample:stream_disposition=attached_pic", "-of", "json", str(self.ref)],
            capture_output=True, text=True, check=True).stdout
        old_stream = json.loads(old)["streams"][0]
        calls = []
        real = subprocess.run
        with mock.patch("subprocess.run", side_effect=lambda cmd, *a, **k: calls.append(list(cmd)) or real(cmd, *a, **k)):
            info = pq_jobs.probe(self.ref)
        self.assertFalse(any("-probesize" in c for c in calls))
        self.assertEqual(len(calls), 1)
        stream = info["streams"][0]
        self.assertEqual((stream["index"], stream["codec"], stream["width"], stream["height"]),
                         (old_stream["index"], old_stream["codec_name"], old_stream["width"], old_stream["height"]))
        self.assertFalse(info["mpts"])
        side = self.jobs()._side({"path": str(self.ref)}, "reference")
        self.assertEqual(set(side), {"path", "name", "stream", "scan"})  # no selection key

    def test_spts_decoders_keep_index_mapping(self):
        commands = []
        real = subprocess.Popen

        def spy(cmd, *a, **k):
            commands.append(list(cmd))
            return real(cmd, *a, **k)

        real_run = subprocess.run
        with mock.patch("subprocess.Popen", side_effect=spy), \
                mock.patch("subprocess.run", side_effect=lambda cmd, *a, **k: commands.append(list(cmd)) or real_run(cmd, *a, **k)):
            result = pq.run({"model": "hd", "threads": 2, "work_dir": str(self.cache), "max_duration_s": 5,
                             "reference": {"path": str(self.ref), "stream": 0},
                             "output": {"path": str(self.enc), "stream": 0}}, lambda v: None)
        maps = [c[c.index("-map") + 1] for c in commands if "-map" in c]
        self.assertTrue(maps and set(maps) == {"0:0"}, maps)
        self.assertFalse(any("-probesize" in c or any(str(x).startswith("i:") for x in c) for c in commands))
        self.assertNotIn("selection", result["reference"])
        self.assertNotIn("program_bitrate_kbps", result["output"])

    # ---------------------------------------------------------------- T3 through the job API
    def test_submit_resolves_services_and_refuses_ambiguity(self):
        jobs = self.jobs()
        with self.assertRaisesRegex(ValueError, "same.ts carries 2 services with video: 101 \"Ref\".*choose the reference service"):
            jobs.submit({"reference": {"path": str(self.same)}, "outputs": [{"path": str(self.enc)}]})
        with self.assertRaisesRegex(ValueError, "choose the output service or video PID"):
            jobs.submit({"reference": {"path": str(self.ref)}, "outputs": [{"path": str(self.same)}]})
        with self.assertRaisesRegex(ValueError, "enc.ts is not an MPEG transport stream|enc.ts has no service 9"):
            jobs.submit({"reference": {"path": str(self.ref)}, "outputs": [{"path": str(self.enc), "program": 9}]})
        with self.assertRaisesRegex(ValueError, "service 303 \"Radio\" in same.ts has no video stream"):
            jobs.submit({"reference": {"path": str(self.same), "program": 303}, "outputs": [{"path": str(self.enc)}]})

    # ---------------------------------------------------------------- T4 + T5 + T8 same-file job, parity, reports
    def test_same_file_job_matches_the_spts_pair_and_reports(self):
        jobs = self.jobs()
        created = jobs.submit({"reference": {"path": str(self.same), "program": 101},
                               "outputs": [{"path": str(self.same), "program": 202, "audio_pid": 514,
                                            "meta": {"title": "Enc service"}},
                                           {"path": str(self.same), "video_pid": 257}],
                               "model": "hd", "max_duration_s": 8})
        mpts_job, identity = created
        self.assertEqual(mpts_job["reference"]["selection"]["service_id"], 101)
        self.assertEqual((mpts_job["output"]["selection"]["service_id"], mpts_job["output"]["selection"]["audio_pid"]), (202, 514))
        spts = jobs.submit({"reference": {"path": str(self.ref)}, "outputs": [{"path": str(self.enc)}],
                            "model": "hd", "max_duration_s": 8})[0]
        done = {j["id"]: self.wait(jobs, j["id"]) for j in (mpts_job, identity, spts)}
        a, b, c = (done[j["id"]] for j in (mpts_job, identity, spts))
        self.assertEqual(a["summary"]["service"], 'service 202 "Enc"')
        self.assertNotIn("service", c["summary"])
        result = a["result"]
        self.assertEqual((result["reference"]["selection"]["service_id"], result["output"]["selection"]["service_id"]), (101, 202))
        self.assertTrue(40 < result["summary"]["vmaf"]["mean"] < 99)
        file_kbps = self.same.stat().st_size * 8 / result["output"]["duration"] / 1000
        self.assertTrue(0 < result["output"]["program_bitrate_kbps"] < file_kbps / 2)
        self.assertLess(result["output"]["video_bitrate_kbps"], result["output"]["program_bitrate_kbps"])
        # T5: the same pictures as the SPTS remuxes of the two services
        old = c["result"]
        self.assertEqual(result["compare"]["frames"], old["compare"]["frames"])
        for metric in ("vmaf", "psnr_y", "ssim"):
            np.testing.assert_allclose(result["frames"][metric], old["frames"][metric], atol=1e-4)
        self.assertEqual(result["alignment"]["offset_s"], old["alignment"]["offset_s"])
        # the same stream on both sides is allowed and near perfect
        self.assertGreater(b["result"]["summary"]["vmaf"]["mean"], 97)
        # T8: csv names, report model
        self.assertEqual(jobs.csv(a["id"])[0], "vmaf-Enc-service-s202-vs-same-s101.csv")
        self.assertEqual(jobs.csv(b["id"])[0], "vmaf-same-s101-vs-same-s101.csv")
        entries = [(done[a["id"]], done[a["id"]]["result"]), (done[b["id"]], done[b["id"]]["result"])]
        model = pq_report.build_model([({k: v for k, v in d.items() if k != "result"}, r) for d, r in entries],
                                      size_lookup=lambda path: self.same.stat().st_size)
        names = [j["name"] for j in model["jobs"]]
        self.assertEqual(len(set(names)), 2, names)
        self.assertIn('service 202 "Enc"', names[0])
        self.assertIn('service 101 "Ref"', model["jobs"][0]["reference"]["name"])
        self.assertEqual(len(model["groups"]), 1)
        self.assertAlmostEqual(model["jobs"][0]["bitrate_kbps"], result["output"]["program_bitrate_kbps"])
        table = pq_report.metadata_table(model, ["format"])
        self.assertEqual([r["side"] for r in table.rows], ["Reference", "Encode 1", "Encode 2"])
        self.assertIn('service 202 "Enc"', table.rows[1]["format"])
        self.assertIn("video PID 513 (0x0201)", table.rows[1]["format"])

    # ---------------------------------------------------------------- T6 PID mapping of byte slices
    def test_slices_map_by_pid_not_by_stream_number(self):
        info = pq_jobs.probe(self.same)
        video = next(s for s in info["streams"] if s["pid"] == 513)
        index = media.frame_index(self.same, video["index"], self.cache)
        self.assertEqual(index["stream"]["pid"], 513)
        # reordered.ts lacks the PMT of service 101, so FFmpeg numbers 0x201 as stream 0 there (2 in same.ts)
        data, _ = media.extract_frame(self.reordered, index, 3, "png", cache_dir=None)
        self.assertEqual(png_size(data), (960, 540))
        metrics = media.compare_metrics(self.reordered, index, 3, self.same, index, 3)
        self.assertIn("psnr", metrics)

    def test_frame_folders_of_ts_carry_the_pid_token(self):
        info = pq_jobs.probe(self.same)
        index = media.frame_index(self.same, info["streams"][1]["index"], self.cache)
        folder = media._frame_cache_dir(self.cache, self.same, index, "png", "off", "auto")
        other = media._file_key(self.same, index["stream"]["index"],
                                media.KEY_INDEX_VERSION if index.get("version") == media.INDEX_VERSION else index.get("version"),
                                media._decoder_revision(), "png", "off", "auto")
        self.assertNotEqual(folder.name, other)

    # ---------------------------------------------------------------- T7 deep probe
    def test_deep_probe_of_a_mid_gop_capture(self):
        info = pq_jobs.probe(self.cut)
        self.assertEqual(info["probe"], "deep")
        self.assertEqual([s["width"] for s in info["streams"]], [1920] * 6)
        self.assertEqual(len(info["programs"]), 6)
        media_info = media.probe(self.cut)
        self.assertEqual(len([s for s in media_info["streams"] if s["type"] == "video" and s["width"]]), 6)
        with self.assertRaisesRegex(ValueError, "carries 6 services with video"):
            self.jobs().submit({"reference": {"path": str(self.cut)}, "outputs": [{"path": str(self.cut), "program": 4}]})
        side = self.jobs()._side({"path": str(self.cut), "program": 4}, "output")
        self.assertEqual(side["selection"]["video_pid"], 259)

    # ---------------------------------------------------------------- T10 old documents
    def test_old_job_documents_and_results_report_unchanged(self):
        doc = {"id": "1-a", "reference": {"path": str(self.ref), "name": "ref.ts", "stream": 0, "scan": "auto"},
               "output": {"path": str(self.enc), "name": "enc.ts", "stream": 0, "scan": "auto"}, "model": "hd"}
        result = {"reference": {"path": str(self.ref), "name": "ref.ts", "index": 0, "duration": 12.0},
                  "output": {"path": str(self.enc), "name": "enc.ts", "index": 0, "duration": 12.0},
                  "summary": {}, "frames": {"output_frame": [0, 1]}}
        model = pq_report.build_model([(doc, result)], size_lookup=lambda p: 1_500_000)
        self.assertEqual((model["jobs"][0]["name"], model["jobs"][0]["reference"]["name"]), ("enc", "ref"))
        self.assertAlmostEqual(model["jobs"][0]["bitrate_kbps"], 1_500_000 * 8 / 12 / 1000)
        self.assertEqual(pq_jobs.csv_name(doc), "vmaf-enc-vs-ref.csv")


if __name__ == "__main__":
    unittest.main()
