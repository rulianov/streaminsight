"""Pod rendering: parity with the cycle 12 fixture (same template, same variants), classification table, template hash scope."""
from __future__ import annotations

import copy
import importlib.util
import sys
import json
import unittest

from source_controller import consts as C
from source_controller.model import Resources
from source_controller.podspec import PodBuilder, Refused, Templates, classify, pod_name, slot_of, template_hash, with_port
from source_controller.model import Model

from .fakes import IMAGE, ROOT, TEMPLATE_DIR, livesource

FIXTURE = ROOT / "tests" / "cycle12" / "fixture" / "fixture.py"
fixture = None
if FIXTURE.exists():                                                 # not in the image: the parity tests are skipped there
    spec_ = importlib.util.spec_from_file_location("fixture12", FIXTURE)
    fixture = importlib.util.module_from_spec(spec_)
    sys.modules["fixture12"] = fixture                              # dataclasses look their module up here (Python 3.14)
    spec_.loader.exec_module(fixture)                                # type: ignore[union-attr]

BUILDER = PodBuilder(Templates(TEMPLATE_DIR), Model())
RES = Resources(255, 244 * 1024 * 1024, 756 * 1024 * 1024)


def render(cr, **kw):
    args = dict(image=IMAGE, version="1.1.0-abc1234", resources=RES, sized_mbps=20, basis="default", active=True, record=False)
    args.update(kw)
    return BUILDER.render(cr, **args)


def neutral(pod, operator):
    """Remove what the operator DELIBERATELY changes relative to the fixture, so the rest must be identical."""
    pod = copy.deepcopy(pod)
    main = pod["spec"]["containers"][0]
    main.pop("resources")
    pod["metadata"]["labels"].pop("streaminsight.io/fixture", None)
    for key in (C.L_MANAGED_BY, C.L_CR):
        pod["metadata"]["labels"].pop(key, None)
    pod["metadata"].pop("ownerReferences")
    for key in list(pod["metadata"]["annotations"]):
        if key not in (C.A_SPEC, C.A_SOURCE_NAME, C.A_SPEC_GENERATION):
            del pod["metadata"]["annotations"][key]
    main.pop("resizePolicy", None)
    main["env"] = [e for e in main["env"] if e["name"] not in ("PROBE_SHADOW", "PROBE_ACTIVE")]
    items = pod["spec"]["volumes"][0]["projected"]["sources"][0]["downwardAPI"]["items"]
    items[:] = [i for i in items if i["path"] not in ("active", "content", "expected")]
    return pod


@unittest.skipIf(fixture is None, "cycle 12 fixture not in this tree")
class ParityTests(unittest.TestCase):
    def check(self, cr, **kw):
        ours = neutral(render(cr, **kw), True)
        theirs = neutral(fixture.render(cr, IMAGE, "1.1.0-abc1234", 20.0, allow_disk_ring=True), False)
        self.assertEqual(ours, theirs)

    def test_srt_caller(self):
        self.check(livesource())

    def test_multicast_host(self):
        self.check(livesource("ls-hbo-1", "hbo", url="udp://239.1.1.10:5000", interface="bond0"))

    def test_disk_ring_and_passphrase(self):
        cr = livesource(ringBuffer="disk")
        cr["spec"]["link"]["passphraseSecretRef"] = {"name": "ls-la-0123456789"}
        cr["spec"]["link"]["encryptionBits"] = 128
        ours = render(cr, sized_mbps=20)
        sizes = [v["emptyDir"]["sizeLimit"] for v in ours["spec"]["volumes"] if v["name"] == "ring"]
        self.assertEqual(sizes, ["264Mi"])
        secret = ours["spec"]["volumes"][0]["projected"]["sources"][1]["secret"]
        self.assertEqual((secret["name"], secret["optional"]), ("ls-la-0123456789", False))
        self.assertIn({"name": "ring", "mountPath": "/var/lib/si-ring"}, ours["spec"]["containers"][0]["volumeMounts"])

    def test_the_security_posture_of_the_template_is_untouched(self):
        pod = render(livesource())
        self.assertEqual((pod["spec"]["automountServiceAccountToken"], pod["spec"]["serviceAccountName"], pod["spec"]["priorityClassName"]),
                         (False, "probe-worker", "si-probe"))
        main = pod["spec"]["containers"][0]
        self.assertEqual((main["securityContext"]["capabilities"], main["securityContext"]["readOnlyRootFilesystem"]), ({"drop": ["ALL"]}, True))
        self.assertEqual(pod["spec"]["securityContext"]["appArmorProfile"], {"type": "Unconfined"})
        self.assertNotIn("limits", {k for k, v in main["resources"].items() if "cpu" in v})
        self.assertEqual(main["resources"], {"requests": {"cpu": "255m", "memory": "244Mi"}, "limits": {"memory": "756Mi"}})
        plain = PodBuilder(BUILDER.templates, Model(), apparmor_unconfined=False).render(
            livesource(), image=IMAGE, version="v", resources=RES, sized_mbps=20, basis="default", active=True, record=False)
        self.assertNotIn("appArmorProfile", plain["spec"]["securityContext"])

    def test_annotations_carry_the_hysteresis_memory(self):
        ann = render(livesource(), active=False, record=True, extra_annotations={C.A_LIMIT_FLOOR: "123"})["metadata"]["annotations"]
        self.assertEqual((ann[C.A_SIZED_BPS], ann[C.A_SIZED_BASIS], ann[C.A_ACTIVE], ann[C.A_LIMIT_FLOOR], ann[C.A_MODEL_VERSION]),
                         ("20000000", "default", "false", "123", "c13-1"))


class ClassifyTests(unittest.TestCase):
    def test_classification_table(self):
        table = [({"url": "srt://h:1", "link": {"mode": "caller"}}, "cni"), ({"url": "rist://h:1", "link": {"mode": "caller"}}, "cni"),
                 ({"url": "srt://:9000", "link": {"mode": "listener"}}, "listener-host"), ({"url": "rist://:9000", "link": {"mode": "listener"}}, "listener-host"),
                 ({"url": "udp://239.1.1.1:1", "interface": "bond0"}, "multicast-host"), ({"url": "rtp://239.1.1.1:1", "interface": "bond0"}, "multicast-host"),
                 ({"url": "udp://0.0.0.0:5000"}, "listener-host"), ({"url": "udp://10.1.2.3:5000"}, "listener-host")]
        for spec, expected in table:
            self.assertEqual(classify(spec), expected, spec)

    def test_refusals_name_the_problem(self):
        for spec in ({"url": "udp://239.1.1.1:1", "interface": ""}, {"url": "udp://name:1"}, {"url": "http://x"}, {"url": "udp://[::1]:1"}):
            with self.assertRaises(Refused):
                classify(spec)

    def test_listener_needs_an_allocation(self):
        with self.assertRaises(Refused):
            render(livesource(url="srt://:9000", mode="listener"))

    def test_pod_names(self):
        self.assertEqual((pod_name("ls-a-1"), pod_name("ls-a-1", 1), slot_of("probe-ls-a-1-b"), slot_of("probe-ls-a-1")), ("probe-ls-a-1", "probe-ls-a-1-b", 1, 0))
        with self.assertRaises(Refused):
            pod_name("x" * 70)
        self.assertEqual(len(pod_name("ls-" + "a" * 40 + "-" + "0" * 10, 1)), 62)

    def test_with_port(self):
        self.assertEqual(with_port("srt://:9000?mode=listener", 20005), "srt://:20005?mode=listener")
        self.assertEqual(with_port("udp://0.0.0.0:5000", 20006), "udp://0.0.0.0:20006")


class HashTests(unittest.TestCase):
    def test_position_and_nothing_else_is_excluded(self):
        spec = livesource()["spec"]
        base = template_hash(spec, "cni", False)
        self.assertEqual(template_hash({**spec, "position": 99}, "cni", False), base)
        for change in ({"displayName": "x"}, {"captureSeconds": 30}, {"url": "srt://other:1"}, {"expectedBitrateBps": 5}, {"enabled": False}):
            self.assertNotEqual(template_hash({**spec, **change}, "cni", False), base, change)
        self.assertNotEqual(template_hash(spec, "cni", True), base)             # who is the record
        self.assertNotEqual(template_hash(spec, "multicast-host", False), base)

    def test_the_hash_ignores_sizing_image_and_active(self):
        cr = livesource()
        a = render(cr)["metadata"]["annotations"][C.A_TEMPLATE_HASH]
        b = render(cr, image="other:1", sized_mbps=80, active=False, resources=Resources(1, 2, 3))["metadata"]["annotations"][C.A_TEMPLATE_HASH]
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
