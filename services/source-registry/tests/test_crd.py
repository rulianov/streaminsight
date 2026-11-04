"""The CRD draft (deploy/source-registry/platform/livesources-crd.yaml) against what the code writes. A small structural-schema validator stands
in for the API server (no cluster, no jsonschema package): types, required, enum, min/maxLength, minimum, items, unknown-field pruning.
Skipped in the image (the deploy/ tree is not part of the build context)."""
from __future__ import annotations

import copy
import unittest
from pathlib import Path

import yaml

from source_registry.crmap import cr_body, from_spec, full_item, to_spec

from .helpers import stream

CRD = Path(__file__).resolve().parents[3] / "deploy" / "source-registry" / "platform" / "livesources-crd.yaml"
POLICY = CRD.with_name("source-secrets-guard.yaml")
needs_tree = unittest.skipUnless(CRD.exists(), "deploy/ tree not available (image build context)")


def validate(value, schema, path="") -> list[str]:
    errors: list[str] = []
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            return [f"{path}: not an object"]
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key}: required")
        for key, sub in value.items():
            if key in schema.get("properties", {}):
                errors += validate(sub, schema["properties"][key], f"{path}.{key}")
            elif path and not schema.get("x-kubernetes-preserve-unknown-fields"):
                errors.append(f"{path}.{key}: unknown field (the API server would prune it, losing data)")
    elif kind == "array":
        if not isinstance(value, list) or len(value) > schema.get("maxItems", 1 << 30):
            return [f"{path}: bad array"]
        for i, item in enumerate(value):
            errors += validate(item, schema["items"], f"{path}[{i}]")
    elif kind == "string":
        if not isinstance(value, str):
            return [f"{path}: not a string"]
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1 << 30):
            errors.append(f"{path}: length")
        if "enum" in schema and value not in schema["enum"]:
            errors.append(f"{path}: enum")
    elif kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return [f"{path}: not an integer ({value!r})"]
        if value < schema.get("minimum", -(1 << 63)):
            errors.append(f"{path}: minimum")
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return [f"{path}: not a number"]
    elif kind == "boolean":
        if not isinstance(value, bool):
            return [f"{path}: not a boolean"]
    return errors


@needs_tree
class CrdTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.crd = yaml.safe_load(CRD.read_text())
        cls.schema = cls.crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]

    def test_crd_basics(self):
        self.assertEqual(self.crd["metadata"]["name"], "livesources.streaminsight.io")
        version = self.crd["spec"]["versions"][0]
        self.assertEqual((version["name"], version["served"], version["storage"], version["subresources"]), ("v1alpha1", True, True, {"status": {}}))
        self.assertEqual(self.crd["spec"]["scope"], "Namespaced")
        self.assertEqual(self.crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["required"], ["spec"])

    def test_every_string_is_bounded_for_the_cel_cost_estimate(self):
        def walk(schema, path):
            if schema.get("type") == "string" and "enum" not in schema and "format" not in schema:
                self.assertIn("maxLength", schema, path)
            for key, sub in schema.get("properties", {}).items():
                walk(sub, f"{path}.{key}")
            if "items" in schema:
                walk(schema["items"], path + "[]")
        walk(self.schema["properties"]["spec"], "spec")
        self.assertEqual(self.schema["properties"]["spec"]["x-kubernetes-validations"][0]["rule"], "self.sourceId == oldSelf.sourceId")

    def test_what_the_code_writes_is_valid_and_complete(self):
        for extra in ({}, {"passphrase": "Secret_12345", "url": "srt://1.1.1.1:9", "encryption_bits": 128}, {"enabled": True, "interface": "bond0"},
                      {"link_mode": "listener", "url": "srt://:9000"}):
            item = full_item(stream("SPORTS2", **extra))
            body = cr_body(item, 3, "ns", "mgr", engine="legacy")
            self.assertEqual(validate(body, self.schema), [], extra)
            self.assertEqual(from_spec(body["spec"])["id"], "SPORTS2")

    def test_the_schema_catches_what_it_should(self):
        good = cr_body(full_item(stream("a")), 0, "ns", "mgr")
        bad = copy.deepcopy(good)
        del bad["spec"]["link"]
        self.assertIn(".spec.link: required", validate(bad, self.schema))
        bad = copy.deepcopy(good)
        bad["spec"]["link"]["mode"] = "rendezvous"
        self.assertIn(".spec.link.mode: enum", validate(bad, self.schema))
        bad = copy.deepcopy(good)
        bad["spec"]["captureSeconds"] = 30.5
        self.assertTrue(validate(bad, self.schema))
        bad = copy.deepcopy(good)
        bad["spec"]["surprise"] = 1
        self.assertTrue(validate(bad, self.schema))

    def test_status_schema_for_the_future_controller(self):
        status = {"phase": "Running", "reason": "", "podName": "p", "nodeName": "n", "probeClass": "cni", "listenAddress": "10.0.0.1:9000",
                  "image": "x", "observedGeneration": 4, "conditions": [{"type": "Ready", "status": "True", "message": "ok"}]}
        self.assertEqual(validate(status, self.schema["properties"]["status"], ".status"), [])
        self.assertTrue(validate({**status, "phase": "Exploding"}, self.schema["properties"]["status"], ".status"))


@needs_tree
class PolicyTests(unittest.TestCase):
    def test_policy_shape(self):
        docs = list(yaml.safe_load_all(POLICY.read_text()))
        policy, binding = docs
        self.assertEqual((policy["kind"], binding["kind"]), ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"))
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        rule = policy["spec"]["matchConstraints"]["resourceRules"][0]
        self.assertEqual((rule["resources"], rule["operations"]), (["secrets"], ["CREATE", "UPDATE", "DELETE"]))
        self.assertEqual(binding["spec"], {"policyName": "si-source-secrets-guard", "validationActions": ["Deny"]})
        condition = policy["spec"]["matchConditions"][0]["expression"]
        for name in ("system:serviceaccount:streaminsight-ingest:source-registry-follower", "system:serviceaccount:streaminsight-staging:source-registry",
                     "system:serviceaccount:si-c11-scratch:"):
            self.assertIn(name, condition)
        text = " ".join(v["expression"] for v in policy["spec"]["variables"]) + policy["spec"]["validations"][0]["expression"]
        self.assertIn("source-passphrase", text)
        self.assertNotIn(".?[", text)                                          # no optional-syntax dependency


if __name__ == "__main__":
    unittest.main()
