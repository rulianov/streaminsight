"""The monolith's input-configuration tests (tests/test_inputs.py InputEditTests, tests/test_links.py PassphrasePrivacyTests) ported to the
registry's PRIMARY path: the unmodified MonitorManager methods running on RegistryManager, persisted as LiveSource CRs and Secrets in a
fake API server. The assertions are the monolith's, with `config.json` replaced by "what is stored in the CRs / Secrets".
"""
from __future__ import annotations

import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from streamscope.monitor import StreamConfig, public_config
from streamscope.spreadsheets import read_inputs, write_inputs

from source_registry.crmap import cr_name
from source_registry.manager import RegistryManager
from source_registry.writer import CrWriter

from .helpers import NS, stream
from .legacy_harness import call
from .rigs import PrimaryRig

BASE = [{"id": "a", "name": "A", "url": "udp://127.0.0.1:47001", "enabled": False},
        {"id": "b", "name": "B", "url": "udp://127.0.0.1:47002", "enabled": False}]


class Primary:
    """The slice of MonitorManager the monolith's tests use, on the primary path (one writer-lease session per call)."""

    def __init__(self, streams):
        self.rig = PrimaryRig([dict(s) for s in streams])
        self.ctx = self.rig.ctx

    def close(self):
        self.rig.close()

    def stored(self):
        """Stored inputs in order, full dicts; a saved passphrase reads as the Secret's value (the 'config.json' view)."""
        out = []
        for item in self.rig.cache.legacy_dicts():
            if item["passphrase"]:
                secret = self.rig.kube.secrets[(NS, cr_name(item["id"]))]
                item["passphrase"] = base64.b64decode(secret["data"]["passphrase"]).decode()
            out.append(item)
        return out

    def run(self, fn):
        with self.ctx.session() as manager:
            return fn(manager)

    def save_stream(self, data):
        return self.run(lambda m: m.save_stream(data))

    def set_enabled(self, source_id, enabled):
        return self.run(lambda m: m.set_enabled(source_id, enabled))

    def streams(self):
        return [public_config(i) for i in self.rig.cache.legacy_dicts()]

    def import_streams(self, rows, apply=False, revision=None):
        return self.ctx.primary_import(rows, apply, revision)


class InputEditTests(unittest.TestCase):
    def setUp(self):
        self.manager = Primary(BASE)

    def tearDown(self):
        self.manager.close()

    def test_edit_keeps_unspecified_fields_and_order(self):
        self.manager.save_stream({"id": "a", "name": "A", "url": "udp://127.0.0.1:47001", "enabled": False, "df_limit_ms": 80})
        self.manager.save_stream({"id": "a", "name": "Renamed", "url": "udp://127.0.0.1:47003", "enabled": False})
        saved = self.manager.stored()
        self.assertEqual([s["id"] for s in saved], ["a", "b"])
        self.assertEqual((saved[0]["name"], saved[0]["url"], saved[0]["df_limit_ms"]), ("Renamed", "udp://127.0.0.1:47003", 80))

    def test_import_preview_apply_and_revision(self):
        rows = [{"id": "a", "name": "Updated", "url": "udp://127.0.0.1:47001"},
                {"id": "c", "name": "Added", "url": "srt://127.0.0.1:9000", "enabled": False, "srt_latency_ms": 250}]
        before = self.manager.stored()
        preview = self.manager.import_streams(rows)
        self.assertEqual(preview["errors"], [])
        self.assertEqual([item["action"] for item in preview["changes"]], ["update", "add"])
        self.assertEqual(self.manager.stored(), before)
        self.assertTrue(self.manager.import_streams(rows, True, preview["revision"])["applied"])
        saved = self.manager.stored()
        self.assertEqual([item["id"] for item in saved], ["a", "b", "c"])
        self.assertEqual(saved[0]["name"], "Updated")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.manager.import_streams(rows, True, preview["revision"])

    def test_import_bad_row_duplicate_and_limit_make_no_changes(self):
        before = self.manager.stored()
        rows = [{"id": "a", "name": "Changed", "url": "udp://127.0.0.1:47001"}, {"id": "c", "name": "Invalid", "url": "udp://127.0.0.1"}]
        preview = self.manager.import_streams(rows)
        self.assertTrue(preview["errors"])
        self.assertFalse(self.manager.import_streams(rows, True, preview["revision"])["applied"])
        self.assertEqual(self.manager.stored(), before)
        self.assertTrue(self.manager.import_streams([rows[0], rows[0]])["errors"])
        many = [{"id": f"new-{n}", "name": "New", "url": "udp://127.0.0.1:47001", "enabled": False} for n in range(9)]
        self.assertEqual(self.manager.import_streams(many)["errors"], [])
        self.assertEqual(self.manager.stored(), before)

    def test_import_unchanged_stored_value_does_not_rewrite_anything(self):
        # a value legacy accepted earlier (expected bitrate 20, below today's minimum) must not make an unchanged row fail
        self.manager.rig.kube.operator_edit(NS, cr_name("a"), lambda o: o["spec"].update(expectedBitrateBps=20))
        self.manager.rig.informer.refresh()
        rows = read_inputs(write_inputs(self.manager.stored()))
        preview = self.manager.import_streams(rows)
        self.assertEqual(preview["errors"], [])
        self.assertEqual([item["action"] for item in preview["changes"]], ["unchanged", "unchanged"])
        rvs = self.manager.rig.kube.snapshot_rvs(NS)
        self.assertTrue(self.manager.import_streams(rows, True, preview["revision"])["applied"])
        self.assertEqual(self.manager.rig.kube.snapshot_rvs(NS), rvs)                     # no-op apply: no CR written

    def test_http_endpoints_export_import_apply(self):
        port = self.manager.rig.port
        status, headers, workbook = call(port, "GET", "/api/inputs/export")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="streaminsight-inputs.xls"')
        self.assertEqual(len(read_inputs(workbook)), 2)
        status, _, body = call(port, "POST", "/api/inputs/import", workbook, {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200)
        preview = json.loads(body)
        self.assertEqual(preview["errors"], [])
        payload = {"rows": preview["rows"], "revision": preview["revision"]}
        self.assertEqual(call(port, "POST", "/api/inputs/apply", payload)[0], 400)
        payload["confirmation"] = "IMPORT"
        status, _, body = call(port, "POST", "/api/inputs/apply", payload)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["applied"])
        self.assertEqual(call(port, "POST", "/api/inputs/import", b"invalid")[0], 400)
        self.assertEqual(call(port, "GET", "/api/inputs/export?format=csv")[0], 400)
        self.assertEqual(call(port, "POST", "/api/inputs/import", b"", advertise_length=0)[0], 400)
        stale = call(port, "POST", "/api/inputs/apply", {**payload, "revision": "x"})
        self.assertEqual((stale[0], json.loads(stale[2])["error"]), (400, "input settings changed; preview the spreadsheet again"))

    def test_import_blocks_busy_inputs_and_rolls_back_failed_save(self):
        rows = [{"id": "a", "name": "Changed", "url": "udp://127.0.0.1:47001"}]
        manager = RegistryManager.from_cache(self.manager.rig.cache)
        manager.workers["a"] = SimpleNamespace(recording={"name": "active.ts"}, trigger=None)
        self.assertTrue(manager.import_streams(rows)["errors"])
        preview = self.manager.import_streams(rows)
        before = self.manager.rig.kube.snapshot_rvs(NS)
        with patch.object(CrWriter, "apply", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.manager.import_streams(rows, True, preview["revision"])
        self.assertEqual(self.manager.rig.kube.snapshot_rvs(NS), before)
        self.assertEqual(self.manager.stored()[0]["name"], "A")

    def test_enable_disable(self):
        self.assertEqual(self.manager.set_enabled("a", True)["status"] in ("starting", "running"), True)
        self.assertEqual(self.manager.set_enabled("a", False)["status"], "disabled")
        self.assertFalse(self.manager.stored()[0]["enabled"])
        with self.assertRaises(ValueError):
            self.manager.set_enabled("missing", True)

    def test_validation(self):
        for bad, message in (({"expected_bitrate_bps": 20}, "unit mistake"), ({"url": "http://x"}, "scheme"),
                             ({"capture_seconds": 5}, "rolling capture"), ({"bogus": 1}, "unknown input setting")):
            with self.assertRaisesRegex(ValueError, message):
                self.manager.save_stream({"id": "a", **bad})
        self.manager.save_stream({"id": "a", "expected_bitrate_bps": 20_000_000})

    def test_stored_bad_value_does_not_block_toggling(self):
        self.manager.rig.kube.operator_edit(NS, cr_name("b"), lambda o: o["spec"].update(expectedBitrateBps=20))
        self.manager.rig.informer.refresh()
        self.assertEqual(self.manager.set_enabled("b", False)["status"], "disabled")
        with self.assertRaisesRegex(ValueError, "unit mistake"):
            self.manager.save_stream({"id": "b", "expected_bitrate_bps": 20})

    def test_srt_latency_validation(self):
        for bad in (5, 70000, "200", 1.5):
            with self.assertRaisesRegex(ValueError, "SRT latency"):
                self.manager.save_stream({"id": "a", "srt_latency_ms": bad})
        for good in (0, 20, 1500):
            self.manager.save_stream({"id": "a", "srt_latency_ms": good})
        self.assertEqual(self.manager.stored()[0]["srt_latency_ms"], 1500)


class PassphrasePrivacyTests(unittest.TestCase):
    def setUp(self):
        self.manager = Primary([])

    def tearDown(self):
        self.manager.close()

    def test_passphrase_is_kept_on_the_server_only(self):
        saved = self.manager.save_stream({"id": "r", "name": "R", "url": "rist://10.0.0.1:8000", "enabled": False,
                                          "passphrase": "Secret_1", "encryption_bits": 256})
        self.assertNotIn("passphrase", saved)
        self.assertTrue(saved["passphrase_set"])
        listed = self.manager.streams()[0]
        self.assertNotIn("passphrase", listed)
        self.assertNotIn("Secret_1", json.dumps(listed))
        self.assertNotIn("Secret_1", self.manager.rig.kube.everything_text())              # only the labelled Secret holds it
        self.manager.save_stream({"id": "r", "name": "Renamed", "enabled": False})
        self.assertEqual(self.manager.stored()[0]["passphrase"], "Secret_1")
        workbook = write_inputs(self.manager.stored(), "xlsx")
        self.assertNotIn(b"Secret_1", workbook)
        rows = read_inputs(workbook)
        self.assertNotIn("passphrase", rows[0])
        preview = self.manager.import_streams(rows)
        self.assertNotIn("Secret_1", json.dumps(preview))
        secret_rv = self.manager.rig.kube.secrets[(NS, cr_name("r"))]["metadata"]["resourceVersion"]
        self.manager.import_streams(rows, True, preview["revision"])
        self.assertEqual(self.manager.stored()[0]["passphrase"], "Secret_1")
        self.assertEqual(self.manager.rig.kube.secrets[(NS, cr_name("r"))]["metadata"]["resourceVersion"], secret_rv)
        self.manager.save_stream({"id": "r", "passphrase": "", "encryption_bits": 0, "enabled": False})
        self.assertFalse(self.manager.streams()[0]["passphrase_set"])
        self.assertEqual(self.manager.rig.kube.secrets, {})

    def test_udp_inputs_reject_link_settings(self):
        with self.assertRaisesRegex(ValueError, "only to SRT and RIST"):
            self.manager.save_stream({"id": "u", "name": "U", "url": "udp://239.1.1.1:5000", "passphrase": "x"})
        with self.assertRaisesRegex(ValueError, "requires a host"):
            self.manager.save_stream({"id": "u", "name": "U", "url": "rist://:8000"})
        with self.assertRaisesRegex(ValueError, "local IP address"):
            self.manager.save_stream({"id": "u", "name": "U", "url": "srt://example.com:9000", "link_mode": "listener"})
        self.manager.save_stream({"id": "l", "name": "L", "url": "srt://:9000", "link_mode": "listener", "enabled": False})

    def test_a_ten_asterisk_passphrase_is_a_real_value_not_the_placeholder(self):
        self.manager.save_stream({"id": "s", "name": "S", "url": "srt://10.0.0.1:9000", "enabled": False,
                                  "passphrase": "**********", "encryption_bits": 128})
        self.assertEqual(self.manager.stored()[0]["passphrase"], "**********")
        self.manager.save_stream({"id": "s", "name": "S2"})
        self.assertEqual(self.manager.stored()[0]["passphrase"], "**********")


class PrimaryDeviationTests(unittest.TestCase):
    """Documented deviations D1-D3b (design 4.5) and the 400/404 behaviour of unclaimed requests in primary mode."""

    def setUp(self):
        self.rig = PrimaryRig([stream("a")])

    def tearDown(self):
        self.rig.close()

    def post(self, body):
        return call(self.rig.port, "POST", "/api/streams", body)

    def test_texts(self):
        cases = [({"id": "x" * 254, "name": "N", "url": "udp://239.1.1.1:5000"}, "stream id is longer than 253 characters"),
                 ({"id": "d2", "name": "N", "url": "udp://239.1.1.1:5000", "capture_seconds": 30.5}, "capture_seconds must be a whole number"),
                 ({"id": "d2", "name": "N", "url": "udp://239.1.1.1:5000", "expected_bitrate_bps": 1500000.5}, "expected_bitrate_bps must be a whole number"),
                 ({"id": "d3", "name": "N", "url": "udp://239.1.1.1:5000", "expected_bitrate_bps": float("nan")}, "expected_bitrate_bps must be a finite number"),
                 ({"id": "d3b", "name": "N", "url": "udp://239.1.1.1:5000", "interface": 5}, "interface must be text")]
        for body, text in cases:
            status, _, answer = self.post(json.dumps(body, allow_nan=True))
            self.assertEqual((status, json.loads(answer)["error"]), (400, text), body)
        self.assertEqual(len(self.rig.cache), 1)                                                 # nothing written
        status, _, answer = self.post({"id": "ok", "name": "N", "url": "udp://239.1.1.1:5000", "expected_bitrate_bps": 2000000.0})
        self.assertEqual(status, 201)
        self.assertEqual(self.rig.kube.livesources[(NS, cr_name("ok"))]["spec"]["expectedBitrateBps"], 2000000)

    def test_unclaimed_requests_get_legacy_shaped_404s(self):
        self.assertEqual(call(self.rig.port, "POST", "/api/streams/", {})[2], b'{"error":"not found"}')
        self.assertEqual(call(self.rig.port, "DELETE", "/api/streams", None)[0], 404)
        self.assertEqual(call(self.rig.port, "GET", "/api/inputs/nothing")[0], 404)

    def test_delete_quirks_apply_in_primary_mode_too(self):
        self.assertEqual(json.loads(call(self.rig.port, "DELETE", "/api/streams/a?x=1")[2]), {"deleted": False})
        self.assertEqual(json.loads(call(self.rig.port, "DELETE", "/api/streams/x/a")[2]), {"deleted": True})
        self.assertEqual(len(self.rig.cache), 0)


if __name__ == "__main__":
    unittest.main()
