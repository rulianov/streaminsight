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
        self.assertEqual((doc["data"]["shadow"], doc["data"]["active"], mid), (False, True, "probe/s1/b/s/3"))

    def test_shared_nats_is_refused(self):
        with self.assertRaises(SystemExit):
            refuse_shared("nats://nats.streaminsight-data.svc:4222")
        refuse_shared("nats://c14-nats.si-c14-bench.svc:4222")

    def test_shared_nats_is_refused_by_ip_too(self):
        for url in ("nats://10.43.12.34:4222", "10.42.0.77:4222", "nats://[fd00::5]:4222"):
            with self.assertRaises(SystemExit, msg=url):
                refuse_shared(url, resolve=lambda h: set())                       # a bare non-loopback IP could be the shared service or pod
        refuse_shared("nats://127.0.0.1:4222", resolve=lambda h: set())
        with self.assertRaises(SystemExit):
            refuse_shared("nats://10.43.12.34:4222", extra_ips="10.43.12.34")
        with self.assertRaises(SystemExit):
            refuse_shared("nats://alias.example:4222", resolve=lambda h: {"10.43.0.9"}, extra_ips="10.43.0.9")        # a name that resolves to a listed shared address
        shared = {"nats.streaminsight-data.svc": {"10.43.0.9"}, "nats.streaminsight-data.svc.cluster.local": {"10.43.0.9"}, "a-cname": {"10.43.0.9"}, "c14-nats.si-c14-bench.svc": {"10.43.7.7"}}
        with self.assertRaises(SystemExit):
            refuse_shared("nats://a-cname:4222", resolve=lambda h: shared.get(h, set()), extra_ips="")                # same address as the shared service names
        refuse_shared("nats://c14-nats.si-c14-bench.svc:4222", resolve=lambda h: shared.get(h, set()), extra_ips="")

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


class NatsSetup(unittest.TestCase):
    def test_stream_specs_follow_the_design(self):
        from si_loadgen.natssetup import seconds, stream_specs
        streams = {"telemetry": {"maxAge": "10m", "maxBytes": 1073741824}, "events": {"maxAge": "1h", "maxBytes": 268435456}, "kvStateShadow": {"maxBytes": 1},
                   "kvState": {"ttl": "90s", "maxBytes": 2}, "kvResults": {"maxBytes": 3}}
        specs = stream_specs(streams)
        self.assertEqual(specs["TELEMETRY"]["max_age"], 600)
        self.assertEqual(specs["EVENTS"]["max_age"], 3600)
        self.assertEqual(specs["SOURCE_STATE"]["ttl"], 90)
        self.assertEqual(set(specs), {"TELEMETRY", "EVENTS", "SOURCE_STATE_SHADOW", "SOURCE_STATE", "C14_RESULTS", "NODE_STATE_C14", "SOURCE_STATE_C14", "SI_LEGACY_BRIDGE_C14"})
        self.assertEqual(seconds("2h"), 7200)
        with self.assertRaises(ValueError):
            seconds("10")


class PgCaps(unittest.TestCase):
    def test_summarize_and_a_real_http_burst_against_a_stub_that_sheds_load(self):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from si_loadgen import pgcaps
        gate = threading.BoundedSemaphore(3)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if gate.acquire(blocking=False):
                    time.sleep(0.01)
                    gate.release()
                    self.send_response(200)
                else:
                    self.send_response(503)
                    self.send_header("Retry-After", "1")
                self.send_header("Content-Length", "0")
                self.end_headers()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/x"
        with ThreadPoolExecutor(max_workers=20) as ex:
            results = list(ex.map(lambda i: pgcaps.fire(url), range(200)))
        figures = pgcaps.summarize(results, [{"alarm-service-api": 2}, {"alarm-service-api": 3}], cap=3, pool_timeout_s=5, concurrency=20, idle_after={"alarm-service-api": 1})
        self.assertEqual((figures["peak_per_pod"], figures["hung"], figures["requests"]), (3.0, 0, 200))
        self.assertTrue(figures["idle_returns_to_min"])
        self.assertTrue({s for s, _ in results} <= {200, 503})
        self.assertEqual(figures["count_503"], sum(1 for s, _ in results if s == 503))
        bad = pgcaps.summarize([(0, 40.0), (200, 0.1)], [{"a": 4}], cap=3, pool_timeout_s=5, concurrency=40)
        self.assertEqual((bad["hung"], bad["peak_per_pod"]), (1, 4.0))

    def test_fire_detail_splits_the_time_and_worst_503_names_what_is_outside_the_handler(self):
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from si_loadgen import pgcaps

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                time.sleep(0.2)
                self.send_response(503)
                self.send_header("X-SI-Handler-Ms", "50.0")
                self.send_header("X-SI-Accept-Delay-Ms", "1.5")
                self.send_header("Content-Length", "0")
                self.end_headers()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = f"http://localhost:{srv.server_address[1]}"
        ip_url, host = pgcaps.resolve_once(base)
        self.assertTrue(ip_url.startswith("http://127.0.0.1:"))
        self.assertEqual(host, f"localhost:{srv.server_address[1]}")
        d = pgcaps.fire_detail(ip_url + "/x", host=host)
        self.assertEqual((d["status"], d["handler_ms"], d["accept_delay_ms"]), (503, 50.0, 1.5))
        self.assertLess(d["connect_s"], d["ttfb_s"])
        self.assertLessEqual(d["ttfb_s"], d["total_s"])
        worst = pgcaps.worst_503([d, {"status": 200, "total_s": 9.0, "connect_s": 0, "ttfb_s": 0, "handler_ms": None, "accept_delay_ms": None}])
        self.assertAlmostEqual(worst["outside_handler_s"], d["total_s"] - 0.05, places=2)
        self.assertIsNone(pgcaps.worst_503([{"status": 200, "total_s": 1.0}]))
        self.assertEqual(pgcaps.fire_detail("http://127.0.0.1:1/x", timeout=1)["status"], 0)         # refused = hung (0)

    def test_wait_for_min_polls_until_the_pool_has_shrunk(self):
        from si_loadgen import pgcaps
        now = [0.0]
        counts = iter([{"a": 3}, {"a": 3}, {"a": 2}, {"a": 1}])
        slept: list[float] = []

        def sleep(s):
            slept.append(s)
            now[0] += s
        last, took = pgcaps.wait_for_min(lambda: next(counts), 1, 150.0, poll_s=5.0, sleep=sleep, clock=lambda: now[0])
        self.assertEqual((last, took, slept), ({"a": 1}, 15.0, [5.0, 5.0, 5.0]))
        self.assertTrue(pgcaps.summarize([(200, 0.1)], [{"a": 3}], cap=3, pool_timeout_s=5, concurrency=40, idle_after=last)["idle_returns_to_min"])

    def test_wait_for_min_gives_up_after_the_wait_and_reports_the_counts(self):
        from si_loadgen import pgcaps
        now = [0.0]

        def sleep(s):
            now[0] += s
        last, took = pgcaps.wait_for_min(lambda: {"a": 3, "b": 1}, 1, 12.0, poll_s=5.0, sleep=sleep, clock=lambda: now[0])
        self.assertEqual((last, took), ({"a": 3, "b": 1}, None))
        self.assertEqual(now[0], 12.0)                                   # the last sleep is shortened to the remaining wait
        self.assertFalse(pgcaps.summarize([(200, 0.1)], [{"a": 3}], cap=3, pool_timeout_s=5, concurrency=40, idle_after=last)["idle_returns_to_min"])
        quiet, took = pgcaps.wait_for_min(lambda: {}, 1, 12.0, sleep=sleep, clock=lambda: now[0])           # no connection at all is "at min"
        self.assertEqual((quiet, took), ({}, 0.0))
