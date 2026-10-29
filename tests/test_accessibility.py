import unittest
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from streamscope.alignment import frame_rate, match_sequences


class AlignmentTests(unittest.TestCase):
    def test_interlaced_field_rate_is_not_picture_rate(self):
        self.assertAlmostEqual(frame_rate({"t": [i * 1001 / 30000 for i in range(90)], "stream": {"fps": 60000 / 1001}}), 30000 / 1001)

    def test_known_shift_survives_brightness_and_encoding_noise(self):
        rng = np.random.default_rng(42)
        source = rng.integers(10, 220, (240, 64), dtype=np.uint8)
        other = np.vstack((rng.integers(10, 220, (17, 64)), source)).astype(np.float32)
        other = np.clip(other + rng.normal(3, 1, other.shape), 0, 255).astype(np.uint8)
        result = match_sequences(source, other, 50, 25)
        self.assertTrue(result["reliable"], result)
        self.assertEqual(result["offset_frames"], 17)

    def test_static_and_unrelated_content_are_not_applied(self):
        static = np.tile(np.arange(64, dtype=np.uint8), (240, 1))
        self.assertFalse(match_sequences(static, static, 30, 25)["reliable"])
        rng = np.random.default_rng(8)
        self.assertFalse(match_sequences(rng.integers(0, 255, (240, 64), dtype=np.uint8), rng.integers(0, 255, (240, 64), dtype=np.uint8), 30, 25)["reliable"])


class CaptionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ccextractor"), "caption tools not installed")
    def test_real_transport_608_708_detection_and_timed_text_export(self):
        from streamscope.captions import analyze
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.h264"
            subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=352x288:rate=25", "-t", "4", "-c:v", "libx264", "-g", "25", "-bf", "0", "-x264-params", "aud=1:repeat-headers=1", "-f", "h264", str(source)], check=True, capture_output=True)
            raw, result, last = source.read_bytes(), bytearray(), 0
            words = {2: "9420", 3: "9420", 4: "94ae", 5: "94ae", 6: "c8e9", 7: "942f", 8: "942f", 60: "942c", 61: "942c"}
            def dtvcc(sequence, commands):
                block = bytes([0x20 | len(commands)]) + commands
                if len(block) % 2 == 0: block += b"\x00"
                packet = bytes([0xff, sequence << 6 | (len(block) + 1) // 2, block[0]])
                return packet + b"".join(bytes([0xfe, block[i], block[i + 1]]) for i in range(1, len(block), 2))
            def escape(payload):
                escaped, zeros = bytearray(), 0
                for value in payload:
                    if zeros >= 2 and value <= 3: escaped.append(3); zeros = 0
                    escaped.append(value); zeros = zeros + 1 if value == 0 else 0
                return bytes(escaped)
            for number, match in enumerate(re.finditer(bytes.fromhex("0000000109"), raw)):
                position = match.start()
                result.extend(raw[last:position])
                triplets = bytes.fromhex("fc" + words.get(number, "8080"))
                if number == 10: triplets += dtvcc(0, bytes.fromhex("98200000021f008048498901"))
                if number == 70: triplets += dtvcc(1, bytes.fromhex("8a01"))
                payload = bytes.fromhex("b500314741393403") + bytes([0x40 | len(triplets) // 3, 0xff]) + triplets + b"\xff"
                result.extend(bytes.fromhex("0000000106") + escape(bytes([4, len(payload)]) + payload + b"\x80"))
                last = position
            result.extend(raw[last:])
            injected = root / "captions.h264"; injected.write_bytes(result)
            transport = root / "captions.ts"
            subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-r", "25", "-i", str(injected), "-c:v", "copy", "-f", "mpegts", str(transport)], check=True, capture_output=True)
            report = analyze({"path": str(transport), "output_dir": str(root / "exports")}, lambda _: None)
            self.assertTrue(report["inventory"][0]["transport"]["cea608_in_a53_container"])
            self.assertTrue(report["inventory"][0]["transport"]["native_cea708"])
            self.assertTrue(any("Hi" in cue["text"] for track in report["tracks"] for cue in track["cues"]))
            self.assertTrue(any("HI" in cue["text"] for track in report["tracks"] for cue in track["cues"]))
            self.assertTrue(any(item["file"].endswith(".vtt") for item in report["artifacts"]))
            self.assertEqual(report["warnings"], [])

    def test_608_compatibility_and_native_708_are_distinct(self):
        from streamscope.captions import CaptionScanner
        scanner = CaptionScanner()
        scanner.feed(b"GA94\x03\x41\xff\xfc\xc1\xc2\xff")
        self.assertTrue(scanner.report()["cea608_in_a53_container"])
        self.assertFalse(scanner.report()["native_cea708"])
        scanner.feed(b"GA94\x03\x42\xff\xff\x02\x22\xfe\x41\x42\xff")
        self.assertTrue(scanner.report()["native_cea708"])
        self.assertEqual(scanner.report()["cea708_services"], {1: 1})

    def test_cue_timing_and_overlap_analysis(self):
        from streamscope.captions import cue_report
        result = cue_report("1\n00:00:01,000 --> 00:00:03,000\nHello\n\n2\n00:00:02,000 --> 00:00:04,000\nWorld\n")
        self.assertEqual((result["cue_count"], result["overlaps"], result["first_s"], result["last_s"]), (2, 1, 1, 4))

    def test_webvtt_preserves_text_punctuation(self):
        from streamscope.captions import webvtt
        result = webvtt("1\n00:00:01,000 --> 00:00:02,000\nHello, world\n")
        self.assertIn("00:00:01.000 --> 00:00:02.000", result)
        self.assertIn("Hello, world", result)

    def test_dvb_and_teletext_signaling_and_segments(self):
        from streamscope.psi import decode_descriptors
        from streamscope.captions import subtitle_segments
        descriptor = decode_descriptors(bytes.fromhex("5908656e672000010002"))[0]["subtitles"][0]
        self.assertEqual((descriptor["language"], descriptor["composition_page_id"], descriptor["ancillary_page_id"], descriptor["hearing_impaired"]), ("eng", 1, 2, True))
        page = decode_descriptors(bytes.fromhex("5605656e672d88"))[0]["pages"][0]
        self.assertEqual((page["page"], page["hearing_impaired"]), ("588", True))
        segments = subtitle_segments(bytes.fromhex("20000f100001000200040f8000010000"), "dvb_subtitle")
        self.assertEqual(segments["counts"], {"page_composition": 1, "end_of_display": 1})
        self.assertEqual(segments["page_ids"], [1])


class MediaJobSafetyTests(unittest.TestCase):
    def test_old_frame_index_is_not_reused(self):
        from unittest.mock import patch
        from streamscope import media
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.ts"; source.write_bytes(b"fixture")
            (root / "index").mkdir()
            old = root / "index" / (media._file_key(source, 0, "v5-decoded") + ".json")
            old.write_text(json.dumps({"version": 5, "count": 5360}))
            with patch("streamscope.media.run_job", return_value={"version": 6, "count": 5366}) as build:
                result = media.frame_index(source, 0, root)
            self.assertEqual(result["count"], 5366)
            build.assert_called_once()

    def test_playback_profiles_have_distinct_caches(self):
        from unittest.mock import patch
        from streamscope.media import ProxyManager
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.ts"; source.write_bytes(b"fixture")
            proxies = ProxyManager(root / "cache")
            with patch("streamscope.media.threading.Thread"):
                keys = [proxies.request(source, 0, width=width)["key"] for width in (0, 960, 1280)]
            self.assertEqual(len(set(keys)), 3)
            with self.assertRaises(ValueError): proxies.request(source, 0, width=640)

    def test_exports_are_restricted_to_reported_artifacts(self):
        from streamscope.media_jobs import MediaJobs
        with tempfile.TemporaryDirectory() as directory:
            jobs = MediaJobs(Path(directory))
            key = "a" * 64
            (jobs.root / (key + ".json")).write_text(json.dumps({"artifacts": [{"file": "captions.zip"}]}))
            self.assertEqual(jobs.artifact(key, "captions.zip").name, "captions.zip")
            with self.assertRaises(ValueError): jobs.artifact(key, "../secret")
            with self.assertRaises(ValueError): jobs.artifact(key, "other.zip")
            with self.assertRaises(ValueError): jobs.status("not-a-key")