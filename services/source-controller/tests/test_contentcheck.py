"""Black, frozen and silent checks (2.4.0): the pod annotation, the trial limit and the in-place resize."""
from __future__ import annotations

import json
import unittest

from source_controller import consts as C
from source_controller import contentcheck
from source_controller import podview as pv

from .fakes import Rig, livesource


def checked(name="ls-a-1", source="a", position=1, enabled=True, record="probe", **kw):
    cr = livesource(name, source, record=record, position=position, **kw)
    content = {"v": 1, "enabled": enabled, "black_s": 10, "frozen_s": 0, "silent_s": 10, "quiet": []}
    cr["metadata"]["annotations"][C.A_SETTINGS] = json.dumps(
        {"v": 1, "revision": 1, "contacts": {"sender": "person@example.org"}, "content": content})
    return cr


def annotation(rig, name):
    return pv.annotations(rig.pods(name)[0]).get(C.A_CONTENT)


class ContentCheckTests(unittest.TestCase):
    def test_new_pod_has_the_settings_and_no_contacts(self):
        rig = Rig(content_check_timezone="Europe/Paris")
        name = rig.add(checked())
        rig.step(name)
        pod = rig.pods(name)[0]
        doc = json.loads(annotation(rig, name))
        self.assertEqual((doc["enabled"], doc["frozen_s"], doc["tz"], doc["blocked"]), (True, 0, "Europe/Paris", None))
        self.assertNotIn("example.org", annotation(rig, name))
        items = pod["spec"]["volumes"][0]["projected"]["sources"][0]["downwardAPI"]["items"]
        self.assertIn("content", [i["path"] for i in items])

    def test_switching_on_and_off_resizes_the_same_pod(self):
        rig = Rig()
        name = rig.add(checked(enabled=False))
        rig.settle(name)
        before, uid = pv.spec_resources(rig.pods(name)[0]), pv.uid(rig.pods(name)[0])
        self.assertIsNone(annotation(rig, name))
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].update({C.A_SETTINGS: checked()["metadata"]["annotations"][C.A_SETTINGS]}))
        for _ in range(8):
            rig.step(name)
            rig.kube.kubelet_sync(pv.name(rig.pods(name)[0]))
            rig.clock.advance(6)
        after = pv.spec_resources(rig.pods(name)[0])
        self.assertEqual((pv.uid(rig.pods(name)[0]), len(rig.pods(name))), (uid, 1))
        self.assertEqual((after.limit - before.limit, after.request - before.request, after.cpu_m - before.cpu_m),
                         (256 * 1024 * 1024, 256 * 1024 * 1024, 100))
        self.assertIsNotNone(annotation(rig, name))
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].pop(C.A_SETTINGS))
        for _ in range(8):
            rig.step(name)
            rig.kube.kubelet_sync(pv.name(rig.pods(name)[0]))
            rig.clock.advance(6)
        self.assertEqual(pv.spec_resources(rig.pods(name)[0]), before)
        self.assertIsNone(annotation(rig, name))
        self.assertEqual(pv.uid(rig.pods(name)[0]), uid)

    def test_trial_limit_keeps_the_ones_already_checked(self):
        rig = Rig(content_check_limit=1)
        second = rig.add(checked("ls-b-1", "b", position=2))
        rig.step(second)
        first = rig.add(checked("ls-a-1", "a", position=1))
        rig.step(first), rig.step(second)
        self.assertIsNone(json.loads(annotation(rig, second))["blocked"])
        self.assertIn("at most 1", json.loads(annotation(rig, first))["blocked"])
        rig.edit(second, lambda cr: cr["metadata"]["annotations"].pop(C.A_SETTINGS))
        rig.step(second), rig.step(first)
        self.assertIsNone(json.loads(annotation(rig, first))["blocked"])

    def test_a_shadow_probe_is_not_checked(self):
        rig = Rig()
        name = rig.add(checked(record="legacy"))
        rig.step(name)
        self.assertIsNone(annotation(rig, name))

    def test_expected_content_goes_to_the_same_pod_without_anything_else(self):
        rig = Rig()
        name = rig.add(checked(enabled=False))
        rig.settle(name)
        uid = pv.uid(rig.pods(name)[0])
        items = rig.pods(name)[0]["spec"]["volumes"][0]["projected"]["sources"][0]["downwardAPI"]["items"]
        self.assertIn("expected", [i["path"] for i in items])
        self.assertNotIn(C.A_EXPECTED, pv.annotations(rig.pods(name)[0]))
        program = {"number": 1, "video": [{"pid": 256, "codec": "H.264", "width": 1920, "height": 1080, "note": "x"}],
                   "audio": [{"pid": 257, "codec": "AC-3", "language": "eng"}], "captions": True, "scte35": False}
        self._save(rig, name, {"v": 1, "saved_at": 1.0, "programs": [program], "by": "person@example.org"})
        rig.step(name)
        text = pv.annotations(rig.pods(name)[0])[C.A_EXPECTED]
        del program["video"][0]["note"]
        self.assertEqual(json.loads(text), {"v": 1, "programs": [program]})
        self.assertIsNone(annotation(rig, name))                                  # checks off: that annotation stays absent
        self.assertEqual((pv.uid(rig.pods(name)[0]), len(rig.pods(name))), (uid, 1))
        self._save(rig, name, {"v": 1, "programs": [{**program, "video": program["video"] * 2000}]})
        rig.step(name)
        self.assertNotIn(C.A_EXPECTED, pv.annotations(rig.pods(name)[0]))        # too large for an annotation
        self._save(rig, name, None)
        rig.step(name)
        self.assertNotIn(C.A_EXPECTED, pv.annotations(rig.pods(name)[0]))

    @staticmethod
    def _save(rig, name, expected):
        def change(cr):
            doc = json.loads(cr["metadata"]["annotations"][C.A_SETTINGS])
            cr["metadata"]["annotations"][C.A_SETTINGS] = json.dumps({**doc, "expected": expected})
        rig.edit(name, change)

    def test_a_pod_with_checks_off_holds_no_slot(self):
        self.assertFalse(contentcheck.holds_slot('{"enabled":false,"blocked":null}', "limit"))


if __name__ == "__main__":
    unittest.main()
