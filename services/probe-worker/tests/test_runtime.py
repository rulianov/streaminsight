"""The whole pod in one process tree: the real `Runtime` (unmodified ProcessWorker + a spawned receiver child), real UDP, the fake NATS server,
stub ts-analysis / media-catalog. Covers telemetry, KV state, every command on the wire, RECEIVER_RESTART (3 cases), graceful stop, outages,
the disk ring through the real spawn, and the passphrase canary."""
from __future__ import annotations

import json
import os
import signal
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from probe_worker.app import Runtime
from probe_worker.config import Settings, load
from probe_worker.crmap import cr_name

from .fake_nats import FakeNats
from .helpers import HttpStub, datagram, wait_until
from .sigprobe import needs_child_signals
from .test_wire import Requester

CANARY = "Canary-Passphrase-7f3a9c1e"


class Harness:
    def __init__(self, spec_extra: dict | None = None, env: dict | None = None, nats: FakeNats | None = None, run_dir: Path | None = None,
                 passphrase: str | None = None, tmp: tempfile.TemporaryDirectory | None = None, source_id: str = "la") -> None:
        self.tmp = tmp or tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.own_nats = nats is None
        self.nats = nats or FakeNats()
        self.http = HttpStub()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.source_id = source_id
        spec = {"sourceId": source_id, "displayName": source_id.upper(), "url": f"udp://127.0.0.1:{self.port}", "interface": "", "enabled": True,
                "captureSeconds": 10, "limits": {}, "link": {"mode": "caller"}, **(spec_extra or {})}
        (root / "spec").mkdir(exist_ok=True)
        (root / "spec" / "spec.json").write_text(json.dumps(spec))
        if passphrase is not None:
            (root / "spec" / "passphrase").write_text(passphrase + "\n")
        self.cr = cr_name(source_id)
        self.run_dir = run_dir or root / "run"
        values = {"PROBE_SPEC_FILE": str(root / "spec" / "spec.json"), "PROBE_SOURCE_NAME": self.cr, "POD_NAME": f"probe-{self.cr}", "POD_UID": "uid-1",
                  "NODE_NAME": "node-1", "PROBE_NATS_URL": self.nats.url, "PROBE_CAPTURE_DIR": str(root / "captures"), "PROBE_RUN_DIR": str(self.run_dir),
                  "PROBE_STATE_INTERVAL_S": "0.3", "PROBE_TS_ANALYSIS_URL": self.http.url, "PROBE_CATALOG_URL": self.http.url,
                  "PROBE_THUMBNAIL_SLOTS": "1", "PROBE_RING_DIR": str(root / "ring"), **(env or {})}
        self.captures = root / "captures"
        self.cfg = load(Settings.from_env(values))
        self.rt = Runtime(self.cfg)
        self.stop_sending = threading.Event()
        self.threads: list[threading.Thread] = []
        self.requester: Requester | None = None

    # ------------------------------------------------------------------
    def start(self, send: bool = True, skip_at: int | None = None) -> "Harness":
        self.rt.start()
        loop = threading.Thread(target=self._loop, daemon=True)
        loop.start()
        self.threads.append(loop)
        if send:
            self.send(skip_at)
        return self

    def _loop(self) -> None:
        while not self.rt.stop_event.wait(0.25):
            self.rt.tick()

    def send(self, skip_at: int | None = None) -> None:
        def run() -> None:
            sequence = 0
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                while not self.stop_sending.is_set():
                    if sequence == skip_at:
                        sequence += 11                                    # a gap in the RTP sequence = packet loss
                    sender.sendto(datagram(sequence, 256), ("127.0.0.1", self.port))
                    sequence += 1
                    self.stop_sending.wait(0.002)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)

    def wait_running(self, timeout: float = 25.0) -> None:
        wait_until(lambda: (self.rt.worker.state()["status"] == "running" and self.rt.worker.state()["metrics"].get("rtp_packets", 0) > 300),
                   timeout=timeout, what="receiver running")

    def kv(self) -> dict[str, Any] | None:
        entry = self.nats.kv_last.get(f"$KV.{self.cfg.settings.kv_bucket}.{self.cr}")
        return json.loads(entry[1]) if entry else None

    def alarms(self) -> list[dict[str, Any]]:
        return self.nats.docs("si.v1.alarm.")

    def samples(self) -> list[dict[str, Any]]:
        return self.nats.docs("si.v1.telemetry.sample.")

    def command(self, verb: str, args: dict | None = None, timeout: float = 10.0):
        if self.requester is None:
            self.requester = Requester(self.nats.url)
        return self.requester.request(f"si.v1.probe.cmd.{self.source_id}.{verb}", {"v": 1, "args": args or {}},
                                      {"Si-Request-Id": "t", "Si-Timeout-Ms": str(int(timeout * 1000))}, timeout)

    def result(self, verb: str, args: dict | None = None, timeout: float = 10.0) -> Any:
        doc = json.loads(self.command(verb, args, timeout).data)
        assert doc["ok"], doc
        return doc["result"]

    def stop(self) -> None:
        self.stop_sending.set()
        if self.requester is not None:
            self.requester.close()
            self.requester = None
        self.rt.stop()
        for thread in self.threads:
            thread.join(2)

    def close(self) -> None:
        self.stop()
        self.http.close()
        if self.own_nats:
            self.nats.close()
        self.tmp.cleanup()


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = Harness(passphrase=CANARY, spec_extra={"link": {"mode": "caller", "passphraseSecretRef": {"name": "ls-la-pass"}}}).start()
        cls.h.wait_running()

    @classmethod
    def tearDownClass(cls):
        cls.h.close()

    def test_01_telemetry_state_and_envelopes(self):
        h = self.h
        wait_until(lambda: len(h.samples()) >= 3 and h.kv() is not None, what="samples and KV state", timeout=15)
        doc = h.samples()[-1]
        self.assertEqual((doc["schema"], doc["source_id"], doc["producer"].split("@")[0]), ("si.telemetry.sample", "la", "probe-worker"))
        data = doc["data"]
        self.assertEqual((data["origin"], data["shadow"], data["active"], data["pod"], data["node"]), ("probe", True, True, f"probe-{h.cr}", "node-1"))
        self.assertGreater(data["row"]["bitrate_bps"], 0)
        self.assertGreater(data["row"]["packets"], 0)
        self.assertEqual(data["row"]["cc_errors"], 0)
        self.assertIn(data["status"], ("running", "unresponsive"))
        # 1 Hz: consecutive sequence numbers of one boot, ids unique
        seqs = [s["data"]["seq"] for s in h.samples()]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertTrue(all(m["headers"]["Si-Shadow"] == "true" for m in h.nats.messages("si.v1.telemetry.")))
        ids = [m["msg_id"] for m in h.nats.messages("si.v1.telemetry.")]
        self.assertEqual(len(ids), len(set(ids)))
        state = h.kv()
        from .jsonschema_lite import validate
        schema = json.loads((Path(__file__).resolve().parents[1] / "api" / "events" / "state.kv.schema.json").read_text())
        self.assertEqual(validate(state, schema), [])
        self.assertEqual(validate(h.samples()[-1], json.loads((Path(__file__).resolve().parents[1] / "api" / "events" / "telemetry.sample.schema.json").read_text())), [])
        self.assertLess(len(h.nats.messages("$KV.")[-1]["payload"]), 64 * 1024)
        self.assertEqual((state["status"], state["shadow"], state["active"], state["engine_hint"], state["cr_name"]), ("running", True, True, "probe", h.cr))
        self.assertEqual((state["pod_uid"], state["boot"]), ("uid-1", h.rt.ident.boot))
        self.assertTrue(state["passphrase_set"])
        self.assertNotIn("passphrase", state)
        self.assertGreater(state["rcvbuf_bytes"] or 0, 0)
        self.assertEqual(h.nats.messages("$KV.")[0]["subject"], f"$KV.SOURCE_STATE_SHADOW.{h.cr}")

    def test_02_pid_rates_arrive_once_a_minute_or_on_demand(self):
        # pid rates are published by the child once per minute (monitor.py:996-1005); here only the wiring is checked
        self.h.rt.store.pid_metrics("la", time.time(), {256: 1.0})
        wait_until(lambda: self.h.nats.messages("si.v1.telemetry.pid."), what="pid message")

    def test_03_state_and_pidstats_commands(self):
        h = self.h
        state = h.result("state")
        self.assertEqual((state["status"], state["id"], state["name"]), ("running", "la", "LA"))
        self.assertNotIn("passphrase", state)
        stats = h.result("pidstats", {"seconds": 30})
        self.assertGreater(stats["samples"], 0)

    def test_04_capture_returns_path_and_analysis_id_and_writes_metadata(self):
        h = self.h
        h.http.requests.clear()
        out = h.result("capture", {"meta": {"title": "Cap", "reference": "R1", "description": "d"}, "analyze": True})
        path = Path(out["path"])
        self.assertEqual(path.parent, h.captures)
        self.assertGreater(path.stat().st_size, 0)
        self.assertEqual(path.stat().st_size % 188, 0)
        self.assertIsInstance(out["analysis_id"], int)
        puts = [r for r in h.http.requests if r[0] == "PUT"]
        posts = [r for r in h.http.requests if r[0] == "POST"]
        self.assertEqual(posts[0][1:], ("/v1/analyses", {"path": str(path)}))
        self.assertEqual(puts[0][1], "/v1/files/meta")
        self.assertEqual(puts[0][2], {"path": str(path.resolve()), "title": "Cap", "reference": "R1", "description": "d",
                                      "source": "Rolling buffer snapshot of input LA (la)"})

    def test_05_thumbnail_returns_a_reply(self):
        msg = self.h.command("thumbnail", timeout=8)
        if msg.headers and "Si-Content-Type" in msg.headers:
            self.assertEqual(msg.headers["Si-Content-Type"], "image/jpeg")
        else:
            doc = json.loads(msg.data)
            self.assertTrue(doc["ok"])
            self.assertIn("eligible", doc["result"])

    def test_06_recording_start_in_use_stop_and_analysis_callback(self):
        h = self.h
        h.http.requests.clear()
        started = h.result("record_start", {"duration_s": None, "include_buffer": True, "analyze": True, "meta": {"title": "Rec", "reference": "", "description": ""}})
        path = started["path"]
        self.assertEqual(h.result("in_use", {"path": path}), {"in_use": True, "reason": "stop the active recording before deleting it"})
        err = json.loads(h.command("record_start", {"duration_s": None, "include_buffer": False, "analyze": False, "meta": None}).data)
        self.assertEqual(err, {"ok": False, "status": 400, "error": "a recording is already running on this input"})
        wait_until(lambda: Path(path).exists() and Path(path).stat().st_size > 0, what="recording file")
        finished = h.result("record_stop")
        self.assertEqual(finished["path"], path)
        self.assertGreater(Path(path).stat().st_size, 0)
        self.assertEqual(h.result("in_use", {"path": path}), {"in_use": False, "reason": ""})
        self.assertEqual(json.loads(h.command("record_stop").data), {"ok": False, "status": 400, "error": "no recording is running on this input"})
        # the analysis id comes back from ts-analysis through the supervisor and lands in last_recording
        wait_until(lambda: (h.rt.worker.state().get("last_recording") or {}).get("analysis_id") is not None, what="analysis id", timeout=10)
        self.assertEqual([r[1] for r in h.http.requests if r[0] == "POST"], ["/v1/analyses"])
        self.assertEqual([r[2]["source"] for r in h.http.requests if r[0] == "PUT"], ["Live recording of input LA (la)"])

    def test_07_trigger_arm_disarm(self):
        h = self.h
        armed = h.result("trigger_arm", {"spec": {"stream_id": "la", "packet_loss": True, "pre_s": 1, "post_s": 1, "analyze": False, "rearm": False,
                                                   "meta": {"title": "TT", "reference": "R", "description": "D"}}})
        self.assertTrue(armed)
        self.assertEqual(h.rt.worker.trigger_meta["input"], "LA (la)")
        h.result("trigger_disarm")                                  # {"ok": true, "result": <the value legacy puts under "trigger">}
        wait_until(lambda: h.rt.worker.state()["trigger"] is None, what="disarmed")

    def test_08_history_verbs(self):
        h = self.h
        self.assertIn("samples", h.result("bitrate_history", {"seconds": 60}))
        self.assertEqual(json.loads(h.command("srt_report").data),                      # a UDP input: legacy's own text, status 400
                         {"ok": False, "status": 400, "error": "this input is not an SRT or RIST input"})
        self.assertEqual(h.result("clear_history"), {"deleted": {}})

    def test_09_unknown_and_invalid_requests(self):
        h = self.h
        self.assertEqual(json.loads(h.command("nope").data)["status"], 404)

    def test_99_the_passphrase_canary_is_nowhere(self):
        h = self.h
        self.assertTrue(h.cfg.legacy["passphrase"] == CANARY)                      # the receiver does get it
        blobs = [m["payload"] for m in h.nats.published] + [json.dumps(h.http.requests).encode(), json.dumps(h.rt.worker.state(), default=str).encode(),
                                                            json.dumps(h.rt.state_value(), default=str).encode(), repr(h.cfg.public()).encode()]
        for blob in blobs:
            self.assertNotIn(CANARY.encode(), blob)
        self.assertNotIn(CANARY, repr(h.rt.worker.snapshot))


class CrashAndStopTests(unittest.TestCase):
    @needs_child_signals
    def test_receiver_crash_raises_receiver_restart_and_recovers(self):
        h = Harness().start()
        try:
            h.wait_running()
            wait_until(lambda: h.kv() is not None)
            old_pid = h.rt.worker.state()["receiver_pid"]
            killed = time.monotonic()
            os.kill(old_pid, signal.SIGKILL)
            wait_until(lambda: any(a["data"]["code"] == "RECEIVER_RESTART" for a in h.alarms()), timeout=20, what="RECEIVER_RESTART")
            alarm = [a for a in h.alarms() if a["data"]["code"] == "RECEIVER_RESTART"][0]["data"]
            self.assertEqual((alarm["priority"], alarm["message"].startswith("Receiver exited (-9);"), alarm["message"].endswith("restarting. Live counters and buffers reset.")),
                             (1, True, True))
            self.assertEqual((alarm["origin"], alarm["shadow"], alarm["active"]), ("probe", True, True))
            wait_until(lambda: h.rt.worker.state()["receiver_pid"] not in (None, old_pid) and h.rt.worker.state()["status"] == "running", timeout=20, what="running again")
            self.assertLess(time.monotonic() - killed, 20)
            seq_before = h.samples()[-1]["data"]["seq"]
            wait_until(lambda: h.samples()[-1]["data"]["seq"] > seq_before + 2, what="telemetry continues")
            self.assertEqual(h.rt.worker.state()["receiver_restarts"], 1)
        finally:
            h.close()

    def test_graceful_stop_raises_no_alarm_and_publishes_stopped(self):
        h = Harness().start()
        try:
            h.wait_running()
            wait_until(lambda: h.kv() is not None)
            alarms_before = len(h.alarms())
            h.stop()
            self.assertEqual(h.kv()["status"], "stopped")
            self.assertEqual([a for a in h.alarms() if a["data"]["code"] == "RECEIVER_RESTART"], [])
            self.assertEqual(len(h.alarms()), alarms_before)
            self.assertFalse(h.rt.worker.is_alive())
            self.assertEqual(h.rt.worker.restarts, 0)
            self.assertEqual(h.rt.bus.pending(), 0)
        finally:
            h.close()

    def test_stop_finishes_and_flushes_a_running_recording(self):
        h = Harness().start()
        try:
            h.wait_running()
            wait_until(lambda: h.rt.bus.connected and h.rt._helpers and not h.rt._helpers[-1].is_alive(), what="subscribed")
            path = h.result("record_start", {"duration_s": None, "include_buffer": True, "analyze": False, "meta": None})["path"]
            wait_until(lambda: Path(path).exists())
            time.sleep(0.5)
            h.stop()
            self.assertGreater(Path(path).stat().st_size, 0)
            self.assertEqual(Path(path).stat().st_size % 188, 0)
            self.assertEqual(h.kv()["status"], "stopped")
        finally:
            h.close()


class PortedBaselineTests(unittest.TestCase):
    """tests/test_receivers.py::test_loss_trigger_capture_and_analysis_callback, on the probe: same trigger, the analysis id now comes
    from ts-analysis, the triggered recording's metadata goes to media-catalog (design 4, gate C)."""

    def test_loss_trigger_capture_metadata_and_analysis_callback(self):
        h = Harness().start(send=False)
        try:
            wait_until(lambda: h.rt.worker.state()["status"] == "running", timeout=25, what="running")
            wait_until(lambda: h.rt.bus.connected and h.rt._helpers and not h.rt._helpers[-1].is_alive(), what="subscribed")
            h.result("trigger_arm", {"spec": {"stream_id": "la", "packet_loss": True, "pre_s": 1, "post_s": 1, "analyze": True, "rearm": False,
                                               "meta": {"title": "Loss", "reference": "L-1", "description": "auto"}}})
            h.send(skip_at=400)
            wait_until(lambda: (h.rt.worker.state().get("last_recording") or {}).get("analysis_id") is not None, timeout=25, what="triggered recording analysed")
            recording = h.rt.worker.state()["last_recording"]
            self.assertEqual(recording["kind"], "trigger")
            self.assertGreater(Path(recording["path"]).stat().st_size, 0)
            self.assertIsInstance(recording["analysis_id"], int)
            self.assertIsNone(h.rt.worker.state()["trigger"])                         # rearm=false: the trigger is spent
            puts = [r for r in h.http.requests if r[0] == "PUT"]
            self.assertEqual(len(puts), 1)
            body = puts[0][2]
            self.assertEqual((body["path"], body["title"], body["reference"], body["description"]), (str(Path(recording["path"]).resolve()), "Loss", "L-1", "auto"))
            self.assertRegex(body["source"], r"^Triggered capture \(.+\) of input LA \(la\)$")
            self.assertEqual([r[2] for r in h.http.requests if r[0] == "POST"], [{"path": recording["path"]}])
        finally:
            h.close()


class RestartDetectionTests(unittest.TestCase):
    def test_container_restart_in_the_same_pod_raises_the_alarm(self):
        tmp = tempfile.TemporaryDirectory()
        nats = FakeNats()
        first = Harness(nats=nats, tmp=tmp).start(send=False)
        try:
            wait_until(lambda: first.kv() is not None, timeout=20)
            self.assertEqual([a for a in first.alarms() if a["data"]["code"] == "RECEIVER_RESTART"], [])       # first start: no alarm
            first.stop()
            second = Harness(nats=nats, tmp=tmp, run_dir=first.run_dir)                                           # same Memory emptyDir
            second.start(send=False)
            try:
                wait_until(lambda: any(a["data"]["code"] == "RECEIVER_RESTART" for a in second.alarms()), timeout=20, what="restart alarm")
                alarm = [a for a in second.alarms() if a["data"]["code"] == "RECEIVER_RESTART"][0]["data"]
                self.assertIn("Receiver exited (container restart 1); ", alarm["message"])
                self.assertEqual(len([a for a in second.alarms() if a["data"]["code"] == "RECEIVER_RESTART"]), 1)    # not twice (case 3 is skipped)
            finally:
                second.stop()
                second.http.close()
        finally:
            first.http.close()
            nats.close()
            tmp.cleanup()

    def start_with_previous(self, previous: dict | None, env: dict | None = None) -> list[dict]:
        nats = FakeNats()
        h = Harness(nats=nats, env=env)
        if previous is not None:
            value = {"published_at": time.time() - 3, "pod_uid": "uid-OLD", "boot": "old", "status": "running", **previous}
            nats.kv_last[f"$KV.SOURCE_STATE_SHADOW.{h.cr}"] = (1, json.dumps(value).encode())
        h.start(send=False)
        try:
            wait_until(lambda: h.kv() is not None and h.kv().get("pod_uid") == "uid-1", timeout=20, what="state published")
            time.sleep(1.0)
            return [a["data"] for a in h.alarms() if a["data"]["code"] == "RECEIVER_RESTART"]
        finally:
            h.close()
            nats.close()

    def test_pod_replaced_young_entry_raises(self):
        alarms = self.start_with_previous({})
        self.assertEqual(len(alarms), 1)
        self.assertEqual(alarms[0]["message"], "Receiver exited (pod replaced); unexpected exit; restarting. Live counters and buffers reset.")

    def test_pod_replaced_stopped_old_or_missing_entry_does_not(self):
        self.assertEqual(self.start_with_previous({"status": "stopped"}), [])
        self.assertEqual(self.start_with_previous({"published_at": time.time() - 120}), [])
        self.assertEqual(self.start_with_previous(None), [])

    def test_an_inactive_probe_raises_nothing(self):
        self.assertEqual(self.start_with_previous({}, env={"PROBE_ACTIVE": "false"}), [])


class InactiveAndOutageTests(unittest.TestCase):
    @needs_child_signals
    def test_inactive_probe_does_not_subscribe_or_publish_alarms_but_publishes_telemetry(self):
        h = Harness(env={"PROBE_ACTIVE": "false"}).start()
        try:
            h.wait_running()
            wait_until(lambda: h.samples() and h.kv() is not None)
            import nats.errors as errors
            with self.assertRaises(errors.NoRespondersError):
                h.command("state", timeout=2)
            os.kill(h.rt.worker.state()["receiver_pid"], signal.SIGKILL)
            wait_until(lambda: h.rt.worker.restarts == 1, timeout=20)
            time.sleep(0.5)
            self.assertEqual(h.alarms(), [])
            self.assertFalse(h.samples()[-1]["data"]["active"])
            self.assertFalse(h.kv()["active"])
            self.assertGreater(h.rt.store.suppressed_events, 0)
        finally:
            h.close()

    def test_a_second_active_pod_is_detected_and_not_subscribed(self):
        nats = FakeNats()
        first = Harness(nats=nats).start(send=False)
        try:
            wait_until(lambda: first.rt.bus.connected and first.rt._helpers and not first.rt._helpers[-1].is_alive(), timeout=20, what="first subscribed")
            self.assertEqual(first.result("state")["id"], "la")
            second = Harness(nats=nats, tmp=None)
            second.start(send=False)
            try:
                time.sleep(2.0)
                self.assertTrue(second.rt._helpers[-1].is_alive(), "the duplicate keeps retrying instead of subscribing")
                self.assertIsNone(second.rt.bus._sub)
            finally:
                second.stop()
                second.http.close()
                second.tmp.cleanup()
        finally:
            first.close()
            nats.close()

    def test_receiving_starts_before_nats_is_reachable_and_telemetry_follows(self):
        nats = FakeNats()
        nats.stop()
        h = Harness(nats=nats).start()
        try:
            started = time.monotonic()
            h.wait_running(timeout=20)
            self.assertLess(time.monotonic() - started, 15)
            self.assertEqual(nats.messages(), [])
            nats.restart()
            wait_until(lambda: nats.messages("si.v1.telemetry.sample."), timeout=20, what="telemetry after the server appeared")
            wait_until(lambda: h.kv() is not None, timeout=10)
        finally:
            h.close()
            nats.close()

    def test_an_outage_while_running_costs_drops_not_reception(self):
        nats = FakeNats()
        h = Harness(nats=nats).start()
        try:
            h.wait_running()
            wait_until(lambda: len(h.samples()) >= 2)
            nats.stop()
            restarts = h.rt.worker.restarts
            time.sleep(3)
            self.assertEqual(h.rt.worker.state()["status"], "running")
            self.assertEqual(h.rt.worker.restarts, restarts)
            nats.restart()
            before = len(h.samples())
            wait_until(lambda: len(h.samples()) > before + 2, timeout=20, what="telemetry resumes")
        finally:
            h.close()
            nats.close()


class DependencyFailureTests(unittest.TestCase):
    def test_ts_analysis_down_gives_a_null_analysis_id_quickly_and_catalog_down_a_counted_failure(self):
        h = Harness().start()
        try:
            h.wait_running()
            wait_until(lambda: h.rt.bus.connected and h.rt._helpers and not h.rt._helpers[-1].is_alive(), what="subscribed")
            h.http.fail = True
            started = time.monotonic()
            out = h.result("capture", {"meta": {"title": "x"}, "analyze": True})
            self.assertLess(time.monotonic() - started, 4)
            self.assertIsNone(out["analysis_id"])
            self.assertGreater(Path(out["path"]).stat().st_size, 0)
            self.assertEqual(h.rt.store.meta_failures, 1)
            self.assertEqual(h.rt.manager.analysis_failures, 1)
            wait_until(lambda: h.kv() and h.kv().get("probe_meta_failures") == 1, what="counter in the state")
            self.assertEqual(h.kv()["analysis_failures"], 1)
        finally:
            h.close()


class DiskRingThroughSpawnTests(unittest.TestCase):
    def test_the_child_uses_the_disk_ring_and_captures_whole_ts_packets(self):
        h = Harness(spec_extra={"ringBuffer": "disk"}).start()
        try:
            h.wait_running()
            ring = Path(h.tmp.name) / "ring"
            wait_until(lambda: list(ring.glob("seg-*.bin")), what="segment files")
            wait_until(lambda: h.rt.worker.state().get("buffer_seconds", 0) > 1, what="buffer_seconds from the disk ring")
            wait_until(lambda: h.kv() is not None)
            out = h.result("capture", {"meta": None, "analyze": False})
            size = Path(out["path"]).stat().st_size
            self.assertGreater(size, 100_000)
            self.assertEqual(size % 188, 0)
            self.assertLessEqual(size, h.cfg.legacy["capture_seconds"] * 1000 * 7 * 188 * 1.1)       # about 10 s of 500 datagrams/s x 7 packets
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main()
