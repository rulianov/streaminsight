"""Cycle 16a G-a: `streaminsight.io/restart-at` on the CR makes the operator replace the pod (make-before-break) once per new value."""
from __future__ import annotations

import unittest

from source_controller import consts as C
from source_controller import podview as pv

from .fakes import Rig, livesource


def uids(rig, name):
    return sorted(pv.uid(p) for p in rig.pods(name))


class TestRestartAt(unittest.TestCase):
    def running(self, rig, name):
        rig.settle(name, 3)
        pod = rig.pods(name)[0]
        rig.kv_state(name, pod)
        rig.step(name)
        return rig.pods(name)[0]

    def test_new_value_replaces_the_pod_and_is_echoed_in_status(self):
        rig = Rig()
        name = rig.add(livesource())
        old = self.running(rig, name)
        self.assertNotIn("restartHandledAt", rig.caches.get_cr(name).get("status", {}))
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].update({C.A_RESTART_AT: "t1"}))
        rig.step(name)
        pods = rig.pods(name)
        self.assertEqual(len(pods), 2)                                           # make-before-break
        new = next(p for p in pods if pv.uid(p) != pv.uid(old))
        self.assertEqual(pv.annotations(new)[C.A_RESTART_HANDLED_AT], "t1")
        self.assertEqual(rig.messenger.calls, [])                                # old keeps the traffic until the new one reports
        rig.kv_state(name, new)
        rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(new)])
        rig.step(name)
        self.assertEqual(rig.caches.get_cr(name)["status"]["restartHandledAt"], "t1")

    def test_same_value_does_not_loop_and_another_value_replaces_again(self):
        rig = Rig()
        name = rig.add(livesource())
        self.running(rig, name)
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].update({C.A_RESTART_AT: "t1"}))
        rig.step(name)
        new = rig.pods(name)[-1]
        rig.kv_state(name, new)
        for _ in range(4):
            rig.step(name)
        survivors = uids(rig, name)
        self.assertEqual(len(survivors), 1)
        for _ in range(3):
            rig.step(name)
        self.assertEqual(uids(rig, name), survivors)                             # t1 is handled: nothing more happens
        rig.edit(name, lambda cr: cr["metadata"]["annotations"].update({C.A_RESTART_AT: "t2"}))
        rig.step(name)
        self.assertEqual(len(rig.pods(name)), 2)

    def test_no_annotation_means_no_restart(self):
        rig = Rig()
        name = rig.add(livesource())
        pod = self.running(rig, name)
        for _ in range(3):
            rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(pod)])
        self.assertNotIn(C.A_RESTART_HANDLED_AT, pv.annotations(pod))

    def test_pod_created_after_the_annotation_is_not_replaced(self):
        rig = Rig()
        name = rig.add(livesource())
        rig.edit(name, lambda cr: cr["metadata"].setdefault("annotations", {}).update({C.A_RESTART_AT: "t0"}))
        pod = self.running(rig, name)
        for _ in range(3):
            rig.step(name)
        self.assertEqual(uids(rig, name), [pv.uid(pod)])
        self.assertEqual(pv.annotations(pod)[C.A_RESTART_HANDLED_AT], "t0")


if __name__ == "__main__":
    unittest.main()
