"""Pins the copied code (media_key <- MediaJobs.request, audio_key <- MonitorManager.audio_levels) to the originals.

Two layers: (1) behaviour: the real legacy methods are run (with the subprocess stubbed) and must produce the same key
as the copies; (2) source digests: if the baseline originals ever change, the copies must be reviewed again."""
from __future__ import annotations

import hashlib
import inspect
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from streamscope.media_jobs import MediaJobs
from streamscope.monitor import MonitorManager

from media_batch import adapters
from media_batch.adapters import audio_key, media_key

# sha256 of inspect.getsource(...) in the baseline (BASELINE in prepare-context.sh). A mismatch means the originals changed: re-check the copies.
# Cycle 24 re-review: MediaJobs.request (miss-safe cached read, cache_job run_job parameter; identity derivation unchanged),
# MediaJobs.status (read, not check-then-read), MonitorManager.audio_levels (miss-safe read, atomic write, provenance; key unchanged).
BASELINE_DIGESTS = {
    MediaJobs.request: "c42a1e93f1809f6268233b5265b2f2f4dd38f4580f06303b5f4e4fb7de72ce08",
    MediaJobs.status: "3439a117e1dd08f2c460393d9c826a09f3a39857090cb9abacd072c7d98354a4",
    MediaJobs.artifact: "65c1eb4ec47f6e58de1d7d9559288795717691b8ff3d31f4f9770b2bfc721a09",
    MonitorManager.audio_levels: "6dcac5048b0c3e6dfdf108c3d498e6f0ae8482b5b7c356a443169ae3360ee01c",
    # cycle 21 W2: PQ references/outputs are media too (Files supplies settings["pq_dir"] and cache_dir)
    MonitorManager.resolve_media: "09af9404fb529de69173a9a4ca5620c5194da4e49f99e704a8068026e42bad43",
}


class Duck:
    """Duck-typed MonitorManager for audio_levels(start=False): it only reads these attributes."""
    audio_levels = MonitorManager.audio_levels
    resolve_media = MonitorManager.resolve_media

    def __init__(self, root: Path, cache: Path) -> None:
        self.media_roots, self.cache_dir = [root.resolve()], cache
        self.lock, self.audio_jobs = threading.Lock(), {}


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-id-")).resolve()
        self.a, self.b = self.tmp / "a.ts", self.tmp / "b.ts"
        self.a.write_bytes(b"a" * 1000)
        self.b.write_bytes(b"b" * 2000)
        self.cache = self.tmp / "cache"
        self.cache.mkdir()

    def legacy_request(self, task, params):
        """The real MediaJobs.request with run_job stubbed; returns the key it derived."""
        done = threading.Event()

        def stub(*args, **kwargs):
            done.wait(5)
            return {"stub": True}
        with mock.patch("streamscope.media_jobs.run_job", stub):
            jobs = MediaJobs(self.cache)
            key = jobs.request(task, params)["key"]
            done.set()
            end = time.time() + 5
            while jobs.jobs[key]["status"] in ("queued", "running") and time.time() < end:
                time.sleep(0.01)
        return key

    def test_align_key_matches_legacy_with_version_1(self):
        params = {"a": str(self.a), "b": str(self.b), "as": 0, "bs": 0, "search_s": 60.0, "cache_dir": str(self.cache)}
        legacy = self.legacy_request("align", params)
        with mock.patch.object(adapters, "KEY_VERSION", 1):
            self.assertEqual(media_key("align", params), legacy)

    def test_captions_key_matches_legacy_with_version_1(self):
        params = {"path": str(self.a), "cache_dir": str(self.cache)}
        legacy = self.legacy_request("captions", params)
        with mock.patch.object(adapters, "KEY_VERSION", 1):
            self.assertEqual(media_key("captions", params), legacy)

    def test_service_key_uses_version_2_and_differs_from_legacy(self):
        params = {"path": str(self.a), "cache_dir": str(self.cache)}
        legacy = self.legacy_request("captions", params)
        self.assertNotEqual(media_key("captions", params), legacy)
        self.assertEqual(adapters.KEY_VERSION, 2)

    def test_key_follows_file_revision_params_and_task(self):
        params = {"path": str(self.a), "cache_dir": str(self.cache)}
        k1 = media_key("captions", params)
        self.assertEqual(k1, media_key("captions", dict(params)))
        self.a.write_bytes(b"changed")
        self.assertNotEqual(k1, media_key("captions", params))
        self.assertNotEqual(media_key("captions", {**params, "cache_dir": "/elsewhere"}), media_key("captions", params))
        with self.assertRaises(ValueError):
            media_key("audio", params)
        with self.assertRaises(OSError):
            media_key("captions", {"path": str(self.tmp / "missing"), "cache_dir": "x"})

    def test_audio_key_matches_legacy(self):
        duck = Duck(self.tmp, self.cache)
        legacy = duck.audio_levels(str(self.a))
        self.assertEqual(legacy["status"], "missing")
        self.assertEqual(audio_key(self.a), legacy["key"])
        self.a.write_bytes(b"changed again")
        self.assertEqual(audio_key(self.a), duck.audio_levels(str(self.a))["key"])
        self.assertEqual(len(audio_key(self.a)), 40)

    def test_align_validation_copy_is_still_the_monolith_rule(self):
        """Service.align copies the /api/media/align branch of ApiHandler.do_POST (cycle 21 W1 fields): the lines must still be there."""
        from streamscope.app import ApiHandler
        original = inspect.getsource(ApiHandler.do_POST)
        mine = inspect.getsource(adapters.Service.align)
        for line in ('raise ValueError("allow_rate_conversion must be true or false")',
                     'raise ValueError("anchors must be a list of up to 50 {a_frame, b_frame} picture numbers")',
                     '"method": "framealign-v2"', "len(anchors) > 50", 'type(convert) is not bool',
                     'raise ValueError("Alignment search must be between 1 and 120 seconds")'):
            self.assertIn(line, original)
            self.assertIn(line, mine)

    def test_pq_files_resolve_like_the_monolith(self):
        pq = self.tmp / "pq"
        (pq / "references").mkdir(parents=True)
        (pq / "references" / "m.mov").write_bytes(b"x")
        (pq / "references" / "notes.txt").write_bytes(b"x")
        files = adapters.Files([str(self.tmp / "captures")], pq, self.cache)
        self.assertEqual(files.resolve_media(str(pq / "references" / "m.mov")), (pq / "references" / "m.mov").resolve())
        for bad in (pq / "references" / "notes.txt", self.tmp / "a.ts"):
            with self.assertRaisesRegex(ValueError, "path is outside the configured media directories"):
                files.resolve_media(str(bad))

    def test_originals_are_unchanged_in_the_baseline(self):
        for func, digest in BASELINE_DIGESTS.items():
            got = hashlib.sha256(inspect.getsource(func).encode()).hexdigest()
            self.assertEqual(got, digest, f"{func.__qualname__} changed in the installed streamscope; review the copy")


if __name__ == "__main__":
    unittest.main()
