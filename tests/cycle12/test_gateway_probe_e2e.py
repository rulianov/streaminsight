"""probe-gateway 1.1.0 <-> NATS <-> probe-worker command handler, on the real wire format (a fake NATS server, real nats-py on both sides).

The gateway answers HTTP requests for an `engine=probe` source with probe-worker's replies; the same requests are also sent through the
UNMODIFIED baseline ApiHandler over a stub manager to prove the HTTP shape (status, body bytes, thumbnail headers) is the monolith's.
Also F-G1 (503 when the bus is down) and the in-use checker against media-catalog's contract.

    PYTHONPATH=src:services/probe-gateway/src:services/probe-worker/src python -m unittest tests.cycle12.test_gateway_probe_e2e
"""
from __future__ import annotations

import http.client as http_client
import importlib.util
import json
import sys
import threading
import time
import unittest
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
PW_TESTS = ROOT / "services" / "probe-worker" / "tests"


def load_package(name: str, directory: Path):
    spec = importlib.util.spec_from_file_location(name, directory / "__init__.py", submodule_search_locations=[str(directory)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)                                # type: ignore[union-attr]
    return module


load_package("pw_tests", PW_TESTS)
from pw_tests.fake_nats import FakeNats                            # noqa: E402
from pw_tests.helpers import wait_until                            # noqa: E402
from pw_tests.test_commands import Rig as CommandRig               # noqa: E402

from streamscope.app import ApiHandler                            # noqa: E402

from probe_gateway import log as gw_log                            # noqa: E402
from probe_gateway.api import Context, make_handler                # noqa: E402
from probe_gateway.config import Config                            # noqa: E402
from probe_gateway.informer import SourceCache                     # noqa: E402
from probe_gateway.metrics import Metrics                          # noqa: E402
from probe_gateway.natscmd import NatsBus                          # noqa: E402

from probe_worker.app import cmd_pattern                           # noqa: E402
from probe_worker.bus import Bus                                   # noqa: E402

gw_log.QUIET = True


def cr(source_id: str, engine: str = "probe") -> dict:
    from probe_gateway.crmap import cr_name
    return {"metadata": {"name": cr_name(source_id), "resourceVersion": "1", "annotations": {"streaminsight.io/engine": engine}},
            "spec": {"sourceId": source_id, "enabled": True}}


def http(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict[str, str], bytes]:
    conn = http_client.HTTPConnection("127.0.0.1", port, timeout=20)
    data = json.dumps(body).encode() if body is not None else None
    conn.request(method, path, data, {"Content-Type": "application/json"} if data else {})
    response = conn.getresponse()
    out = (response.status, {k.lower(): v for k, v in response.getheaders()}, response.read())
    conn.close()
    return out


class Fixture:
    def __init__(self) -> None:
        self.nats = FakeNats()
        self.rig = CommandRig("la", "LA")
        self.worker_bus = Bus(self.nats.url, "probe")
        self.worker_bus.start()
        assert self.worker_bus.wait_connected(5)
        self.worker_bus.subscribe_commands(cmd_pattern("la"), self.rig.commands)
        self.cache = SourceCache()
        self.cache.upsert(cr("la"))
        self.cache.upsert(cr("old", "legacy"))
        self.nats_bus = NatsBus(self.nats.url)
        wait_until(self.nats_bus.connected, what="gateway bus connected")
        self.cfg = replace(Config(), legacy_url="http://127.0.0.1:9", pod_name="gw", version="test")
        self.metrics = Metrics()
        self.ctx = Context(cfg=self.cfg, cache=self.cache, bus=self.nats_bus, metrics=self.metrics, informer=None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.ctx))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_port
        # the reference: the baseline handler over a manager that returns what the stub worker returns
        self.ref_rig = CommandRig("la", "LA")
        manager = self.ref_rig.ref
        manager.workers["la"] = self.ref_rig.ref_worker

        class Ref(ApiHandler):
            def log_message(self, *a):
                pass
        Ref.manager = manager
        self.ref = ThreadingHTTPServer(("127.0.0.1", 0), Ref)
        self.ref.daemon_threads = True
        threading.Thread(target=self.ref.serve_forever, daemon=True).start()
        self.ref_port = self.ref.server_port

    def close(self) -> None:
        for server in (self.server, self.ref):
            server.shutdown()
            server.server_close()
        self.nats_bus.close()
        self.worker_bus.stop(drain_s=0.2)
        self.nats.close()
        self.rig.close()
        self.ref_rig.close()


class E2ETests(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()

    def tearDown(self):
        self.f.close()

    def both(self, method, path, body=None):
        return http(self.f.port, method, path, body), http(self.f.ref_port, method, path, body)

    def test_thumbnail_image_and_headers_equal_the_baseline_handler(self):
        (status, headers, body), (ref_status, ref_headers, ref_body) = self.both("GET", "/api/streams/la/thumbnail")
        self.assertEqual((status, body), (ref_status, ref_body))
        for name in ("content-type", "x-thumbnail-age", "x-thumbnail-program", "x-thumbnail-pid", "cache-control"):
            self.assertEqual(headers[name], ref_headers[name], name)
        self.assertEqual(headers["x-si-upstream"], "probe")

    def test_thumbnail_profile_statuses(self):
        for profile, expected in (({"eligible": True, "reason": "pending"}, 202), ({"eligible": False, "reason": "AV1 in TS"}, 200)):
            self.f.rig.worker.thumb = (profile, None)
            self.f.ref_rig.ref_worker.thumb = (profile, None)
            time.sleep(1.1)                                                       # the gateway's 1 s single-flight cache
            (status, _, body), (ref_status, _, ref_body) = self.both("GET", "/api/streams/la/thumbnail")
            self.assertEqual((status, body), (ref_status, ref_body))
            self.assertEqual(status, expected)

    def test_pidstats_capture_record_trigger_bodies_equal_the_baseline(self):
        (s, _, b), (rs, _, rb) = self.both("GET", "/api/streams/la/pidstats?seconds=60")
        self.assertEqual((s, json.loads(b)), (rs, json.loads(rb)))
        (s, _, b), (rs, _, rb) = self.both("POST", "/api/capture", {"stream_id": "la", "mode": "record", "duration_s": 30, "include_buffer": True, "analyze": False})
        self.assertEqual((s, rs), (202, 202))
        self.assertEqual(json.loads(b)["duration_s"], json.loads(rb)["duration_s"])
        (s, _, b), (rs, _, rb) = self.both("POST", "/api/capture/stop", {"stream_id": "la"})
        self.assertEqual((s, json.loads(b)), (rs, json.loads(rb)))
        (s, _, b), (rs, _, rb) = self.both("POST", "/api/capture/trigger", {"stream_id": "la", "packet_loss": True})
        self.assertEqual((s, json.loads(b)), (rs, json.loads(rb)))
        (s, _, b), (rs, _, rb) = self.both("DELETE", "/api/capture/trigger", {"stream_id": "la"})
        self.assertEqual((s, json.loads(b)), (rs, json.loads(rb)))
        status, _, body = http(self.f.port, "POST", "/api/capture", {"stream_id": "la", "analyze": True})
        doc = json.loads(body)
        self.assertEqual((status, sorted(doc)), (201, ["analysis_id", "path"]))
        self.assertEqual(doc["analysis_id"], 41)

    def test_error_texts_cross_the_two_hops_unchanged(self):
        self.f.rig.worker.error = ValueError("a recording is already running on this input")
        status, _, body = http(self.f.port, "POST", "/api/capture", {"stream_id": "la", "mode": "record"})
        self.assertEqual((status, json.loads(body)), (400, {"error": "a recording is already running on this input"}))
        self.f.rig.worker.error = None

    def test_legacy_engine_sources_still_go_to_legacy(self):
        status, headers, _ = http(self.f.port, "GET", "/api/streams/old/pidstats")
        self.assertEqual(status, 502)                                              # legacy_url points nowhere in this rig
        self.assertEqual(headers["x-si-upstream"], "legacy-core")

    def test_in_use_checker_contract(self):
        path = str(self.f.rig.captures / "la-20260102-030405-rec-manual.ts")
        self.f.rig.worker.in_use_paths.add(path)
        status, _, body = http(self.f.port, "GET", "/v1/in-use?path=" + path.replace("/", "%2F"))
        self.assertEqual((status, json.loads(body)), (200, {"in_use": True, "reason": "stop the active recording before deleting it"}))
        status, _, body = http(self.f.port, "GET", "/v1/in-use?path=" + str(self.f.rig.captures / "la-20260102-030405-buffer.ts").replace("/", "%2F"))
        self.assertEqual((status, json.loads(body)), (200, {"in_use": False, "reason": ""}))
        status, _, body = http(self.f.port, "GET", "/v1/in-use?path=/c/other-20260102-030405-buffer.ts")
        self.assertEqual((status, json.loads(body)), (200, {"in_use": False, "reason": ""}))

    def test_no_active_probe_means_not_in_use_and_command_400(self):
        self.f.worker_bus.unsubscribe_commands()
        time.sleep(0.2)
        started = time.monotonic()
        status, _, body = http(self.f.port, "GET", "/api/streams/la/pidstats")
        self.assertEqual((status, json.loads(body)), (400, {"error": "receiver is starting or restarting; retry shortly"}))
        self.assertLess(time.monotonic() - started, 0.5)
        status, _, body = http(self.f.port, "GET", "/v1/in-use?path=/c/la-20260102-030405-buffer.ts")
        self.assertEqual((status, json.loads(body)), (200, {"in_use": False, "reason": ""}))


class BusDownTests(unittest.TestCase):
    """F-G1 with the real nats-py client on both ends."""

    def setUp(self):
        self.f = Fixture()

    def tearDown(self):
        self.f.close()

    def test_server_gone_gives_503_quickly(self):
        http(self.f.port, "GET", "/api/streams/la/pidstats")                      # warm
        self.f.nats.stop()
        wait_until(lambda: not self.f.nats_bus.connected(), what="gateway noticed")
        started = time.monotonic()
        status, _, body = http(self.f.port, "GET", "/api/streams/la/pidstats")
        self.assertEqual((status, json.loads(body)), (503, {"error": "probe command bus is unavailable; try again"}))
        self.assertLess(time.monotonic() - started, 0.5)
        status, _, body = http(self.f.port, "GET", "/v1/in-use?path=/c/la-20260102-030405-buffer.ts")
        self.assertEqual(status, 503)
        self.assertEqual(http(self.f.port, "GET", "/readyz")[0], 200)              # /readyz does not depend on NATS
        self.f.nats.restart()
        wait_until(self.f.nats_bus.connected, timeout=15, what="gateway reconnected")
        self.f.worker_bus.wait_connected(15)
        wait_until(lambda: json.loads(http(self.f.port, "GET", "/api/streams/la/pidstats")[2]).get("samples") is not None
                   if http(self.f.port, "GET", "/api/streams/la/pidstats")[0] == 200 else False, timeout=15, what="commands again")

    def test_blackholed_server_gives_503_after_the_flush_not_400(self):
        http(self.f.port, "GET", "/api/streams/la/pidstats")                      # warm
        self.f.nats.blackhole()
        started = time.monotonic()
        status, _, body = http(self.f.port, "POST", "/v1/probe/la/state", {})       # state: 2 s timeout, then flush(1 s) fails
        elapsed = time.monotonic() - started
        self.assertEqual((status, json.loads(body)), (503, {"error": "probe command bus is unavailable; try again"}))
        self.assertGreater(elapsed, 1.9)
        self.assertLess(elapsed, 2 + 1 + 1.0)                                       # verb timeout + at most the 1 s flush
        self.assertEqual(self.f.metrics.get("gateway_nats_total", outcome="bus_down"), 1)

    def test_a_slow_probe_is_still_a_400_timeout(self):
        orig = self.f.rig.worker.pid_stats

        def slow(seconds):
            time.sleep(12)
            return orig(seconds)
        self.f.rig.worker.pid_stats = slow
        self.f.ctx.cfg = replace(self.f.cfg)                                        # (the verb timeout is fixed at 10 s; the server stays reachable)
        started = time.monotonic()
        status, _, body = http(self.f.port, "GET", "/api/streams/la/pidstats")
        self.assertEqual((status, json.loads(body)), (400, {"error": "receiver command timed out"}))
        self.assertLess(time.monotonic() - started, 10 + 1.5)


if __name__ == "__main__":
    unittest.main()
