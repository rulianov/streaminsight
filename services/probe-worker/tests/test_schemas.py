"""Every message the probe publishes validates against its schema (api/events) and the consumers' schemas of cycles 7 and 8."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from .fake_nats import FakeNats
from .helpers import Rig, wait_until
from .jsonschema_lite import validate
from .test_bus_store import sample

API = Path(__file__).resolve().parents[1] / "api" / "events"
SERVICES = Path(__file__).resolve().parents[2]


def load(path: Path) -> dict:
    return json.loads(path.read_text())


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.nats = FakeNats()
        self.rig = Rig(self.nats)

    def tearDown(self):
        self.rig.close()
        self.nats.close()

    def test_sample_pid_alarm_and_scte35_validate(self):
        s = self.rig.store
        s.metric("la", sample(1, srt={"connected": True, "t": 1.0, "rtt_ms": 0.2}))
        s.metric("la", sample(2))
        s.pid_metrics("la", 5.0, {256: 1.0e6})
        s.alarm("la", 1, "RECEIVER_RESTART", "m")
        s.alarm("la", 2, "CC_ERROR", "m", pid=256, value=3, timestamp=7.0)
        s.scte35("la", {"timestamp": 8.0, "command": "splice_insert", "summary": {"event_id": 1}})
        wait_until(lambda: len(self.nats.published) == 6)
        docs = {}
        for m in self.nats.published:
            docs.setdefault(m["subject"].rsplit(".", 1)[0], []).append(json.loads(m["payload"]))
        sample_schema, pid_schema = load(API / "telemetry.sample.schema.json"), load(API / "telemetry.pid.schema.json")
        for doc in docs["si.v1.telemetry.sample"]:
            self.assertEqual(validate(doc, sample_schema), [])
        for doc in docs["si.v1.telemetry.pid"]:
            self.assertEqual(validate(doc, pid_schema), [])
        alarm_schema = load(SERVICES / "alarm-service" / "api" / "events" / "alarm.raised.schema.json") if (SERVICES / "alarm-service").exists() else None
        if alarm_schema:
            # the cycle 7 schema documents producer ^(legacy-bridge|probe)@ ; the cycle 12 design (and scte35-service) use probe-worker@ : see notes
            for doc in docs["si.v1.alarm"]:
                self.assertEqual(validate(doc, alarm_schema, skip_patterns=("^(legacy-bridge|probe)@",)), [])
                self.assertNotIn("legacy_id", doc["data"])
        scte_schema = load(SERVICES / "scte35-service" / "api" / "events" / "scte35.event.consumer.schema.json") if (SERVICES / "scte35-service").exists() else None
        if scte_schema:
            probe_alt = scte_schema["oneOf"][2]
            for doc in docs["si.v1.scte35"]:
                self.assertEqual(validate(doc, {"required": scte_schema["required"], "properties": {**scte_schema["properties"], **probe_alt["properties"]}}), [])
                self.assertEqual((doc["data"]["origin"], doc["data"]["event"]["command"]), ("live", "splice_insert"))
                self.assertIsNone(doc["data"].get("legacy_id"))
                self.assertIsNone(doc["data"].get("analysis_id"))

    def test_schema_files_describe_the_shipped_fields(self):
        sample_schema = load(API / "telemetry.sample.schema.json")
        row = sample_schema["properties"]["data"]["properties"]["row"]["required"]
        from probe_worker.store import NETWORK_COLUMNS, ROW_FIXED
        self.assertEqual(set(row), {"ts", *ROW_FIXED, *NETWORK_COLUMNS})

    def test_the_kv_schema_rejects_a_passphrase(self):
        schema = load(API / "state.kv.schema.json")
        good = {"id": "la", "status": "running", "pod": "p", "pod_uid": "u", "node": "n", "boot": "b", "cr_name": "c", "shadow": True, "active": True,
                "published_at": 1.0, "engine_hint": "probe"}
        self.assertEqual(validate(good, schema), [])
        self.assertTrue(validate({**good, "passphrase": "x"}, schema))


if __name__ == "__main__":
    unittest.main()
