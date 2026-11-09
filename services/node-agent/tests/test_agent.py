from __future__ import annotations

import json
import signal
import threading
import unittest
from urllib.request import urlopen

from node_agent.agent import Agent, encode
from node_agent.collect import Collector
from node_agent.httpd import serve_http
from node_agent.metrics import Metrics

from .helpers import FakeHost, cgroupfs_layout, make_config, make_tree, tmpdir


class FakePublisher:
    def __init__(self):
        self.values, self.puts, self.ok = {}, [], 0.0
        self.closed = False

    def put(self, key, data):
        self.values[key] = json.loads(data)
        self.puts.append(key)

    def last_ok_at(self):
        return self.ok

    def close(self):
        self.closed = True


class Clock:
    def __init__(self, t=1_762_700_000.0):
        self.t = t

    def __call__(self):
        return self.t


def build(host=None):
    root = make_tree(tmpdir())
    cgroupfs_layout(root / "cgroup")
    cfg = make_config(root)
    clock, pub = Clock(), FakePublisher()
    agent = Agent(cfg, Collector(cfg, host or FakeHost(), clock=clock, interfaces=lambda: []), pub, Metrics(), clock)
    return agent, pub, clock


class AgentTests(unittest.TestCase):
    def test_step_publishes_both_keys_and_seq_is_monotonic(self):
        agent, pub, clock = build()
        agent.step()
        first = pub.values["tsanalyzer"]["seq"]
        agent.step()
        self.assertEqual(pub.puts, ["tsanalyzer", "tsanalyzer.pods", "tsanalyzer", "tsanalyzer.pods"])
        self.assertEqual(pub.values["tsanalyzer"]["seq"], first + 1)
        self.assertEqual(pub.values["tsanalyzer.pods"]["seq"], first + 1)
        self.assertGreater(first, 1_762_700_000_000)                    # starts at the start time in ms: monotonic across restarts

    def test_a_nan_is_refused_and_counted_and_the_next_sample_goes_out(self):
        host = FakeHost()
        host.cpu = float("nan")
        agent, pub, _ = build(host)
        agent.step()
        self.assertEqual(pub.puts, [])
        self.assertEqual(agent.metrics.get("node_agent_sample_failures_total"), 1)
        host.cpu = 1.0
        agent.step()
        self.assertEqual(len(pub.puts), 2)

    def test_encode_is_compact_json(self):
        self.assertEqual(encode({"a": [1, 2]}), b'{"a":[1,2]}')

    def test_healthz_grace_then_requires_recent_publish(self):
        agent, pub, clock = build()
        self.assertTrue(agent.healthy())                                # fresh process
        clock.t += 25
        self.assertFalse(agent.healthy())                               # nothing published for 25 s
        agent.step()
        pub.ok = clock.t
        self.assertTrue(agent.healthy())
        clock.t += 21
        self.assertFalse(agent.healthy())                               # NATS stuck: puts do not succeed

    def test_signal_handler_replaced_by_a_library_is_detected_and_repaired(self):
        agent, _, _ = build()
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            agent.install()
            self.assertTrue(agent.handlers_intact())
            signal.signal(signal.SIGTERM, lambda *a: None)              # what kopf's add_signal_handler did to source-controller
            self.assertFalse(agent.handlers_intact())
            self.assertTrue(agent.install())                            # reports that a foreign handler had replaced ours
            self.assertTrue(agent.handlers_intact())
            signal.raise_signal(signal.SIGTERM)
            self.assertTrue(agent.stop.is_set())
        finally:
            for s, h in old.items():
                signal.signal(s, h)

    def test_run_stops_on_signal_and_closes_the_publisher(self):
        agent, pub, _ = build()
        agent.cfg = agent.cfg.__class__(**{**agent.cfg.__dict__, "interval_s": 1.0})
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        t = threading.Timer(0.2, lambda: agent.stop.set())
        try:
            t.start()
            self.assertEqual(agent.run(), 0)
            self.assertTrue(pub.closed)
        finally:
            for s, h in old.items():
                signal.signal(s, h)

    def test_http_endpoints(self):
        agent, _, _ = build()
        httpd = serve_http(0, agent.healthy, agent.metrics, "127.0.0.1")
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            port = httpd.server_address[1]
            self.assertEqual(json.loads(urlopen(f"http://127.0.0.1:{port}/healthz").read()), {"status": "ok"})
            agent.step()
            text = urlopen(f"http://127.0.0.1:{port}/metrics").read().decode()
            self.assertIn("node_agent_samples_total 1", text)
        finally:
            httpd.shutdown()


if __name__ == "__main__":
    unittest.main()
