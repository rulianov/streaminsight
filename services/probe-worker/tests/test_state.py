"""KV value encoding: the 64 KiB cap, the stopped value, the change signature."""
from __future__ import annotations

import json
import unittest

from probe_worker.app import KV_MAX_BYTES, Runtime

from .stubs import StubWorker
from .test_config import Dir, spec


class StateEncodingTests(unittest.TestCase):
    def setUp(self):
        self.d = Dir(spec(), PROBE_SOURCE_NAME="ls-la-0123456789", POD_UID="uid-9", POD_NAME="probe-x", NODE_NAME="n1")
        self.rt = Runtime(self.d.load(), clock=lambda: 123.0)
        self.rt.worker = StubWorker("la", "/nonexistent")

    def tearDown(self):
        self.d.close()

    def test_small_state_is_untouched_and_carries_the_probe_fields(self):
        state = self.rt.state_value()
        raw = self.rt.encode_state(state)
        decoded = json.loads(raw)
        self.assertNotIn("truncated", decoded)
        self.assertEqual((decoded["pod"], decoded["pod_uid"], decoded["node"], decoded["shadow"], decoded["active"], decoded["published_at"],
                          decoded["engine_hint"], decoded["cr_name"]), ("probe-x", "uid-9", "n1", True, True, 123.0, "probe", "ls-la-0123456789"))

    def test_an_mpts_with_many_pids_is_trimmed_below_64_kib(self):
        state = self.rt.state_value()
        state["metrics"] = {"bitrate_bps": 1e6, "pid_packets": {str(p): p for p in range(8000)}, "pes_timing": {str(p): {"a": "x" * 40} for p in range(1500)}}
        state["pid_names"] = {str(p): "name" * 5 for p in range(3000)}
        self.assertGreater(len(json.dumps(state)), KV_MAX_BYTES)
        decoded = json.loads(self.rt.encode_state(state))
        self.assertTrue(decoded["truncated"])
        self.assertEqual(decoded["metrics"], {"bitrate_bps": 1e6})
        self.assertNotIn("pid_names", decoded)
        self.assertLess(len(self.rt.encode_state(state)), KV_MAX_BYTES)

    def test_a_state_that_stays_too_big_keeps_only_the_contract_fields(self):
        state = self.rt.state_value()
        state["service"] = {"v": 1, "state": "down", "samples": 12}       # 2.2.0: the channel status needs it
        state["last_recording"] = {"error": "x" * (2 * KV_MAX_BYTES)}
        decoded = json.loads(self.rt.encode_state(state))
        self.assertTrue(decoded["truncated"])
        self.assertLess(len(self.rt.encode_state(state)), KV_MAX_BYTES)
        for key in ("id", "status", "pod_uid", "cr_name", "shadow", "active", "published_at", "engine_hint"):
            self.assertIn(key, decoded)
        self.assertNotIn("last_recording", decoded)
        self.assertEqual(decoded["service"]["state"], "down")

    def big_state(self):
        state = self.rt.state_value()
        state["metrics"] = {"bitrate_bps": 1e6, "pid_packets": {str(p): p for p in range(8000)},
                            "pes_timing": {str(p): {"a": "x" * 40} for p in range(1500)}}
        state["pid_names"] = {str(p): "name" * 5 for p in range(3000)}
        return state

    def test_shadow_pods_publish_no_detail(self):
        decoded = json.loads(self.rt.encode_state(self.big_state()))
        self.assertNotIn("detail", decoded)
        self.assertIsNone(self.rt._detail)

    def test_primary_pod_moves_the_pid_detail_to_its_own_key(self):
        """cycle 23 C3: on a large MPTS the PID names and packet counts are not lost; they go to SOURCE_DETAIL/<cr name>."""
        from probe_worker.app import DETAIL_MAX_BYTES
        from .jsonschema_lite import validate
        from pathlib import Path
        d = Dir(spec(), PROBE_SOURCE_NAME="ls-la-0123456789", POD_UID="uid-9", POD_NAME="probe-x", NODE_NAME="n1", PROBE_SHADOW="0")
        try:
            rt = Runtime(d.load(), clock=lambda: 123.0)
            rt.worker = StubWorker("la", "/nonexistent")
            puts = []

            class Bus:
                drops = 0

                def put_state(self, bucket, key, payload):
                    puts.append(("state", bucket, key, payload))

                def put_detail(self, bucket, key, payload):
                    puts.append(("detail", bucket, key, payload))
            rt.bus = Bus()
            state = self.big_state()
            decoded = json.loads(rt.encode_state(state))
            self.assertLess(len(rt.encode_state(state)), KV_MAX_BYTES)
            self.assertEqual(decoded["detail"], {"bucket": "SOURCE_DETAIL", "key": "ls-la-0123456789", "published_at": 123.0})
            detail = json.loads(rt._detail)
            self.assertEqual((detail["pid_names"], detail["metrics"]["pid_packets"], detail["metrics"]["pes_timing"]),
                             (state["pid_names"], state["metrics"]["pid_packets"], state["metrics"]["pes_timing"]))
            root = Path(__file__).resolve().parents[1] / "api" / "events"
            self.assertEqual(validate(detail, json.loads((root / "detail.kv.schema.json").read_text())), [])
            self.assertEqual(validate(decoded, json.loads((root / "state.kv.schema.json").read_text())), [])
            # publish_state writes both, state first; a small state writes no detail
            rt.state_value = lambda stopped=False: self.big_state()
            rt.publish_state()
            self.assertEqual([(p[0], p[1], p[2]) for p in puts],
                             [("state", "SOURCE_STATE", "ls-la-0123456789"), ("detail", "SOURCE_DETAIL", "ls-la-0123456789")])
            rt.state_value = lambda stopped=False: {"id": "la", "published_at": 124.0}
            rt.publish_state()
            self.assertEqual(puts[-1][0], "state")
            self.assertEqual(len(puts), 3)
            # a huge detail drops pes_timing, then gives up
            state["metrics"]["pes_timing"] = {str(p): {"a": "x" * 1000} for p in range(1000)}
            rt.encode_state(state)
            detail = json.loads(rt._detail)
            self.assertTrue(detail["truncated"])
            self.assertNotIn("pes_timing", detail["metrics"])
            state["pid_names"] = {str(p): "n" * 200 for p in range(DETAIL_MAX_BYTES // 150)}
            decoded = json.loads(rt.encode_state(state))
            self.assertIsNone(rt._detail)
            self.assertNotIn("detail", decoded)
        finally:
            d.close()

    def test_detail_can_be_switched_off(self):
        d = Dir(spec(), PROBE_SOURCE_NAME="ls-la-0123456789", POD_UID="u", POD_NAME="p", NODE_NAME="n", PROBE_SHADOW="0",
                PROBE_DETAIL_BUCKET="")
        try:
            rt = Runtime(d.load(), clock=lambda: 1.0)
            rt.worker = StubWorker("la", "/nonexistent")
            self.assertNotIn("detail", json.loads(rt.encode_state(self.big_state())))
        finally:
            d.close()

    def test_stopped_value(self):
        self.assertEqual(self.rt.state_value(stopped=True)["status"], "stopped")
        self.assertEqual(self.rt.state_value()["status"], "running")

    def test_signature_changes_on_status_recording_and_trigger(self):
        base = self.rt._signature({"status": "running", "recording": None, "trigger": None})
        self.assertNotEqual(base, self.rt._signature({"status": "restarting", "recording": None, "trigger": None}))
        self.assertNotEqual(base, self.rt._signature({"status": "running", "recording": {"path": "x"}, "trigger": None}))
        self.assertNotEqual(base, self.rt._signature({"status": "running", "recording": None, "trigger": {"armed": True}}))
        self.assertEqual(base, self.rt._signature({"status": "running", "recording": None, "trigger": None, "metrics": {"a": 1}}))


if __name__ == "__main__":
    unittest.main()
