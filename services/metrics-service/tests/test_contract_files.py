"""The contract files exist, parse, and the messages the bridge and the probe produce are accepted by the consumer schema (no database)."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
ROOT = HERE.parent.parent


def schema_check(instance, schema, path="$"):
    """The JSON Schema subset used by api/events/*.schema.json (type, const, enum, required, properties, pattern, minLength, allOf/if/then)."""
    import re
    errors = []
    types = {"string": str, "integer": int, "number": (int, float), "object": dict, "array": list, "boolean": bool, "null": type(None)}
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        if not any(isinstance(instance, types[n]) and not (n in ("integer", "number") and isinstance(instance, bool)) for n in names):
            return [f"{path}: expected {names}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: const")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: enum")
    if "pattern" in schema and isinstance(instance, str) and not re.search(schema["pattern"], instance):
        errors.append(f"{path}: pattern")
    if "minLength" in schema and isinstance(instance, str) and len(instance) < schema["minLength"]:
        errors.append(f"{path}: minLength")
    if isinstance(instance, dict):
        errors += [f"{path}: missing {k}" for k in schema.get("required", []) if k not in instance]
        for k, sub in schema.get("properties", {}).items():
            if k in instance:
                errors += schema_check(instance[k], sub, f"{path}.{k}")
    for sub in schema.get("allOf", []):
        if not schema_check(instance, sub["if"], path):
            errors += schema_check(instance, sub["then"], path)
    return errors


class Contracts(unittest.TestCase):
    def test_files_parse(self):
        for name in ("telemetry.consumer.schema.json", "resync.request.schema.json"):
            self.assertIn("title", json.loads((HERE / "api" / "events" / name).read_text()))
        text = (HERE / "api" / "openapi.yaml").read_text()
        for path in ("/api/streams/{id}/series", "/api/metrics", "/api/channels/history", "/api/link-loss", "/api/learn-normal/{id}", "/v1/metrics/stats", "/v1/admin/purge"):
            self.assertIn(path, text)
        try:
            import yaml
            self.assertEqual(yaml.safe_load(text)["openapi"], "3.0.3")
        except ImportError:
            pass

    def test_bridge_and_probe_examples_are_accepted_by_the_consumer_schema(self):
        consumer = json.loads((HERE / "api" / "events" / "telemetry.consumer.schema.json").read_text())
        row = {"ts": 1.0, "bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0}
        good = [
            {"schema": "si.telemetry.sample", "v": 1, "id": "x", "ts": 1.0, "source_id": "A", "producer": "probe-worker@1",
             "data": {"origin": "probe", "shadow": False, "active": True, "boot": "b", "row": row, "srt": None}},
            {"schema": "si.telemetry.sample", "v": 1, "id": "x", "ts": 1.0, "source_id": "A", "producer": "legacy-bridge@1.2.0",
             "data": {"origin": "legacy", "shadow": False, "active": True, "row": row}},
            {"schema": "si.telemetry.pid", "v": 1, "id": "x", "ts": 1.0, "source_id": "A", "producer": "probe-worker@1",
             "data": {"origin": "probe", "ts": 1.0, "rates": {"256": 1.0}}},
        ]
        for m in good:
            self.assertEqual(schema_check(m, consumer), [], m["schema"])
        bad = [{**good[0], "producer": "evil@1"}, {**good[0], "v": 2}, {**good[0], "source_id": ""},
               {"schema": "si.telemetry.sync", "v": 1, "id": "x", "ts": 1.0, "source_id": "legacy-core", "producer": "probe-worker@1", "data": {"origin": "legacy"}}]
        for m in bad:
            self.assertNotEqual(schema_check(m, consumer), [], m)

    def test_bridge_schemas_exist_for_every_message_kind(self):
        if not (ROOT / "services" / "legacy-bridge").is_dir():
            self.skipTest("services/legacy-bridge is not in this tree (in-image run)")
        for kind in ("sample", "pid", "srt", "sync"):
            self.assertTrue((ROOT / "services" / "legacy-bridge" / "api" / "events" / f"telemetry.{kind}.schema.json").exists())


if __name__ == "__main__":
    unittest.main()
