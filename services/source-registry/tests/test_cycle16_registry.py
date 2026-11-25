"""Cycle 16a: G-d (primary mode sets record=probe) and G-a (reset_counters = restart annotation + wait for source-controller)."""
from __future__ import annotations

import copy
import json
import threading
import unittest
from dataclasses import replace

from source_registry.config import Config
from source_registry.crmap import A_ENGINE, A_RECORD, A_RESTART_AT, cr_body, cr_name, full_item
from source_registry.fanout import clear_history
from source_registry.k8s import KubeError
from source_registry.mirror import LegacyClient

from .helpers import NS, make_cfg, stream
from .rigs import MirrorRig, PrimaryRig

BASE = [stream("a"), stream("b")]


def annotations(rig, source_id):
    return (rig.cache.by_source_id(source_id)["metadata"].get("annotations") or {})


class Stub:
    """probe-gateway stand-in answering clear_history."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.calls = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.calls.append(self.path)
                out = json.dumps({"deleted": {"metrics": 3}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestRecordAnnotation(unittest.TestCase):
    def test_config_default_and_override(self):
        self.assertEqual(Config.from_env({}).primary_record, "probe")
        self.assertEqual(Config.from_env({"REG_PRIMARY_RECORD": "legacy"}).primary_record, "legacy")
        self.assertEqual(Config.from_env({"REG_PRIMARY_RECORD": ""}).primary_record, "")
        self.assertEqual(Config.from_env({}).restart_timeout_s, 90.0)

    def test_cr_body_without_record_is_byte_identical_to_before(self):
        item = full_item({"id": "SPORTS2", "name": "N", "url": "udp://1.1.1.1:1"})
        old = cr_body(item, 1, "ns", "mgr", engine="legacy")
        self.assertNotIn(A_RECORD, old["metadata"]["annotations"])
        self.assertEqual(json.dumps(old, sort_keys=True), json.dumps(cr_body(item, 1, "ns", "mgr", engine="legacy", record=None), sort_keys=True))
        self.assertEqual(cr_body(item, 1, "ns", "mgr", engine="probe", record="probe")["metadata"]["annotations"],
                         {A_ENGINE: "probe", A_RECORD: "probe"})

    def test_primary_writer_sets_record_probe_on_new_crs(self):
        rig = PrimaryRig([], primary_record="probe")
        try:
            rig.writer.record = "probe"
            rig.writer.apply([stream("a")])
            self.assertEqual(annotations(rig, "a"), {A_ENGINE: "probe", A_RECORD: "probe"})
        finally:
            rig.close()

    def test_existing_cr_keeps_its_record_value_and_missing_stays_missing(self):
        rig = PrimaryRig([stream("a"), stream("b")])
        try:
            rig.writer.record = "probe"
            rig.kube.operator_edit(NS, cr_name("a"), lambda o: o["metadata"]["annotations"].update({A_RECORD: "legacy"}))
            rig.informer.refresh()
            rig.writer.apply([stream("a", name="renamed"), stream("b", name="renamed")])
            self.assertEqual(annotations(rig, "a").get(A_RECORD), "legacy")
            self.assertNotIn(A_RECORD, annotations(rig, "b"))             # created before the key existed: not retrofitted
        finally:
            rig.close()

    def test_mirror_mode_follower_never_writes_record(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            for source_id in ("a", "b"):
                self.assertNotIn(A_RECORD, annotations(rig, source_id))
        finally:
            rig.close()


class TestResetCounters(unittest.TestCase):
    def make(self, **kw):
        rig = PrimaryRig([stream("a")], restart_timeout_s=kw.pop("timeout", 0.4), **kw)
        rig.kube.operator_edit(NS, cr_name("a"), lambda o: o["metadata"]["annotations"].update({A_ENGINE: "probe"}))
        rig.informer.refresh()
        self.stub = Stub()
        self.addCleanup(self.stub.close)
        rig.cfg = replace(rig.cfg, probe_gateway_url=self.stub.url)
        return rig

    def controller(self, rig, phase="Running", echo=True):
        """Play source-controller: when restart-at appears, answer in status."""
        def run():
            import time
            for _ in range(200):
                obj = rig.kube.livesources.get((NS, cr_name("a")))
                token = ((obj or {})["metadata"].get("annotations") or {}).get(A_RESTART_AT)
                if token:
                    def fn(o):
                        o["status"] = {"phase": phase, **({"restartHandledAt": token} if echo else {})}
                    rig.kube.operator_edit(NS, cr_name("a"), fn)
                    return
                time.sleep(0.01)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def test_restart_confirmed_answers_counters_reset_true(self):
        rig = self.make(timeout=5)
        try:
            t = self.controller(rig)
            status, answer = clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", True, None, rig.kube)
            t.join()
            self.assertEqual((status, answer["counters_reset"]), (200, True), answer)
            self.assertEqual(answer["deleted"]["metrics"], 3)
            self.assertEqual(self.stub.calls, ["/v1/probe/a/clear_history"])
            self.assertTrue(annotations(rig, "a")[A_RESTART_AT])
        finally:
            rig.close()

    def test_old_controller_ignoring_the_annotation_times_out_with_a_clear_message_and_deletes_nothing(self):
        rig = self.make(timeout=0.3)
        try:
            status, answer = clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", True, None, rig.kube)
            self.assertEqual(status, 504)
            self.assertIn("older controller ignores", answer["error"])
            self.assertIn("nothing was deleted", answer["error"])
            self.assertEqual(self.stub.calls, [])
        finally:
            rig.close()

    def test_stale_token_or_not_running_does_not_count(self):
        rig = self.make(timeout=0.3)
        try:
            self.controller(rig, phase="Restarting")
            self.assertEqual(clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", True, None, rig.kube)[0], 504)
        finally:
            rig.close()

    def test_two_resets_use_different_tokens(self):
        rig = self.make(timeout=5)
        try:
            self.controller(rig).join()
            clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", True, None, rig.kube)
            first = annotations(rig, "a")[A_RESTART_AT]
            self.controller(rig).join()
            clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", True, None, rig.kube)
            self.assertNotEqual(first, annotations(rig, "a")[A_RESTART_AT])
        finally:
            rig.close()

    def test_forbidden_write_is_a_clear_error(self):
        rig = self.make()
        try:
            class Denied:
                def apply_livesource(self, *a, **k):
                    raise KubeError(403, "forbidden")
            status, answer = clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", True, None, Denied())
            self.assertEqual(status, 504)
            self.assertIn("may not write LiveSources", answer["error"])
            self.assertEqual(self.stub.calls, [])
        finally:
            rig.close()

    def test_without_reset_nothing_is_annotated(self):
        rig = self.make()
        try:
            status, answer = clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", False, None, rig.kube)
            self.assertEqual((status, answer["counters_reset"]), (200, False))
            self.assertNotIn(A_RESTART_AT, annotations(rig, "a"))
        finally:
            rig.close()

    def test_no_kube_still_501(self):
        rig = self.make()
        try:
            self.assertEqual(clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "a", True)[0], 501)
        finally:
            rig.close()


if __name__ == "__main__":
    unittest.main()
