"""G3 locally: the registry in MIRROR mode against the unmodified baseline handler. Every request runs on the registry (forwarding to a
legacy stand-in whose config.json the follower mirrors) and on an identical, separate legacy ("direct") from the same state. Status,
Content-Type, Content-Disposition and the JSON body must be equal; exports must hold the same inputs; the shadow mismatch counter must
end at 0; the CRs must equal the final file."""
from __future__ import annotations

import io
import json
import unittest
from dataclasses import asdict

import openpyxl
from streamscope import spreadsheets
from streamscope.monitor import StreamConfig

from source_registry.crmap import values_equal

from .helpers import stream
from .legacy_harness import call
from .rigs import MirrorRig

CANARY = "C11LEAKmirror0123456789"
BASE = [stream("a"), stream("b", url="udp://127.0.0.1:47002"),
        stream("c", url="srt://127.0.0.1:9000", srt_latency_ms=250)]


class ParityCase(unittest.TestCase):
    rig: MirrorRig

    @classmethod
    def setUpClass(cls):
        cls.rig = MirrorRig([dict(s) for s in BASE])

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    # ---- helpers
    def both(self, method, path, body=None, headers=None, advertise_length=None, raw_bytes=False):
        r = call(self.rig.port, method, path, body, headers, advertise_length)
        d = call(self.rig.direct.port, method, path, body, headers, advertise_length)
        self.assertEqual(r[0], d[0], f"{method} {path}: status {r[0]} vs {d[0]}: {r[2][:200]!r} / {d[2][:200]!r}")
        for header in ("Content-Type", "Content-Disposition", "Cache-Control"):
            self.assertEqual(r[1].get(header), d[1].get(header), f"{method} {path}: {header}")
        self.assertEqual(r[1].get("X-Served-By"), "source-registry")
        if raw_bytes:
            self.assertEqual(r[2], d[2], f"{method} {path}: bytes")
        elif "json" in (d[1].get("Content-Type") or ""):
            self.assertEqual(json.loads(r[2]), json.loads(d[2]), f"{method} {path}: body")
        else:
            self.assertEqual(r[2], d[2], f"{method} {path}: body")
        return r, d

    def assertSynced(self, response):
        if response[0] in (200, 201):
            self.assertEqual(response[1].get("X-Si-Mirror"), "synced", response[1])

    def same_inputs(self):
        for fmt in ("xls", "xlsx"):
            r = call(self.rig.port, "GET", f"/api/inputs/export?format={fmt}")
            d = call(self.rig.direct.port, "GET", f"/api/inputs/export?format={fmt}")
            self.assertEqual((r[0], d[0]), (200, 200))
            self.assertEqual(spreadsheets.read_inputs(r[2]), spreadsheets.read_inputs(d[2]), fmt)
            self.assertEqual(r[1]["Content-Disposition"], d[1]["Content-Disposition"])
            self.assertEqual(r[1]["Content-Type"], d[1]["Content-Type"])


class StreamsPostTests(ParityCase):
    VALIDATION = [
        {"id": "bad id", "name": "n", "url": "udp://239.1.1.1:5000"},
        {"id": "v1", "name": " ", "url": "udp://239.1.1.1:5000"},
        {"id": "v1", "name": "n", "url": " "},
        {"id": "v1", "name": "n", "url": "http://x:80"},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "passphrase": "x"},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "link_mode": "listener"},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "encryption_bits": 128},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "rist_buffer_ms": 100},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1"},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:0"},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:70000"},
        {"id": "v1", "name": "n", "url": "srt://example.com:9000", "link_mode": "listener"},
        {"id": "v1", "name": "n", "url": "srt://:9000"},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "enabled": "yes"},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "pcr_accuracy_alarm": 1},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "bitrate_tolerance_percent": 0},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "bitrate_tolerance_percent": 101},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "df_limit_ms": -1},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "pcr_jitter_limit_ms": 0},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "expected_bitrate_bps": 20},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "capture_seconds": 5},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "capture_seconds": 601},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000", "srt_latency_ms": 5},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000", "srt_latency_ms": 70000},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000", "srt_latency_ms": "200"},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000", "srt_latency_ms": 1.5},
        {"id": "v1", "name": "n", "url": "udp://239.1.1.1:5000", "bogus": 1, "alsobogus": 2},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000", "link_mode": "bogus"},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000?mode=rendezvous"},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000?passphrase=short"},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000?passphrase=has%25percent1"},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000?pbkeylen=16"},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000?pbkeylen=x&passphrase=Secret_12345"},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000", "passphrase": 5},
        {"id": "v1", "name": "n", "url": "srt://10.0.0.1:9000", "passphrase": "Secret_12345", "encryption_bits": 99},
        {"id": "v1", "name": "n", "url": "rist://10.0.0.1:8000?secret=abc"},
        {"id": "v1", "name": "n", "url": "rist://10.0.0.1:8000", "rist_buffer_ms": 10},
        {"id": "v1", "name": "n", "url": "rist://10.0.0.1:8000", "rist_buffer_ms": 99999},
        {"id": "v1"},
        {},
        {"name": "no id", "url": "udp://239.1.1.1:5000"},
    ]

    def test_every_validation_text_is_identical(self):
        for body in self.VALIDATION:
            with self.subTest(body=json.dumps(body)[:80]):
                (status, _, _), _ = self.both("POST", "/api/streams", body)
                self.assertEqual(status, 400)
        self.assertEqual(self.rig.metrics.total("registry_shadow_mismatch_total"), 0)

    def test_malformed_requests(self):
        self.both("POST", "/api/streams", "{ nope")
        self.both("POST", "/api/streams", "")
        self.both("POST", "/api/streams", "x" * 10, advertise_length=(1 << 20) + 1)
        self.both("POST", "/api/streams/", {"id": "x"})
        self.both("POST", "/api/streams/a/b", {})
        self.both("POST", "/api/streams/a/enabled/extra", {})

    def test_create_edit_toggle_delete_sequence(self):
        r, d = self.both("POST", "/api/streams", {"id": "n1", "name": "N1", "url": "udp://127.0.0.1:47011", "enabled": False})
        self.assertEqual(r[0], 201)
        self.assertSynced(r)
        self.assertEqual(r[2], d[2])                                    # disabled answer is byte-identical
        # edit keeps unspecified fields and the card order
        r, _ = self.both("POST", "/api/streams", {"id": "n1", "name": "Renamed", "df_limit_ms": 80})
        self.assertSynced(r)
        self.same_inputs()
        self.assertEqual([s["id"] for s in self.rig.direct.streams()][-1], "n1")
        # toggles: true/false/"yes" (truthy), missing body, unknown id
        for body in ({"enabled": False}, {"enabled": "yes"}, {"enabled": False}, {}, {"enabled": 0}):
            r, _ = self.both("POST", "/api/streams/n1/enabled", body)
        self.both("POST", "/api/streams/missing/enabled", {"enabled": True})
        self.both("POST", "/api/streams/n1/enabled", "{ bad")
        # unicode id: valid for save, but the ASCII-only regex makes /enabled a legacy 404 JSON (inherited)
        r, _ = self.both("POST", "/api/streams", {"id": "café", "name": "Cafe", "url": "udp://127.0.0.1:47012", "enabled": False})
        self.assertEqual(r[0], 201)
        self.both("POST", "/api/streams/caf%C3%A9/enabled", {"enabled": False})
        # delete quirks: raw path, query string included, not decoded
        for path in ("/api/streams/n1?x=1", "/api/streams/%6E1", "/api/streams/x/n1", "/api/streams/unknown", "/api/streams/n1",
                     "/api/streams/n1", "/api/streams", "/api/streams/", "/api/streams/caf%C3%A9"):
            r, d = self.both("DELETE", path)
            if json.loads(r[2]).get("deleted"):
                self.assertSynced(r)
        self.same_inputs()

    def test_link_settings_move_out_of_the_url_and_never_come_back(self):
        for body in (
            {"id": "s1", "name": "S", "url": f"srt://127.0.0.1:9001?latency=200&mode=caller&passphrase={CANARY}&pbkeylen=32", "enabled": False},
            {"id": "r1", "name": "R", "url": "rist://@0.0.0.0:8000?secret=Secret_1&aes-type=256", "enabled": False},
            {"id": "r2", "name": "R2", "url": "rist://10.0.0.1:8000", "passphrase": "abc", "encryption_bits": 128, "enabled": False,
             "rist_buffer_ms": 2000},
            {"id": "l1", "name": "L", "url": "srt://:9002", "link_mode": "listener", "enabled": False},
        ):
            r, d = self.both("POST", "/api/streams", body)
            self.assertEqual(r[0], 201, r[2])
            self.assertSynced(r)
            self.assertNotIn(CANARY.encode(), r[2])
        # edit without retyping the passphrase, then clear it
        self.both("POST", "/api/streams", {"id": "s1", "name": "S renamed"})
        self.same_inputs()
        self.both("POST", "/api/streams", {"id": "s1", "passphrase": "", "encryption_bits": 0})
        self.same_inputs()
        for sid in ("s1", "r1", "r2", "l1"):
            self.both("DELETE", f"/api/streams/{sid}")

    def test_enabled_input_answers_with_the_same_settings(self):
        body = {"id": "live", "name": "Live", "url": "udp://127.0.0.1:47099", "enabled": True}
        r = call(self.rig.port, "POST", "/api/streams", body)
        d = call(self.rig.direct.port, "POST", "/api/streams", body)
        self.assertEqual((r[0], d[0]), (201, 201))
        a, b = json.loads(r[2]), json.loads(d[2])
        for key in asdict(StreamConfig(id="x", name="x", url="x")):
            if key != "passphrase":
                self.assertEqual(a[key], b[key], key)
        self.assertEqual(a["status"], "starting" if b["status"] == "starting" else b["status"])
        self.assertSynced(r)
        for rig_port in (self.rig.port, self.rig.direct.port):
            call(rig_port, "POST", "/api/streams/live/enabled", {"enabled": False})
            call(rig_port, "DELETE", "/api/streams/live")


class ImportApplyTests(ParityCase):
    def workbook(self, rows, fmt="xlsx"):
        return spreadsheets.write_inputs(rows, fmt)

    def test_export_forms(self):
        self.same_inputs()
        self.both("HEAD", "/api/inputs/export?format=xlsx")
        self.both("GET", "/api/inputs/export?format=csv")
        self.both("GET", "/api/inputs/export?format=XLS")
        self.both("GET", "/api/inputs/import")
        self.both("POST", "/api/inputs/export")

    def test_import_error_texts(self):
        h = {"Content-Type": "application/octet-stream"}
        self.both("POST", "/api/inputs/import", b"invalid", h)
        self.both("POST", "/api/inputs/import", b"", h)
        self.both("POST", "/api/inputs/import", b"x", h, advertise_length=(2 << 20) + 1)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Inputs"
        ws.append(["id", "name", "url"])
        ws.append(["f1", "F", "udp://127.0.0.1:47301"])
        ws["B2"] = "=1+1"
        ws["B2"].data_type = "f"
        out = io.BytesIO()
        wb.save(out)
        self.both("POST", "/api/inputs/import", out.getvalue(), h)                       # formula
        for header, rows in (
            (["id", "name", "url", "bogus"], [["a", "A", "udp://127.0.0.1:1"]]),
            (["id", "id", "name", "url"], [["a", "a", "A", "udp://127.0.0.1:1"]]),
            (["id", "name"], [["a", "A"]]),
            (["id", "name", "url", "enabled"], [["a", "A", "udp://127.0.0.1:1", "maybe"]]),
            (["id", "name", "url", "capture_seconds"], [["a", "A", "udp://127.0.0.1:1", 30.5]]),
            (["id", "name", "url"], [["", "A", "udp://127.0.0.1:1"]]),
            (["id", "name", "url"], []),
        ):
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(header)
            for row in rows:
                ws.append(row)
            out = io.BytesIO()
            wb.save(out)
            self.both("POST", "/api/inputs/import", out.getvalue(), h)
        many = [{"id": f"m{i}", "name": "M", "url": "udp://127.0.0.1:47000", "enabled": False} for i in range(1001)]
        self.both("POST", "/api/inputs/import", self.workbook(many), h)

    def test_preview_errors_and_changes_are_identical(self):
        rows = [{"id": "a", "name": "Updated", "url": "udp://127.0.0.1:47001"},
                {"id": "zz", "name": "Added", "url": "srt://127.0.0.1:9100", "enabled": False, "srt_latency_ms": 250},
                {"id": "bad", "name": "Invalid", "url": "udp://127.0.0.1"},
                {"id": "a", "name": "dup", "url": "udp://127.0.0.1:47001"}]
        for fmt in ("xlsx", "xls"):
            self.both("POST", "/api/inputs/import", self.workbook(rows, fmt), {"Content-Type": "application/octet-stream"})
        self.assertEqual(self.rig.metrics.total("registry_shadow_mismatch_total"), 0)

    def test_apply_texts_and_the_full_cycle(self):
        h = {"Content-Type": "application/octet-stream"}
        rows = [{"id": "a", "name": "Applied", "url": "udp://127.0.0.1:47001"},
                {"id": "ap1", "name": "Added", "url": "srt://127.0.0.1:9101", "enabled": False, "srt_latency_ms": 250},
                {"id": "ap2", "name": "Added2", "url": "udp://127.0.0.1:47302", "enabled": False}]
        r, d = self.both("POST", "/api/inputs/import", self.workbook(rows), h)
        preview = json.loads(r[2])
        self.assertEqual(preview["errors"], [])
        self.assertEqual(preview["revision"], json.loads(d[2])["revision"])                # legacy's own revision is passed through
        payload = {"rows": preview["rows"], "revision": preview["revision"]}
        self.both("POST", "/api/inputs/apply", payload)                                    # no confirmation
        self.both("POST", "/api/inputs/apply", {"rows": [], "confirmation": "IMPORT"})
        self.both("POST", "/api/inputs/apply", {"rows": [1], "confirmation": "IMPORT"})
        self.both("POST", "/api/inputs/apply", {"rows": "x", "confirmation": "IMPORT"})
        self.both("POST", "/api/inputs/apply", {**payload, "confirmation": "IMPORT", "revision": "stale"})   # stale revision
        bad = {"rows": [{"id": "bad", "name": "x", "url": "udp://127.0.0.1"}], "confirmation": "IMPORT", "revision": preview["revision"]}
        self.both("POST", "/api/inputs/apply", bad)                                         # 400 with the full result
        r, d = self.both("POST", "/api/inputs/apply", {**payload, "confirmation": "IMPORT"})
        self.assertEqual(r[0], 200)
        self.assertTrue(json.loads(r[2])["applied"])
        self.assertSynced(r)
        self.same_inputs()
        r, d = self.both("POST", "/api/inputs/import", self.workbook(self.rig.direct.streams()), h)
        self.assertEqual({c["action"] for c in json.loads(r[2])["changes"]}, {"unchanged"})
        for sid in ("ap1", "ap2"):
            self.both("DELETE", f"/api/streams/{sid}")
        self.assertEqual(self.rig.metrics.total("registry_shadow_mismatch_total"), 0)


class FinalStateTests(ParityCase):
    """Runs last (alphabetical class order is not guaranteed, so it re-checks from scratch)."""

    def test_cr_mirror_equals_the_legacy_file(self):
        self.both("POST", "/api/streams", {"id": "final1", "name": "F", "url": "udp://127.0.0.1:47401", "enabled": False})
        self.same_inputs()
        file_items = self.rig.legacy.streams()
        mirrored = self.rig.cache.legacy_dicts()
        self.assertEqual([m["id"] for m in mirrored], [i["id"] for i in file_items])
        for item, back in zip(file_items, mirrored):
            for key, value in asdict(StreamConfig(**item)).items():
                if key == "passphrase":
                    self.assertEqual(bool(back[key]), bool(value))
                else:
                    self.assertTrue(values_equal(back[key], value), key)
        self.assertEqual([s["id"] for s in self.rig.legacy.streams()], [s["id"] for s in self.rig.direct.streams()])
        self.assertEqual(self.rig.metrics.total("registry_shadow_mismatch_total"), 0)
        self.assertEqual(self.rig.follower.errors, {})


if __name__ == "__main__":
    unittest.main()
