import json
import random
import unittest

from si_loadgen import kvsim as K
from si_loadgen.synth import refuse_shared, sample_message


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def pod_obj(name, uid, cr, phase="Running", active="true", deleting=False, source="src-1"):
    meta = {"name": name, "uid": uid, "labels": {"streaminsight.io/cr": cr}, "annotations": {"streaminsight.io/active": active, "streaminsight.io/spec": json.dumps({"sourceId": source})}}
    if deleting:
        meta["deletionTimestamp"] = "2027-01-01T00:00:00Z"
    return {"metadata": meta, "spec": {"nodeName": "c14-kwok-0"}, "status": {"phase": phase}}


class Shapes(unittest.TestCase):
    def test_telemetry_message_shape_matches_the_probe_envelope(self):
        body, mid = sample_message("s1", 3, 12.5, "b", random.Random(1))
        doc = json.loads(body)
        self.assertEqual((doc["schema"], doc["v"], doc["source_id"]), ("si.telemetry.sample", 1, "s1"))
        self.assertEqual(doc["data"]["row"]["ts"], 12.5)
        self.assertEqual((doc["data"]["shadow"], doc["data"]["active"], mid), (False, True, "probe/synth/b/s/3"))

    def test_shared_nats_is_refused(self):
        with self.assertRaises(SystemExit):
            refuse_shared("nats://nats.streaminsight-data.svc:4222")
        refuse_shared("nats://c14-nats.si-c14-bench.svc:4222")

    def test_kv_value_has_the_contract_fields_and_a_realistic_size(self):
        p = K.SimPod("probe-a", "u1", "src-1", "ls-src-1", "n", True)
        v = K.kv_value(p, 5.0, random.Random(1))
        for key in ("id", "status", "pod", "pod_uid", "node", "boot", "cr_name", "shadow", "active", "published_at", "engine_hint"):
            self.assertIn(key, v)
        size = len(json.dumps(v, separators=(",", ":")))
        self.assertTrue(2000 <= size <= 6000, size)


class Control(unittest.TestCase):
    def ask(self, p, active, epoch):
        return json.loads(K.control_reply(p, json.dumps({"v": 1, "args": {"active": active, "epoch": epoch}}).encode()))

    def test_same_semantics_as_the_probe(self):
        p = K.SimPod("p", "u", "s", "c", "n", True)
        self.assertEqual(self.ask(p, False, 10), {"ok": True, "result": {"active": False, "epoch": 10}})
        self.assertEqual(self.ask(p, False, 10)["ok"], True)                     # idempotent retry
        self.assertEqual(self.ask(p, True, 10)["status"], 409)                   # equal epoch, other value
        self.assertEqual(self.ask(p, True, 9)["status"], 409)                    # stale
        self.assertEqual(self.ask(p, True, 11)["ok"], True)
        self.assertFalse(json.loads(K.control_reply(p, b"nope"))["ok"])
        self.assertEqual(json.loads(K.control_reply(p, b'{"v":1,"args":{"active":1,"epoch":1}}'))["status"], 400)


class Sim(unittest.TestCase):
    def test_running_pods_publish_on_schedule_and_stop_when_deleted(self):
        c = Clock()
        sim = K.Simulator(clock=c)
        sim.apply("ADDED", pod_obj("probe-a", "u1", "ls-a"))
        sim.apply("ADDED", pod_obj("probe-b", "u2", "ls-b", phase="Pending"))        # not Running yet: not simulated
        self.assertEqual(list(sim.pods), ["u1"])
        c.t += 3
        kv, tel = sim.due()
        self.assertEqual([k for k, _ in kv], ["ls-a"])
        self.assertEqual(json.loads(tel[0][1])["source_id"], "src-1")
        self.assertEqual(sim.due(), ([], []))
        c.t += 2.1
        kv, tel = sim.due()
        self.assertEqual((len(kv), len(tel)), (1, 1))
        sim.apply("DELETED", pod_obj("probe-a", "u1", "ls-a"))
        c.t += 10
        self.assertEqual(sim.due(), ([], []))

    def test_inactive_pod_keeps_state_but_sends_no_telemetry_and_terminating_stops(self):
        c = Clock()
        sim = K.Simulator(clock=c)
        sim.apply("ADDED", pod_obj("probe-a", "u1", "ls-a", active="false"))
        c.t += 3
        kv, tel = sim.due()
        self.assertEqual((len(kv), len(tel)), (1, 0))
        sim.apply("MODIFIED", pod_obj("probe-a", "u1", "ls-a", deleting=True))
        self.assertEqual(sim.pods, {})

    def test_set_active_overrides_the_annotation(self):
        sim = K.Simulator(clock=Clock())
        sim.apply("ADDED", pod_obj("probe-a", "u1", "ls-a", active="false"))
        p = sim.pods["u1"]
        K.control_reply(p, b'{"v":1,"args":{"active":true,"epoch":5}}')
        sim.apply("MODIFIED", pod_obj("probe-a", "u1", "ls-a", active="false"))      # the annotation lags behind the verb
        self.assertTrue(sim.pods["u1"].active)

    def test_shards_partition_the_pods(self):
        uids = [f"uid-{i}" for i in range(200)]
        counts = [sum(K.in_shard(u, i, 4) for u in uids) for i in range(4)]
        self.assertEqual(sum(counts), 200)
        self.assertTrue(all(c > 20 for c in counts), counts)
        sims = [K.Simulator(shard=(i, 4), clock=Clock()) for i in range(4)]
        for u in uids:
            for s in sims:
                s.apply("ADDED", pod_obj(f"p-{u}", u, f"ls-{u}"))
        self.assertEqual(sum(len(s.pods) for s in sims), 200)


if __name__ == "__main__":
    unittest.main()
