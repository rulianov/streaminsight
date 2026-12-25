"""Failure handling, /v1 API, the primary-mode journal and lease, the history fan-out and the primary-vs-legacy answer parity."""
from __future__ import annotations

import base64
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from source_registry import shadow
from source_registry.crmap import cr_name
from source_registry.fanout import clear_history
from source_registry.k8s import KubeError
from source_registry.mirror import LegacyClient
from source_registry.writer import CrWriter, LeaseBusy, WriterLease

from .fake_kube import Forbidden
from .helpers import NS, make_cfg, stream, wait_until
from .legacy_harness import call
from .rigs import MirrorRig, PrimaryRig

BASE = [stream("a"), stream("b", url="udp://127.0.0.1:47002"), stream("c", url="srt://127.0.0.1:9000")]


class MirrorFailureTests(unittest.TestCase):
    def test_deviations_are_answered_without_forwarding(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            before = rig.legacy.streams()
            cases = [({"id": "x" * 254, "name": "N", "url": "udp://239.1.1.1:5000", "enabled": False}, "stream id is longer than 253 characters"),
                     ({"id": "d2", "name": "N", "url": "udp://239.1.1.1:5000", "enabled": False, "capture_seconds": 30.5},
                      "capture_seconds must be a whole number"),
                     ({"id": "d3b", "name": "N", "url": "udp://239.1.1.1:5000", "enabled": False, "interface": 5}, "interface must be text")]
            for body, text in cases:
                status, _, answer = call(rig.port, "POST", "/api/streams", json.dumps(body))
                self.assertEqual((status, json.loads(answer)["error"]), (400, text))
            nan_body = '{"id":"d3","name":"N","url":"udp://239.1.1.1:5000","enabled":false,"expected_bitrate_bps":NaN}'
            status, _, answer = call(rig.port, "POST", "/api/streams", nan_body)
            self.assertEqual((status, json.loads(answer)["error"]), (400, "expected_bitrate_bps must be a finite number"))
            self.assertEqual(rig.legacy.streams(), before)                              # legacy was never asked
            self.assertEqual(rig.metrics.get("registry_precheck_rejected_total"), 4)
            # and a whole-valued float is accepted and stored as an integer in the CR
            status, headers, _ = call(rig.port, "POST", "/api/streams", {"id": "ok", "name": "N", "url": "udp://239.1.1.1:5000",
                                                                         "enabled": False, "expected_bitrate_bps": 2000000.0})
            self.assertEqual(status, 201)
            self.assertEqual(rig.kube.livesources[(NS, cr_name("ok"))]["spec"]["expectedBitrateBps"], 2000000)
        finally:
            rig.close()

    def test_legacy_down_gives_503_and_changes_nothing(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            rig.legacy.server.shutdown()
            rig.legacy.server.server_close()
            rvs = rig.kube.snapshot_rvs(NS)
            for method, path, body in (("POST", "/api/streams", {"id": "z", "name": "Z", "url": "udp://127.0.0.1:47500", "enabled": False}),
                                       ("POST", "/api/streams/a/enabled", {"enabled": False}), ("DELETE", "/api/streams/a", None),
                                       ("POST", "/api/inputs/apply", {"rows": [{"id": "a"}], "confirmation": "IMPORT", "revision": "x"})):
                status, _, answer = call(rig.port, method, path, body)
                self.assertEqual((status, json.loads(answer)), (503, {"error": "legacy-core is unavailable; try again"}), path)
            self.assertEqual(rig.kube.snapshot_rvs(NS), rvs)
            # reads and exports still come from the cache while the follower is fresh
            status, headers, workbook = call(rig.port, "GET", "/api/inputs/export")
            self.assertEqual(status, 200)
            self.assertEqual(call(rig.port, "GET", "/readyz")[0], 200)                     # legacy is not a readiness condition
        finally:
            rig.close()

    def test_follower_down_write_is_pending_and_export_falls_back_to_legacy(self):
        rig = MirrorRig([dict(s) for s in BASE], follower_stale_s=0.3)
        try:
            rig.stop_follower()
            status, headers, _ = call(rig.port, "POST", "/api/streams", {"id": "late", "name": "L", "url": "udp://127.0.0.1:47501", "enabled": False})
            self.assertEqual((status, headers["X-Si-Mirror"]), (201, "pending"))            # legacy's answer is already right
            self.assertNotIn(cr_name("late"), rig.kube.cr_names(NS))
            time.sleep(0.5)
            rig.ctx.follower._at = 0                                                         # drop the 2 s cache of the heartbeat
            status, headers, workbook = call(rig.port, "GET", "/api/inputs/export?format=xlsx")
            from streamscope import spreadsheets
            self.assertIn("late", [r["id"] for r in spreadsheets.read_inputs(workbook)])     # only legacy knows it: it was forwarded
            self.assertEqual(call(rig.port, "GET", "/v1/sources")[1]["X-Si-Mirror"], "stale")
            self.assertEqual(rig.ctx.metrics.render().count("registry_follower_stale"), 0)   # gauge is set on /metrics only
            self.assertIn("registry_follower_stale 1", call(rig.port, "GET", "/metrics")[2].decode())
            rig.start_follower()                                                              # converges
            wait_until(lambda: cr_name("late") in rig.kube.cr_names(NS), what="follower catch-up")
        finally:
            rig.close()

    def test_shadow_counter_counts_a_real_mismatch(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            # make the registry's own state disagree with legacy's: the shadow must notice
            rig.kube.operator_edit(NS, cr_name("a"), lambda o: o["spec"].update(displayName="tampered", captureSeconds=999))
            rig.informer.refresh()
            call(rig.port, "POST", "/api/streams", {"id": "a", "name": "A2", "enabled": False})
            self.assertGreaterEqual(rig.metrics.get("registry_shadow_mismatch_total", endpoint="save"), 1)
        finally:
            rig.close()


class V1ApiTests(unittest.TestCase):
    def test_v1_in_mirror_mode(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            status, headers, body = call(rig.port, "GET", "/v1/sources")
            data = json.loads(body)["sources"]
            self.assertEqual([s["id"] for s in data], ["a", "b", "c"])
            self.assertTrue(all(s["engine"] == "legacy" and "passphrase" not in s and s["passphrase_set"] is False for s in data))
            self.assertEqual(json.loads(call(rig.port, "GET", "/v1/sources/b")[2])["url"], "udp://127.0.0.1:47002")
            self.assertEqual(call(rig.port, "GET", "/v1/sources/nope")[0], 404)
            self.assertEqual(json.loads(call(rig.port, "GET", "/v1/sources/nope")[2]), {"error": "unknown input"})
            status, _, body = call(rig.port, "PUT", "/v1/sources/new1", {"name": "N", "url": "udp://127.0.0.1:47600", "enabled": False})
            self.assertEqual(status, 201)
            self.assertEqual(call(rig.port, "PUT", "/v1/sources/new1", {"id": "other", "name": "N"})[0], 400)
            self.assertEqual(call(rig.port, "PUT", "/v1/sources/new1/enabled", {"enabled": "yes"})[0], 400)           # strict bool
            self.assertEqual(call(rig.port, "PUT", "/v1/sources/missing/enabled", {"enabled": True})[0], 404)
            self.assertEqual(call(rig.port, "PUT", "/v1/sources/new1/enabled", {"enabled": False})[0], 201)
            self.assertEqual(json.loads(call(rig.port, "GET", "/v1/sources/new1")[2])["enabled"], False)
            workbook = call(rig.port, "GET", "/v1/sources/-/export?format=xls")
            self.assertEqual(workbook[0], 200)
            status, _, preview = call(rig.port, "POST", "/v1/sources/-/import", workbook[2], {"Content-Type": "application/octet-stream"})
            answer = json.loads(preview)
            stale = call(rig.port, "POST", "/v1/sources/-/apply", {"rows": answer["rows"], "revision": "old", "confirmation": "IMPORT"})
            self.assertEqual(stale[0], 409)
            ok = call(rig.port, "POST", "/v1/sources/-/apply", {"rows": answer["rows"], "revision": answer["revision"], "confirmation": "IMPORT"})
            self.assertEqual(ok[0], 200)
            mirror = json.loads(call(rig.port, "GET", "/v1/sources/-/mirror")[2])
            self.assertEqual((mirror["mode"], mirror["errors"], mirror["blocked_deletes"]), ("mirror", [], 0))
            self.assertGreaterEqual(mirror["sources"], 3)                                  # as of the follower's last heartbeat
            self.assertLess(mirror["heartbeat_age_s"], 5)
            self.assertEqual(call(rig.port, "DELETE", "/v1/sources/new1")[0], 200)
            self.assertEqual(call(rig.port, "GET", "/v1/sources/new1")[0], 404)
            self.assertEqual(call(rig.port, "GET", "/v1/nothing")[0], 404)
            # a non-ASCII id cannot be deleted by legacy (raw path, never decoded): the registry says so instead of silently doing nothing
            call(rig.port, "POST", "/api/streams", {"id": "café", "name": "C", "url": "udp://127.0.0.1:47601", "enabled": False})
            self.assertEqual(call(rig.port, "PUT", "/v1/sources/caf%C3%A9/enabled", {"enabled": False})[0], 201)
            self.assertEqual(call(rig.port, "DELETE", "/v1/sources/caf%C3%A9")[0], 400)
        finally:
            rig.close()

    def test_metrics_and_health(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            self.assertEqual(call(rig.port, "GET", "/healthz")[0], 200)
            self.assertEqual(call(rig.port, "GET", "/readyz")[0], 200)
            text = call(rig.port, "GET", "/metrics")[2].decode()
            self.assertIn("registry_sources 3", text)
        finally:
            rig.close()

    def test_not_ready_until_the_informer_synced(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            rig.informer._watching = False
            self.assertEqual(call(rig.port, "GET", "/readyz")[0], 503)
        finally:
            rig.close()


class PrimaryTests(unittest.TestCase):
    def test_answers_equal_the_unmodified_legacy_handler(self):
        rig = PrimaryRig([dict(s) for s in BASE], with_reference=True)
        try:
            ref = rig.reference
            cases = [("POST", "/api/streams", {"id": "n1", "name": "N1", "url": "udp://127.0.0.1:47011", "enabled": False}),
                     ("POST", "/api/streams", {"id": "n1", "name": "Renamed", "df_limit_ms": 80}),
                     ("POST", "/api/streams", {"id": "n2", "name": "S", "url": "srt://127.0.0.1:9005?latency=100", "enabled": False, "srt_latency_ms": 250}),
                     ("POST", "/api/streams", {"id": "n3", "name": "R", "url": "rist://@0.0.0.0:8000?secret=Secret_1&aes-type=128", "enabled": False}),
                     ("POST", "/api/streams/n1/enabled", {"enabled": False}), ("POST", "/api/streams/missing/enabled", {"enabled": True}),
                     ("POST", "/api/streams", {"id": "bad", "name": "x", "url": "http://x"}), ("POST", "/api/streams", {"id": "n1", "bogus": 1}),
                     ("POST", "/api/streams", {"id": "n1", "expected_bitrate_bps": 20}), ("POST", "/api/streams", "{ nope"),
                     ("DELETE", "/api/streams/n1?x=1", None), ("DELETE", "/api/streams/n2", None), ("DELETE", "/api/streams/unknown", None)]
            for method, path, body in cases:
                r, d = call(rig.port, method, path, body), call(ref.port, method, path, body)
                self.assertEqual((r[0], r[1].get("Content-Type")), (d[0], d[1].get("Content-Type")), (method, path, body))
                self.assertEqual(json.loads(r[2]), json.loads(d[2]), (method, path, body))      # numeric equality: 15 == 15.0
            from streamscope import spreadsheets
            for fmt in ("xls", "xlsx"):
                self.assertEqual(spreadsheets.read_inputs(call(rig.port, "GET", f"/api/inputs/export?format={fmt}")[2]),
                                 spreadsheets.read_inputs(call(ref.port, "GET", f"/api/inputs/export?format={fmt}")[2]))
            self.assertEqual([s["id"] for s in rig.cache.legacy_dicts()], [s["id"] for s in ref.streams()])
        finally:
            rig.close()

    def test_import_apply_round_trip_is_lossless_and_idempotent(self):
        from streamscope import spreadsheets
        from streamscope.monitor import StreamConfig
        from dataclasses import asdict
        rows = [{"id": f"p{i}", "name": f"Name {i}", "url": f"udp://127.0.0.1:{47000 + i}", "enabled": bool(i % 2), "interface": "bond0" if i % 3 else "",
                 "expected_bitrate_bps": 2_000_000 * i, "bitrate_tolerance_percent": 7.5 if i % 2 else 15, "df_limit_ms": 50,
                 "pcr_jitter_limit_ms": 25.0, "capture_seconds": 60} for i in range(1, 14)]
        rows[0]["id"] = "SPORTS2"
        rig = PrimaryRig([])
        try:
            for fmt in ("xlsx", "xls"):
                workbook = spreadsheets.write_inputs(rows, fmt)
                status, _, preview = call(rig.port, "POST", "/api/inputs/import", workbook, {"Content-Type": "application/octet-stream"})
                answer = json.loads(preview)
                if fmt == "xlsx":
                    self.assertEqual({c["action"] for c in answer["changes"]}, {"add"})
                    status, _, applied = call(rig.port, "POST", "/api/inputs/apply", {"rows": answer["rows"], "revision": answer["revision"], "confirmation": "IMPORT"})
                    self.assertEqual(status, 200, applied)
                    self.assertEqual(len(rig.cache), 13)
                else:
                    self.assertEqual({c["action"] for c in answer["changes"]}, {"unchanged"})             # xls -> same inputs
                    rvs = rig.kube.snapshot_rvs(NS)
                    status, _, applied = call(rig.port, "POST", "/api/inputs/apply", {"rows": answer["rows"], "revision": answer["revision"], "confirmation": "IMPORT"})
                    self.assertEqual(rig.kube.snapshot_rvs(NS), rvs)                                    # no CR resourceVersion changes
            for fmt in ("xls", "xlsx"):
                exported = spreadsheets.read_inputs(call(rig.port, "GET", f"/api/inputs/export?format={fmt}")[2])
                expected = spreadsheets.read_inputs(spreadsheets.write_inputs(rows, fmt))
                self.assertEqual(exported, expected, fmt)
        finally:
            rig.close()

    def test_journal_is_replayed_after_a_crash_in_the_middle_of_a_write(self):
        rig = PrimaryRig([stream("a"), stream("b")])
        try:
            writer = rig.writer
            streams = [{**stream("a"), "name": "A2"}, stream("b"), stream("c", url="srt://127.0.0.1:9000", passphrase="Secret_12345", encryption_bits=128)]
            ops = writer.plan([__import__("dataclasses").asdict(__import__("streamscope.monitor", fromlist=["StreamConfig"]).StreamConfig(**s)) for s in streams])
            self.assertEqual(len(ops), 2)
            real = rig.kube.apply_livesource
            calls = {"n": 0}

            def crash_after_first(ns, name, body, manager):
                calls["n"] += 1
                if calls["n"] > 1:
                    raise KubeError(500, "crash")
                return real(ns, name, body, manager)

            rig.kube.apply_livesource = crash_after_first
            writer.cfg = SimpleNamespace(**{**writer.cfg.__dict__, "write_concurrency": 1})
            with self.assertRaises(KubeError):
                writer.execute(ops)
            rig.kube.apply_livesource = real
            self.assertIn((NS, "source-registry-journal"), rig.kube.secrets)                     # the journal survived the crash
            writer.cfg = rig.cfg
            self.assertEqual(writer.recover(), 2)                                               # next writer (or restart) replays it
            self.assertNotIn((NS, "source-registry-journal"), rig.kube.secrets)
            self.assertEqual({o["spec"]["sourceId"] for o in rig.kube.livesources.values()}, {"a", "b", "c"})
            self.assertEqual(rig.kube.livesources[(NS, cr_name("a"))]["spec"]["displayName"], "A2")
            self.assertEqual(base64.b64decode(rig.kube.secrets[(NS, cr_name("c"))]["data"]["passphrase"]), b"Secret_12345")
            self.assertEqual(writer.recover(), 0)
        finally:
            rig.close()

    def test_v1_apply_with_a_stale_revision_is_409_and_the_legacy_path_is_400(self):
        rig = PrimaryRig([stream("a")])
        try:
            rows = [{"id": "a", "name": "Changed", "url": "udp://127.0.0.1:47001"}]
            body = {"rows": rows, "confirmation": "IMPORT", "revision": "stale"}
            self.assertEqual(call(rig.port, "POST", "/v1/sources/-/apply", body)[0], 409)
            self.assertEqual(call(rig.port, "POST", "/api/inputs/apply", body)[0], 400)
            self.assertEqual(rig.kube.livesources[(NS, cr_name("a"))]["spec"]["displayName"], "A")
        finally:
            rig.close()

    def test_writer_lease_is_exclusive_and_expires(self):
        rig = PrimaryRig([stream("a")])
        try:
            first = WriterLease(rig.kube, NS, "source-registry-writer", "pod-1", duration_s=15)
            second = WriterLease(rig.kube, NS, "source-registry-writer", "pod-2", duration_s=15)
            with first:
                with self.assertRaises(LeaseBusy):
                    second.acquire(wait_s=0.3, poll_s=0.05)
            second.acquire(wait_s=1)                                                              # released at exit
            # a holder that stopped renewing is taken over after the lease duration
            clock = {"t": time.time()}
            stale = WriterLease(rig.kube, NS, "source-registry-writer", "pod-3", duration_s=15, clock=lambda: clock["t"] + 100)
            stale.acquire(wait_s=1)
        finally:
            rig.close()

    def test_concurrent_requests_are_serialised(self):
        rig = PrimaryRig([stream("a")])
        try:
            results = []

            def post(i):
                results.append(call(rig.port, "POST", "/api/streams", {"id": f"t{i}", "name": "T", "url": "udp://127.0.0.1:47000", "enabled": False})[0])

            threads = [threading.Thread(target=post, args=(i,)) for i in range(6)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertEqual(sorted(results), [201] * 6)
            self.assertEqual(len(rig.cache), 7)
            self.assertEqual(len(rig.kube.cr_names(NS)), 7)
        finally:
            rig.close()

    def test_a_second_request_waits_for_the_first_one_to_finish_writing(self):
        rig = PrimaryRig([stream("a")])
        try:
            real = rig.kube.apply_livesource
            inside, release = threading.Event(), threading.Event()

            def slow_first(ns, name, body, manager):
                if name == cr_name("t0"):
                    inside.set()
                    release.wait(5)
                return real(ns, name, body, manager)

            rig.kube.apply_livesource = slow_first
            results = []

            def post(i):
                results.append(call(rig.port, "POST", "/api/streams", {"id": f"t{i}", "name": "T", "url": "udp://127.0.0.1:47000", "enabled": False})[0])

            first, second = threading.Thread(target=post, args=(0,)), threading.Thread(target=post, args=(1,))
            first.start()
            self.assertTrue(inside.wait(5))
            second.start()                                        # arrives while the first one has not written yet
            second.join(timeout=0.5)
            self.assertTrue(second.is_alive(), "the second write did not wait")
            release.set()
            first.join()
            second.join()
            self.assertEqual(results, [201, 201])
            self.assertEqual(rig.kube.cr_names(NS), sorted(cr_name(i) for i in ("a", "t0", "t1")))
        finally:
            rig.close()

    def test_lease_busy_maps_to_503(self):
        rig = PrimaryRig([stream("a")])
        try:
            holder = WriterLease(rig.kube, NS, "source-registry-writer", "someone", duration_s=15)
            holder.acquire()
            import source_registry.writer as writer_module
            original = WriterLease.acquire
            WriterLease.acquire = lambda self, wait_s=20.0, poll_s=0.1: original(self, 0.2, 0.05)
            try:
                status, _, body = call(rig.port, "POST", "/api/streams", {"id": "x", "name": "X", "url": "udp://127.0.0.1:47000"})
            finally:
                WriterLease.acquire = original
            self.assertEqual(status, 503)
        finally:
            rig.close()


class AdmissionPolicyTests(unittest.TestCase):
    """The fake API server applies a transcription of si-source-secrets-guard: the registry's own writes must pass it, others must not."""

    def test_registry_writes_pass_and_foreign_writes_are_denied(self):
        rig = PrimaryRig([stream("a", url="srt://127.0.0.1:9000", passphrase="Secret_12345", encryption_bits=128)])
        try:
            kube = rig.kube
            self.assertIn((NS, cr_name("a")), kube.secrets)                                    # labelled Secret: allowed
            with self.assertRaises(Forbidden):
                kube.apply_secret(NS, "legacy-core-config", {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "legacy-core-config"}}, "x")
            kube.secrets[(NS, "legacy-core-config")] = {"metadata": {"name": "legacy-core-config", "labels": {}}}
            with self.assertRaises(Forbidden):
                kube.apply_secret(NS, "legacy-core-config", {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "legacy-core-config", "labels": {"streaminsight.io/component": "source-passphrase"}}}, "x")
            with self.assertRaises(Forbidden):
                kube.delete_secret(NS, "legacy-core-config")                                    # deleting an unlabelled Secret
            kube.user = "system:serviceaccount:streaminsight-staging:someone-else"
            kube.apply_secret(NS, "other", {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "other"}}, "x")      # policy only matches the registry SAs
        finally:
            rig.close()


class FanoutTests(unittest.TestCase):
    def stub(self, status=200, payload=None, record=None):
        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                record.append((self.path, json.loads(self.rfile.read(length))))
                body = json.dumps(payload or {"deleted": {"alarms": 4}}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def test_fan_out_to_legacy_then_owner(self):
        calls = []
        owner = self.stub(record=calls)
        rig = MirrorRig([dict(s) for s in BASE], history_owners=(("alarm-service", f"http://127.0.0.1:{owner.server_port}"),))
        try:
            # seed some history in legacy's store for input a
            store = rig.legacy.manager.store
            store.db.execute("INSERT INTO alarms(ts, stream_id, priority, code, message) VALUES (1,'a',1,'X','m')")
            store.db.commit()
            status, _, body = call(rig.port, "DELETE", "/v1/sources/a/history?reset_counters=false")
            answer = json.loads(body)
            self.assertEqual(status, 200, body)
            self.assertEqual(set(answer["deleted"]), {"metrics", "pid_metrics", "alarms", "scte35", "srt_metrics"})
            self.assertEqual(answer["deleted"]["alarms"], 1 + 4)                                 # legacy's rows + the owner's native rows
            self.assertEqual(answer["counters_reset"], False)
            self.assertEqual(calls, [("/v1/admin/purge", {"scope": "stream", "stream_id": "a", "confirmation": "DELETE"})])
            self.assertEqual(call(rig.port, "DELETE", "/v1/sources/nope/history")[0:1], (400,))
            self.assertEqual(json.loads(call(rig.port, "DELETE", "/v1/sources/nope/history")[2]), {"error": "unknown input"})
        finally:
            owner.shutdown()
            rig.close()

    def test_owner_down_after_legacy_is_partial_and_retryable_and_legacy_down_calls_nobody(self):
        rig = MirrorRig([dict(s) for s in BASE])
        calls = []
        owner = self.stub(record=calls)
        owner_port = owner.server_port
        try:
            cfg = make_cfg(rig.cfg.config_path, legacy_url=rig.cfg.legacy_url, history_owners=(("alarm-service", f"http://127.0.0.1:{owner_port}"),))
            owner.shutdown()
            owner.server_close()
            status, answer = clear_history(cfg, rig.cache, LegacyClient(cfg.legacy_url), "a", False)
            self.assertEqual(status, 502)
            self.assertIn("alarm-service is unavailable; history was partly deleted, retry", answer["error"])
            self.assertIn("deleted", answer)
            owner2 = self.stub(record=calls)
            cfg2 = make_cfg(rig.cfg.config_path, legacy_url=rig.cfg.legacy_url, history_owners=(("alarm-service", f"http://127.0.0.1:{owner2.server_port}"),))
            self.assertEqual(clear_history(cfg2, rig.cache, LegacyClient(cfg2.legacy_url), "a", False)[0], 200)      # retry is idempotent
            calls.clear()
            dead = make_cfg(rig.cfg.config_path, legacy_url="http://127.0.0.1:9", history_owners=(("alarm-service", f"http://127.0.0.1:{owner2.server_port}"),))
            status, answer = clear_history(dead, rig.cache, LegacyClient(dead.legacy_url), "a", False)
            self.assertEqual((status, answer), (502, {"error": "legacy-core is unavailable; nothing was deleted"}))
            self.assertEqual(calls, [])                                                          # no owner was called
            owner2.shutdown()
        finally:
            rig.close()

    def test_owner_purge_requires_the_delete_confirmation(self):
        """alarm-service/ts-analysis owners refuse /v1/admin/purge without "confirmation":"DELETE" (400)."""
        seen = []

        class Strict(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                seen.append((self.path, body))
                ok = self.path == "/v1/admin/purge" and body.get("confirmation") == "DELETE"
                out = json.dumps({"deleted": {"alarms": 2}} if ok else {"error": "confirmation required"}).encode()
                self.send_response(200 if ok else 400)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Strict)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        rig = MirrorRig([dict(s) for s in BASE], history_owners=(("alarm-service", f"http://127.0.0.1:{server.server_port}"),))
        try:
            status, _, body = call(rig.port, "DELETE", "/v1/sources/a/history?reset_counters=false")
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["deleted"]["alarms"], 2)
            self.assertEqual(seen, [("/v1/admin/purge", {"scope": "stream", "stream_id": "a", "confirmation": "DELETE"})])
        finally:
            server.shutdown()
            rig.close()

    def test_probe_engine_and_reset_counters(self):
        rig = MirrorRig([dict(s) for s in BASE])
        try:
            rig.kube.operator_edit(NS, cr_name("b"), lambda o: o["metadata"]["annotations"].update({"streaminsight.io/engine": "probe"}))
            rig.informer.refresh()
            status, answer = clear_history(rig.cfg, rig.cache, LegacyClient(rig.cfg.legacy_url), "b", True)
            self.assertEqual(status, 501)
        finally:
            rig.close()


if __name__ == "__main__":
    unittest.main()
