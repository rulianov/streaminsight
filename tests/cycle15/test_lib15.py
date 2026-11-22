"""Local unit tests of the pure helpers of the cycle 15 gate driver (no cluster, no NATS): key-path comparison, scenario samples (through the real engine), poison
values (through the real validator), the stub owners (through the real clean-database orchestration), chart rendering."""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (HERE, ROOT / "services" / "health-service" / "src", ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import lib15  # noqa: E402
from health_service import log as _log  # noqa: E402

_log.QUIET = True


class KeyPaths(unittest.TestCase):
    def test_an_empty_list_on_one_side_is_a_data_difference_not_a_shape_failure(self):           # D-7 (G2: NIC_DOWN enp1s0f1 on the physical NIC)
        legacy = {"cpu": 1, "events": [], "history": [{"t": 1}]}
        new = {"cpu": 1, "events": [{"ts": 1.0, "code": "NIC_DOWN", "node": "n"}], "history": [{"t": 1}]}
        self.assertEqual(lib15.compare_keys(legacy, new), ([], [], []))
        only_l, only_h, types, data = lib15.compare_keys_ex(legacy, new)
        self.assertEqual((only_l, only_h, types), ([], [], []))
        self.assertEqual(data, [".events[].code", ".events[].node", ".events[].ts"])
        # a real shape difference with both lists non-empty is still reported
        self.assertEqual(lib15.compare_keys({"events": [{"a": 1}]}, {"events": [{"a": 1, "b": 2}]})[1], [".events[].b"])
        # and a key missing outside any empty list as well
        self.assertEqual(lib15.compare_keys({"x": 1, "events": []}, {"events": []})[0], [".x"])

    def test_compare_keys(self):
        legacy = {"a": 1, "b": {"c": [1, 2], "d": "x"}, "e": None, "list": [{"k": 1}, {"k": 2, "z": 3}]}
        same = {"a": 2.5, "b": {"c": [], "d": "y"}, "e": 3, "list": [{"k": 9, "z": 1}]}
        self.assertEqual(lib15.compare_keys(legacy, {**same, "b": {"c": [5], "d": "y"}}), ([], [], []))
        only_l, only_h, types = lib15.compare_keys(legacy, {"a": "str", "b": {"d": "x", "extra": 1}, "list": []})
        self.assertIn(".b.c[]", only_l)
        self.assertIn(".b.extra", only_h)
        self.assertEqual(types, [".a"])

    def test_numbers_are_one_type_and_booleans_are_not_numbers(self):
        self.assertEqual(lib15.key_paths({"a": 1, "b": 1.5, "c": True}), {".a": "number", ".b": "number", ".c": "bool"})


class Scenarios(unittest.TestCase):
    def run_engine(self, name, n=12):
        from zoneinfo import ZoneInfo
        from health_service import nodes
        from health_service.engine import Engine
        e = Engine(lambda: ZoneInfo("UTC"), lambda: False)
        e.load("c15-node", None, None, None, None)
        codes = []
        for v in lib15.scenario_samples(name, n, base_at=1_762_700_000.0):
            nodes.parse(json.dumps(v).encode())                  # every scripted value passes the real validator
            codes += [x.code for x in e.process("c15-node", v, multicast=(name == "rmemlow")).events]
        return codes

    def test_each_scenario_produces_the_expected_events_exactly_once(self):
        expect = {"idle": [], "hicpu": ["HIGH_CPU", "HIGH_CPU_OK"], "himem": ["HIGH_MEMORY", "HIGH_MEMORY_OK"], "swap": ["SWAP_IN_USE", "SWAP_IN_USE_OK"],
                  "disklow": ["DISK_LOW", "DISK_LOW_OK"], "nicdown": ["NIC_DOWN", "NIC_DOWN_OK"], "udp": ["KERNEL_UDP_DROPS"], "oom": ["OOM_KILL"],
                  "reboot": ["HOST_REBOOT"], "decrease": [], "rmemlow": ["RMEM_MAX_LOW"]}
        for name, codes in expect.items():
            with self.subTest(name):
                self.assertEqual(self.run_engine(name), codes)

    def test_unknown_scenario(self):
        with self.assertRaises(ValueError):
            lib15.scenario_samples("nope")

    def test_poison_values_are_all_rejected_by_the_validator(self):
        from health_service import nodes
        vals = lib15.poison_values()
        self.assertEqual(sorted(vals), ["bad-json", "nan", "negative-counter", "oversize", "wrong-schema"])
        for name, raw in vals.items():
            with self.subTest(name):
                with self.assertRaises(nodes.Invalid):
                    nodes.parse(raw)


class G9(unittest.TestCase):
    def ev(self, hour, code, n=1):
        return [{"ts": hour * 3600 + 10 * i, "code": code} for i in range(n)]

    def test_events_on_interfaces_the_node_agent_does_not_watch_are_ignored(self):
        self.assertTrue(lib15.on_excluded_nic({"message": "Interface vethb976e343 is down"}))
        self.assertTrue(lib15.on_excluded_nic({"message": "Interface cni0 is down"}))
        self.assertFalse(lib15.on_excluded_nic({"message": "Interface enp1s0f1 is down"}))
        self.assertFalse(lib15.on_excluded_nic({"message": "High CPU"}))
        self.assertFalse(lib15.on_excluded_nic({}))

    def test_equal_hours_pass_and_counter_events_get_plus_minus_one(self):
        legacy = self.ev(5, "HIGH_CPU") + self.ev(5, "KERNEL_UDP_DROPS", 3) + self.ev(6, "NIC_DOWN")
        shadow = self.ev(5, "HIGH_CPU") + self.ev(5, "KERNEL_UDP_DROPS", 4) + self.ev(6, "NIC_DOWN")
        self.assertEqual(lib15.g9_compare(legacy, shadow), ([], 2))

    def test_a_missing_threshold_event_or_a_counter_event_off_by_two_is_a_problem(self):
        problems, _ = lib15.g9_compare(self.ev(5, "HIGH_CPU"), [])
        self.assertEqual(problems, ["hour 5 HIGH_CPU: legacy 1 vs shadow 0"])
        problems, _ = lib15.g9_compare(self.ev(5, "OOM_KILL", 1), self.ev(5, "OOM_KILL", 3))
        self.assertEqual(len(problems), 1)

    def test_nic_codes_with_an_interface_suffix_are_grouped(self):
        self.assertEqual(lib15.g9_compare(self.ev(1, "NIC_RX_DROPS:bond0"), self.ev(1, "NIC_RX_DROPS")), ([], 1))


@unittest.skipUnless(importlib.util.find_spec("psycopg"), "health_service.maintenance needs psycopg (not installed)")
class Stubs(unittest.TestCase):
    def test_the_clean_orchestration_against_the_stub_state(self):
        from health_service.config import Config
        from health_service.maintenance import Cleaner
        st = lib15.StubState()
        owners = [{"name": "legacy-core", "url": "http://x/legacy", "kind": "legacy"}, {"name": "ts-analysis", "url": "http://x/ts", "kind": "purge", "map": {"analyses": "analyses"}},
                  {"name": "alarm-service", "url": "http://x/alarm", "kind": "purge", "map": {"alarms": "alarms"}},
                  {"name": "scte35-service", "url": "http://x/scte", "kind": "purge", "map": {"scte35": "scte35"}},
                  {"name": "metrics-service", "url": "http://x/metrics", "kind": "purge", "map": {"samples_1s": "metrics", "pid_1m": "pid_metrics", "srt_1m": "srt_metrics"}}]
        cfg = Config.from_env({"HS_OWNERS": json.dumps(owners), "HS_ANALYSIS_URL": "http://x/ts"})
        from health_service import httpc

        def call(method, base, path, body=None, timeout=5.0, content_type="application/json"):
            owner = base.rsplit("/", 1)[1]
            res = st.answer(owner, method, path, json.loads(body) if body else None)
            if res is None:
                raise httpc.Unavailable("down")
            return res[0], {}, json.dumps(res[1]).encode()

        import contextlib

        class Store:
            @contextlib.contextmanager
            def maintenance(self):
                class A:
                    def start(self, *a):
                        return 1

                    def finish(self, *a):
                        pass
                yield A()
        c = Cleaner(cfg, Store(), clock=lambda: 1.0, call=call)
        status, body, _, _ = c.clean({"confirmation": "DELETE", "scope": "all"})
        self.assertEqual((status, body["deleted"]), (200, {"analyses": 7, "alarms": 11, "scte35": 10, "metrics": 111, "pid_metrics": 63, "srt_metrics": 17}))
        st.mode["scte"] = "down"
        self.assertEqual(c.clean({"confirmation": "DELETE", "scope": "all"})[0], 502)
        st.mode["scte"] = "ok"
        st.running = 3
        self.assertEqual(c.clean({"confirmation": "DELETE", "scope": "all"})[:2], (400, {"error": "wait for running analyses to finish before clearing the database"}))

    def test_a_purge_without_confirmation_is_refused_by_the_stub_like_the_real_owners(self):
        self.assertEqual(lib15.StubState().answer("alarm", "POST", "/v1/admin/purge", {"scope": "all"})[0], 400)


class Charts(unittest.TestCase):
    """Rendering of the two charts (no cluster). Needs `helm`; skipped otherwise."""

    def setUp(self):
        import shutil
        if not shutil.which("helm"):
            self.skipTest("helm is not installed")

    def test_node_agent_pod_shape_and_scratch_values_render(self):
        import subprocess
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is needed")
        out = subprocess.run(["helm", "template", "na", str(ROOT / "deploy" / "node-agent"), "-n", "streaminsight-ingest", "--set", "image.repository=r/n", "--set", "image.tag=1.0.0-abc"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        ds = next(d for d in yaml.safe_load_all(out.stdout) if d and d["kind"] == "DaemonSet")
        spec = ds["spec"]["template"]["spec"]
        self.assertTrue(spec["hostNetwork"])
        self.assertFalse(spec["automountServiceAccountToken"])


def _validate(value, schema, path="spec"):
    """The subset of OpenAPI v3 the LiveSource CRD uses: type, required, enum, minimum, minLength, nested properties. Returns a list of problems."""
    out = []
    t = schema.get("type")
    kinds = {"string": str, "boolean": bool, "integer": int, "number": (int, float), "object": dict, "array": list}
    if t and (not isinstance(value, kinds[t]) or (t in ("integer", "number") and isinstance(value, bool))):
        return [f"{path}: expected {t}, got {type(value).__name__} ({value!r})"]
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: {value!r} not in {schema['enum']}")
    if "minimum" in schema and isinstance(value, (int, float)) and value < schema["minimum"]:
        out.append(f"{path}: below minimum")
    if "minLength" in schema and isinstance(value, str) and len(value) < schema["minLength"]:
        out.append(f"{path}: too short")
    if t == "object":
        for req in schema.get("required", []):
            if req not in value:
                out.append(f"{path}.{req}: required")
        for k, v in value.items():
            if k in schema.get("properties", {}):
                out += _validate(v, schema["properties"][k], f"{path}.{k}")
    return out


class LiveSourceStubs(unittest.TestCase):
    """D-7 (cluster run): the G6 / G18 stubs were rejected by the CRD (missing required fields, `displayName: off` parsed as a YAML boolean) and G18's 2,000 stubs created 0 CRs."""

    def crd_spec(self):
        import yaml
        crd = yaml.safe_load((ROOT / "deploy" / "platform" / "crds" / "livesources.streaminsight.io.yaml").read_text())
        return crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]

    def test_the_helper_used_by_g6_makes_documents_the_crd_accepts(self):
        import shutil
        import subprocess
        import yaml
        if not shutil.which("jq"):
            self.skipTest("common.sh needs jq")
        script = 'cd "%s"; SCR=si-c15-scratch; source ./common.sh >/dev/null; livesource_yaml ls-a off "Off stub" "udp://239.1.1.1:5000" false 1; echo ---; livesource_yaml ls-b on "On" "udp://239.1.1.2:5000" true 2' % HERE
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        docs = [d for d in yaml.safe_load_all(out.stdout) if d]
        self.assertEqual([d["spec"]["sourceId"] for d in docs], ["off", "on"])             # strings stay strings ("off" / "on" are YAML 1.1 booleans when unquoted)
        for d in docs:
            self.assertEqual(_validate(d["spec"], self.crd_spec()), [])

    def test_g18_generates_the_same_required_fields(self):
        text = (HERE / "18-g18-resources.sh").read_text()
        for key in self.crd_spec()["required"]:
            self.assertIn(f"  {key}:", text, key)


class ShellQuotingOfG15(unittest.TestCase):
    def test_the_dead_letter_raw_check_has_no_sql_double_quote_escape(self):
        text = (HERE / "15-g15-poison.sh").read_text()
        self.assertNotIn('<>\\\"\\\"', text)
        self.assertIn("error <> ''", text)


if __name__ == "__main__":
    unittest.main()
