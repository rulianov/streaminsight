"""The consumed event contracts (api/events/*.json): the schema files are valid JSON Schema documents, the fixtures the tests use satisfy their `required` lists, and the decoder
accepts exactly what the producers emit (alarm-service `recorded_event`, the health.event shape of legacy-bridge 1.3.0)."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from notification_service.dispatcher import BadEvent, decode_alarm, decode_health
from notification_service.nats_source import Delivered

from .fakes import health_event, recorded

API = Path(__file__).resolve().parents[1] / "api" / "events"


def schema(name: str) -> dict:
    return json.loads((API / name).read_text())


def missing(doc: dict, sch: dict) -> list[str]:
    out = [k for k in sch.get("required", []) if k not in doc]
    for key, sub in sch.get("properties", {}).items():
        if key in doc and isinstance(doc[key], dict) and sub.get("type") == "object":
            out += [f"{key}.{m}" for m in missing(doc[key], sub)]
        if "const" in sub and key in doc and doc[key] != sub["const"]:
            out.append(f"{key}!=const")
    return out


class OpenApi(unittest.TestCase):
    def test_openapi_is_valid_yaml_and_describes_email(self):
        try:
            import yaml
        except ImportError:                                           # pragma: no cover (PyYAML is not a runtime dependency of the image)
            self.skipTest("PyYAML not installed")
        doc = yaml.safe_load((API.parent / "openapi.yaml").read_text())
        self.assertEqual(doc["info"]["version"], (API.parents[1] / "VERSION").read_text().strip())
        self.assertIn("/api/notifications/preview", doc["paths"])
        self.assertIn("/api/notifications/test", doc["paths"])
        one_of = doc["components"]["schemas"]["Channel"]["oneOf"]
        self.assertEqual(len(one_of), 3)
        email = doc["components"]["schemas"]["ChannelEmail"]["properties"]
        for field in ("transport", "host", "password", "client_secret", "min_interval_s", "to", "tenant_id"):
            self.assertIn(field, email)
        self.assertTrue(email["password"]["writeOnly"] and email["client_secret"]["writeOnly"])
        for ref in one_of:                                            # every $ref resolves
            self.assertIn(ref["$ref"].rsplit("/", 1)[-1], doc["components"]["schemas"])


class Contracts(unittest.TestCase):
    def test_schemas_are_json_and_describe_the_subjects(self):
        for name in ("alarm.recorded.schema.json", "health.event.schema.json", "state.kv.schema.json"):
            sch = schema(name)
            self.assertEqual(sch["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIn("required", sch)
        self.assertIn("si.v1.health.event", schema("health.event.schema.json")["description"])

    def test_fixtures_satisfy_the_required_lists(self):
        self.assertEqual(missing(json.loads(recorded(1, 1.5)), schema("alarm.recorded.schema.json")), [])
        self.assertEqual(missing(json.loads(health_event(1.5, "warning", "DISK_LOW", "m")), schema("health.event.schema.json")), [])

    def test_alarm_decoder_maps_the_monolith_record(self):
        rec, key = decode_alarm(Delivered("si.v1.alarm.recorded", 7, recorded(42, 1700000000.25, stream="hbo", priority=2, code="PTS_error", message="m", pid=None, eid="E1")))
        self.assertEqual(rec, {"ts": 1700000000.25, "stream_id": "hbo", "priority": 2, "code": "PTS_error", "message": "m", "pid": None, "value": None,
                               "key": "a:42:1700000000.25"})
        self.assertEqual(key, "alarm:E1")

    def test_health_decoder_maps_the_monolith_record(self):
        rec, key = decode_health(Delivered("si.v1.health.event", 3, health_event(5.0, "critical", "OOM_KILL", "killed", source="kernel", eid="H1")))
        self.assertEqual(rec, {"ts": 5.0, "severity": "critical", "source": "kernel", "code": "OOM_KILL", "message": "killed", "key": "h:H1"})
        self.assertEqual(key, "health:H1")

    def test_malformed_events_are_bad_events(self):
        good = json.loads(recorded(1, 1.0))
        for mutate in (lambda d: d.update(v=2), lambda d: d.update(schema="si.alarm.raised"), lambda d: d.update(ts="x"), lambda d: d.update(source_id=5),
                       lambda d: d["data"].update(priority="1"), lambda d: d["data"].update(pid="256"), lambda d: d.pop("data"), lambda d: d["data"].pop("code")):
            doc = json.loads(json.dumps(good))
            mutate(doc)
            with self.assertRaises(BadEvent):
                decode_alarm(Delivered("s", 1, json.dumps(doc).encode()))
        for raw in (b"", b"[]", b"{", b"null"):
            with self.assertRaises(BadEvent):
                decode_alarm(Delivered("s", 1, raw))
            with self.assertRaises(BadEvent):
                decode_health(Delivered("s", 1, raw))

    def test_unknown_fields_are_ignored(self):
        doc = json.loads(recorded(1, 1.0))
        doc["future"] = {"x": 1}
        doc["data"]["future"] = [1]
        rec, _ = decode_alarm(Delivered("s", 1, json.dumps(doc).encode()))
        self.assertEqual(rec["code"], "CC_error")


if __name__ == "__main__":
    unittest.main()
