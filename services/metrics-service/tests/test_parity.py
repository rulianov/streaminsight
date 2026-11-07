"""The history endpoints on PostgreSQL (P) against the baseline code on SQLite (R) for the same rows: status, Content-Type and body bytes
must be identical (design 1.4, gates G4-G6, G17 in miniature). Needs MS_TEST_DB_URL."""
from __future__ import annotations

import json
import random
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from .helpers import PG_URL, load, make_legacy, ops_from_sqlite, scratch_store
from .parity import FakeWorker, Pair, Workers

SECONDS = 3 * 3600


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Parity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="ms-parity-"))
        cls.base = float(int(time.time()) - SECONDS - 5)
        cls.meta = make_legacy(cls.tmp / "legacy.db", cls.base, SECONDS)
        cls.store = scratch_store()
        load(cls.store, ops_from_sqlite(cls.tmp / "legacy.db"))
        cls.workers = Workers()
        cls.pair = Pair(cls.tmp / "legacy.db", cls.store, cls.workers)
        cls.end = cls.base + SECONDS

    @classmethod
    def tearDownClass(cls) -> None:
        cls.pair.close()
        cls.store.close_pool()
        cls.store.drop_schema()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def same(self, path: str, method: str = "GET") -> tuple[int, bytes]:
        r, p = self.pair.compare(path, method)
        self.assertEqual(r[0], p[0], path)
        self.assertEqual(r[1], p[1], path)
        self.assertEqual(r[2], p[2], path)
        return p[0], p[2]

    # ------------------------------------------------------------------ /series
    def test_series_windows_and_buckets(self):
        rng = random.Random(1)
        n = 0
        for sid in self.meta["ids"]:
            for window in (300, 900, 3600, 3 * 3600 - 30):
                for _ in range(3):
                    until = self.end - rng.randrange(0, SECONDS - window)
                    status, body = self.same(f"/api/streams/{sid}/series?since={until - window}&until={until}")
                    self.assertEqual(status, 200)
                    self.assertGreater(len(json.loads(body)["rows"]), 0)
                    n += 1
        self.assertGreater(n, 30)

    def test_series_default_and_seconds_forms(self):
        self.same(f"/api/streams/A/series?seconds=900&until={self.end}")
        self.same(f"/api/streams/A/series?until={self.end}")
        self.same(f"/api/streams/A/series?since={self.base}&until={self.end}")

    def test_series_unknown_stream_and_empty_window(self):
        status, body = self.same("/api/streams/NOPE/series?since=1&until=2")
        self.assertEqual(json.loads(body)["rows"], [])
        self.same(f"/api/streams/A/series?since={self.end + 100}&until={self.end + 200}")

    # ------------------------------------------------------------------ /bitrates (stored branch)
    def test_bitrates_stored_branch(self):
        rng = random.Random(2)
        for sid in self.meta["ids"]:
            for window in (600, 1800, 3600, 7200):
                until = self.end - rng.randrange(0, SECONDS - window)
                status, body = self.same(f"/api/streams/{sid}/bitrates?since={until - window}&until={until}")
                self.assertEqual(status, 200)
                doc = json.loads(body)
                self.assertGreater(len(doc["samples"]), 0)
                self.assertGreaterEqual(doc["resolution_s"], 60)

    def test_bitrates_names_and_other_pids_with_a_worker_but_stored_window(self):
        self.workers.items["A"] = FakeWorker({"resolution_s": 1, "samples": [], "names": {}, "other_pids": []}, {0: "PAT", 256: "Video", 257: "Audio"})
        try:
            status, body = self.same(f"/api/streams/A/bitrates?since={self.end - 7200}&until={self.end - 3700}")
            doc = json.loads(body)
            self.assertEqual(set(doc["names"]), {"0", "256", "257", "-1"})
            self.assertTrue(doc["other_pids"])
        finally:
            self.workers.items.clear()

    # ------------------------------------------------------------------ /bitrates (live branch)
    def test_bitrates_live_branch_with_stored_fill(self):
        t = self.end
        samples = [{"t": t - 30 + i, "ts": 1_000_000 + i, "pids": {256: 900_000, 257: 100_000 + i}} for i in range(31)]
        live = {"resolution_s": 1, "samples": samples, "names": {0: "PAT", 256: "Video", 257: "Audio"}, "other_pids": []}
        self.workers.items["B"] = FakeWorker(live, {0: "PAT", 256: "Video", 257: "Audio"})
        try:
            for window in (60, 120, 600):
                status, body = self.same(f"/api/streams/B/bitrates?since={t - window}&until={t}")
                doc = json.loads(body)
                self.assertEqual(doc["resolution_s"], 1)
                self.assertGreater(doc["stored_samples"], 0 if window > 40 else -1)
        finally:
            self.workers.items.clear()

    def test_bitrates_stored_fill_at_the_junction_has_integer_t_like_legacy(self):
        """D2 (cycle 9 cluster test, 06-receiver-restart): after a receiver restart the live history starts mid-window; the stored fill before it
        must carry the legacy `CAST(ts/1 AS INTEGER)*1` t (an int, no fraction) and the live samples their millisecond t, byte for byte."""
        rng = random.Random(9)
        for k in range(12):
            until = self.end - 100 - rng.randrange(0, 1500)       # inside the live window (since >= now - 3600)
            head = until - 20 - rng.random() * 30                           # the restart: live history starts here, fractional like round(t, 3)
            head = round(head, 3)
            samples = [{"t": round(head + i * 1.0004, 3), "ts": 1_000_000 + i, "pids": {256: 900_000, 257: 100_000 + i}} for i in range(int(until - head) + 1)]
            live = {"resolution_s": 1, "samples": samples, "names": {0: "PAT", 256: "Video", 257: "Audio"}, "other_pids": []}
            self.workers.items["B"] = FakeWorker(live, {0: "PAT", 256: "Video", 257: "Audio"})
            try:
                status, body = self.same(f"/api/streams/B/bitrates?since={until - 1800}&until={until}")
                doc = json.loads(body)
            finally:
                self.workers.items.clear()
            stored = [x for x in doc["samples"] if x.get("stored")]
            self.assertGreater(len(stored), 100)
            self.assertTrue(all(isinstance(x["t"], int) for x in stored), k)
            self.assertIn(b'"t":%d,"ts"' % stored[0]["t"], body)

    # ------------------------------------------------------------------ /srt
    def test_srt_without_a_worker_is_the_legacy_error(self):
        status, body = self.same(f"/api/streams/SRT1/srt?since={self.end - 900}&until={self.end}")
        self.assertEqual((status, json.loads(body)), (400, {"error": "input is not running"}))

    def test_srt_windows_with_a_worker(self):
        live = {"available": True, "connected": True, "rtt_ms": 12.5, "tool": "srt-live-transmit", "protocol": "SRT"}
        self.workers.items["SRT1"] = FakeWorker({}, {}, live)
        rng = random.Random(3)
        try:
            for window in (900, 3600, 3 * 3600 - 60):
                until = self.end - rng.randrange(0, SECONDS - window)
                status, body = self.same(f"/api/streams/SRT1/srt?since={until - window}&until={until}")
                doc = json.loads(body)
                self.assertEqual(status, 200)
                self.assertGreater(len(doc["history"]), 0)
                self.assertEqual(list(doc)[-5:], ["history", "since", "until", "resolution_s", "window"])
            self.same(f"/api/streams/SRT1/srt?seconds=600&until={self.end}")
        finally:
            self.workers.items.clear()

    def test_srt_not_an_srt_input(self):
        self.workers.items["A"] = FakeWorker({}, {}, ValueError("this input is not an SRT or RIST input"))
        try:
            status, body = self.same(f"/api/streams/A/srt?since={self.end - 900}&until={self.end}")
            self.assertEqual((status, json.loads(body)["error"]), (400, "this input is not an SRT or RIST input"))
        finally:
            self.workers.items.clear()

    # ------------------------------------------------------------------ /api/metrics
    def test_api_metrics_variants(self):
        mid = self.base + 5000
        for q in ("", "?limit=5", "?limit=1", "?limit=0", "?limit=-1&stream_id=NOPE", "?stream_id=A", "?stream_id=A&limit=3", f"?stream_id=B&since={mid}&limit=7",
                  f"?since={mid}&limit=11", "?limit=5000", "?limit=999999&stream_id=A", "?stream_id=", f"?since={self.end + 10}", "?since=0&limit=2"):
            status, body = self.same("/api/metrics" + q)
            self.assertEqual(status, 200, q)
        status, body = self.same("/api/metrics?stream_id=A&limit=2")
        rows = json.loads(body)
        self.assertEqual(len(rows), 2)
        self.assertEqual(list(rows[0])[:3], ["ts", "stream_id", "bitrate_bps"])
        self.assertGreater(rows[0]["ts"], rows[1]["ts"])

    def test_api_metrics_unlimited_negative_limit(self):
        status, body = self.same("/api/metrics?stream_id=A&limit=-1")
        self.assertGreater(len(json.loads(body)), 5000)

    # ------------------------------------------------------------------ errors, HEAD
    def test_error_texts_and_statuses(self):
        for path in ("/api/streams/A/series?since=10&until=5", "/api/streams/A/series?seconds=abc", f"/api/streams/A/series?since=1&until={86400 * 31}",
                     "/api/streams/A/series?since=nan&until=5", "/api/streams/A/bitrates?since=-5&until=5", "/api/streams/A/srt?until=x",
                     "/api/metrics?limit=abc", "/api/metrics?since=abc", "/api/streams/A/unknown", "/nope"):
            r, p = self.pair.compare(path)
            self.assertEqual(r[0], p[0], path)
            if r[0] == 400:
                self.assertEqual(r[2], p[2], path)

    def test_head_equals_get_headers(self):
        r, p = self.pair.compare(f"/api/streams/A/series?since={self.end - 600}&until={self.end}", "HEAD")
        self.assertEqual((r[0], r[1], r[2]), (p[0], p[1], p[2]))


if __name__ == "__main__":
    unittest.main()
