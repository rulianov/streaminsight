import unittest

from si_loadgen import BENCH_LABEL
from si_loadgen.kubeapi import BenchGuardKube, KubeError, Refused
from si_loadgen.teardown import ALLOWED_SCHEMAS, INFRA, ROLE_LABEL, SchemaRefused, Teardown, WORKLOAD, check_schema_name, drop_schemas


class FakeApi:
    """A dict-backed API server: {(kind, ns, name): obj}. Records every call."""

    def __init__(self):
        self.objs = {}
        self.calls = []

    @staticmethod
    def ns_path(kind, ns, name=None):
        return f"/{kind}/{ns}" + (f"/{name}" if name else "")

    def add(self, kind, ns, name, labels=None, spec=None):
        self.objs[(kind, ns, name)] = {"metadata": {"name": name, "namespace": ns, "labels": labels or {}}, "spec": spec or {}, "status": {}}

    def get(self, path, query=None):
        _, kind, ns, name = path.split("/")
        try:
            return self.objs[(kind, ns, name)]
        except KeyError:
            raise KubeError(404, "nf")

    def list(self, kind, ns, selector=""):
        want = dict(p.split("=") for p in selector.split(",") if p)
        return [o for (k, n, _), o in self.objs.items() if k == kind and n == ns and all(o["metadata"]["labels"].get(a) == b for a, b in want.items())]

    def request(self, method, path, body=None, **kw):
        parts = path.strip("/").split("/")
        kind, ns = parts[0], parts[1]
        name = parts[2] if len(parts) > 2 else None
        self.calls.append((method, kind, ns, name, body))
        if method == "DELETE":
            self.objs.pop((kind, ns, name), None)
        elif method == "PATCH":
            o = self.objs[(kind, ns, name)]
            for k, v in body.items():
                o.setdefault(k, {}).update(v) if isinstance(v, dict) else o.__setitem__(k, v)
        elif method == "POST":
            self.objs[(kind, ns, body["metadata"]["name"])] = body
        return {}


B, CP = "si-c14-bench", "si-c14-cp"
LBL = {BENCH_LABEL: "c14"}


def world():
    api = FakeApi()
    api.add("deployments", B, "c14-operator", {**LBL, ROLE_LABEL: INFRA}, {"replicas": 1})
    api.add("deployments", B, "c14-nats", {**LBL, ROLE_LABEL: INFRA}, {"replicas": 1})
    api.add("deployments", B, "c14-mcast-tx", {**LBL, ROLE_LABEL: WORKLOAD}, {"replicas": 1})
    api.add("configmaps", B, "c14-guard", {**LBL, ROLE_LABEL: INFRA})
    for i in range(5):
        api.add("pods", B, f"probe-{i}", {**LBL, ROLE_LABEL: WORKLOAD})
    api.add("pods", B, "c14-nats-0", {**LBL, ROLE_LABEL: INFRA})
    api.add("pods", CP, "kv-0", {**LBL, ROLE_LABEL: WORKLOAD})
    api.add("livesources", B, "ls-1", LBL)
    api.add("pods", "streaminsight-ingest", "probe-real", {"app.kubernetes.io/managed-by": "source-controller"})
    api.add("pods", B, "someone-elses", {})                   # same namespace, no bench label: must never be touched
    return api


class L1L2(unittest.TestCase):
    def test_l1_stops_workloads_scales_operator_leaves_infra_and_foreign_objects(self):
        api = world()
        td = Teardown(BenchGuardKube(api), sleep=lambda s: None)
        result = td.l1("test breach")
        self.assertEqual(result["pods"], 6)
        names = {k[2] for k in api.objs if k[0] == "pods"}
        self.assertEqual(names, {"c14-nats-0", "probe-real", "someone-elses"})
        self.assertEqual(api.objs[("deployments", B, "c14-operator")]["spec"]["replicas"], 0)
        self.assertEqual(api.objs[("deployments", B, "c14-mcast-tx")]["spec"]["replicas"], 0)
        self.assertEqual(api.objs[("deployments", B, "c14-nats")]["spec"]["replicas"], 1)
        self.assertEqual(api.objs[("configmaps", B, "c14-guard")]["data"]["state"], "aborted")
        self.assertIn(("pods", "streaminsight-ingest", "probe-real"), api.objs)

    def test_l1_stops_scratch_deployments_jobs_and_cronjobs(self):
        """D5: the scratch alarm/metrics releases are labelled by scratch/label.py (bench label + bench-role workload on the object and its template)."""
        api = world()
        api.add("deployments", B, "alarm-service-api", {**LBL, ROLE_LABEL: WORKLOAD}, {"replicas": 1})
        api.add("cronjobs", B, "metrics-service-rollup", {**LBL, ROLE_LABEL: WORKLOAD})
        api.add("jobs", B, "metrics-service-migrate", {**LBL, ROLE_LABEL: WORKLOAD})
        api.add("cronjobs", B, "someone-elses-cron", {})
        td = Teardown(BenchGuardKube(api), sleep=lambda s: None)
        td.l1("x")
        self.assertEqual(api.objs[("deployments", B, "alarm-service-api")]["spec"]["replicas"], 0)
        self.assertNotIn(("cronjobs", B, "metrics-service-rollup"), api.objs)
        self.assertNotIn(("jobs", B, "metrics-service-migrate"), api.objs)
        self.assertIn(("cronjobs", B, "someone-elses-cron"), api.objs)

    def test_l1_is_idempotent(self):
        api = world()
        td = Teardown(BenchGuardKube(api), sleep=lambda s: None)
        td.l1()
        again = td.l1()
        self.assertEqual(again["pods"], 0)
        self.assertEqual(td.leftovers(), [])

    def test_l2_refuses_until_results_are_flushed(self):
        api = world()
        td = Teardown(BenchGuardKube(api), sleep=lambda s: None)
        self.assertIn("refused", td.l2(False))
        self.assertIn(("livesources", B, "ls-1"), api.objs)
        td.l2(True)
        self.assertNotIn(("livesources", B, "ls-1"), api.objs)
        self.assertEqual([k for k in api.objs if k[1] == B and api.objs[k]["metadata"]["labels"].get(BENCH_LABEL) == "c14" and k[0] != "configmaps"], [])
        self.assertIn(("pods", B, "someone-elses"), api.objs)                 # unlabelled object in a bench namespace survives
        self.assertIn(("configmaps", B, "c14-guard"), api.objs)

    def test_foreign_namespace_and_unlabelled_mutations_are_refused(self):
        api = world()
        k = BenchGuardKube(api)
        with self.assertRaises(Refused):
            k.delete("pods", "streaminsight-ingest", "probe-real")
        with self.assertRaises(Refused):
            k.delete("pods", B, "someone-elses")
        with self.assertRaises(Refused):
            k.create("pods", B, {"metadata": {"name": "x", "labels": {}}})
        with self.assertRaises(Refused):
            k.create("pods", "default", {"metadata": {"name": "x", "labels": LBL}})
        with self.assertRaises(Refused):
            k.patch("deployments", "kube-system", "coredns", {"spec": {}})
        with self.assertRaises(Refused):
            k.list("pods", "streaminsight-ingest")
        self.assertEqual(api.calls, [])

    def test_schema_allow_list(self):
        for ok in ALLOWED_SCHEMAS:
            self.assertEqual(check_schema_name(ok), ok)
        for bad in ("public", "metrics", "c14bench_metrics; DROP", 'c14bench_metrics"'):
            with self.assertRaises(SchemaRefused):
                check_schema_name(bad)

        class Conn:
            def __init__(self):
                self.sql = []

            def execute(self, sql):
                self.sql.append(sql)
        c = Conn()
        self.assertEqual(drop_schemas(c), list(ALLOWED_SCHEMAS))
        self.assertTrue(all(s.startswith('DROP SCHEMA IF EXISTS "') for s in c.sql))
        with self.assertRaises(SchemaRefused):
            drop_schemas(c, ("public",))


if __name__ == "__main__":
    unittest.main()
