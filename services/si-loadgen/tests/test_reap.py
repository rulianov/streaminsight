import json
import unittest

from si_loadgen import reap as R
from si_loadgen.kubeapi import BenchGuardKube
from si_loadgen.teardown import INFRA, ROLE_LABEL, WORKLOAD

from .test_teardown import FakeApi, LBL, B


def cm(heartbeat=None, state="run", deadline=None):
    data = {"state": state}
    if heartbeat is not None:
        data["guard"] = json.dumps({"heartbeat": heartbeat})
    if deadline is not None:
        data["deadline"] = str(deadline)
    return {"data": data}


class Decide(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(R.decide(None, 100, 5)[0], False)
        self.assertEqual(R.decide(cm(100), 150, 0)[0], False)                       # no workload: nothing to do
        self.assertEqual(R.decide(cm(100), 150, 5), (False, "guard alive"))
        self.assertTrue(R.decide(cm(100), 200, 5)[0])                               # heartbeat 100 s old
        self.assertTrue(R.decide(cm(None), 200, 5)[0])                              # no heartbeat at all
        self.assertTrue(R.decide(cm(190, deadline=150), 200, 5)[0])                 # global deadline wins over a fresh heartbeat
        self.assertTrue(R.decide(cm(190, state="aborted"), 200, 5)[0])              # aborted but pods remain (the guard's L1 failed)
        self.assertFalse(R.decide(cm(190, state="done"), 200, 5)[0])

    def test_run_once_tears_down_with_the_guard_paused(self):
        api = FakeApi()
        api.add("configmaps", B, "c14-guard", {**LBL, ROLE_LABEL: INFRA})
        api.objs[("configmaps", B, "c14-guard")]["data"] = {"state": "run", "guard": json.dumps({"heartbeat": 10.0})}
        api.add("deployments", B, "c14-operator", {**LBL, ROLE_LABEL: INFRA}, {"replicas": 1})
        for i in range(3):
            api.add("pods", B, f"probe-{i}", {**LBL, ROLE_LABEL: WORKLOAD})
        # FakeApi.get only knows `kind/ns/name` paths: ns_path gives them
        res = R.run_once(BenchGuardKube(api), 500.0)
        self.assertTrue(res["reap"])
        self.assertEqual([k for k in api.objs if k[0] == "pods"], [])
        self.assertEqual(api.objs[("deployments", B, "c14-operator")]["spec"]["replicas"], 0)
        again = R.run_once(BenchGuardKube(api), 501.0)
        self.assertFalse(again["reap"])


if __name__ == "__main__":
    unittest.main()
