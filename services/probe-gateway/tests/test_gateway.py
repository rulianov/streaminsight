"""probe-gateway locally: pass-through parity with legacy-core, engine=probe answers against the unmodified baseline handler, NATS error
texts, single-flight, routing changes, history upstream, method-split fallback and the NatsBus adapter."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from pathlib import Path

from probe_gateway import natscmd
from probe_gateway.cache import SingleFlight
from probe_gateway.crmap import cr_name
from probe_gateway.natscmd import BusTimeout, BusUnavailable, NatsBus, NoResponders, Reply

from .legacy_harness import call
from .rigs import Baseline, FakeBus, GatewayRig, Stub, json_reply, stream, wait_until

IMAGE = b"\xff\xd8\xff\xe0JFIF-fake-jpeg-bytes" * 20
PROFILE = {"eligible": True, "age_s": 2, "program": 1, "pid": 256}


class StubManager:
    """What legacy's MonitorManager would return; the baseline ApiHandler turns it into HTTP."""
    settings = {"access_log": False}

    def __init__(self):
        self.mode = "image"

    def thumbnail(self, stream_id):
        if self.mode == "image":
            return PROFILE, IMAGE
        if self.mode == "generating":
            return {"eligible": True, "reason": "generating"}, None
        if self.mode == "ineligible":
            return {"eligible": False, "reason": "No single program with video"}, None
        raise ValueError("receiver command timed out")

    def pid_stats(self, stream_id, seconds):
        if self.mode == "error":
            raise ValueError("input is not running")
        return {"seconds": seconds, "pids": {"256": {"min": 1, "avg": 2.5, "max": 4}}}

    def start_recording(self, stream_id, duration, include_buffer, analyze, meta):
        return {"name": "rec.ts", "stream_id": stream_id, "duration_s": duration, "include_buffer": include_buffer, "analyze": analyze, "meta": meta}

    def capture_buffer(self, stream_id, meta):
        return Path("/captures/buf.ts")

    def analyze_async(self, capture):
        return 5

    def stop_recording(self, stream_id):
        if self.mode == "error":
            raise ValueError("stream is not running")
        return {"stopped": True, "path": "/captures/rec.ts"}

    def arm_trigger(self, stream_id, data):
        return {"armed": True, "spec": {k: v for k, v in data.items() if k != "stream_id"}}

    def disarm_trigger(self, stream_id):
        return {"armed": False}


def bus_for(manager: StubManager) -> FakeBus:
    """A fake probe that answers like the stub manager (this is what cycle 12's probe pod must implement)."""
    def handler(subject, payload, headers, timeout):
        verb = subject.rsplit(".", 1)[-1]
        sid = subject.split(".")[4]
        args = json.loads(payload)["args"]
        try:
            if verb == "thumbnail":
                profile, image = manager.thumbnail(sid)
                if image:
                    return Reply({"Si-Content-Type": "image/jpeg", "Si-Status": "200",
                                  "Si-Header-X-Thumbnail-Age": str(profile.get("age_s", 0) or 0),
                                  "Si-Header-X-Thumbnail-Program": str(profile.get("program", "")),
                                  "Si-Header-X-Thumbnail-PID": str(profile.get("pid", ""))}, image)
                return json_reply(profile)
            if verb == "pidstats":
                return json_reply(manager.pid_stats(sid, args["seconds"]))
            if verb == "record_start":
                return json_reply(manager.start_recording(sid, args["duration_s"], args["include_buffer"], args["analyze"], args["meta"]))
            if verb == "capture":
                capture = manager.capture_buffer(sid, args["meta"])
                return json_reply({"path": str(capture), "analysis_id": manager.analyze_async(capture) if args["analyze"] else None})
            if verb == "record_stop":
                return json_reply(manager.stop_recording(sid))
            if verb == "trigger_arm":
                return json_reply(manager.arm_trigger(sid, args["spec"]))
            if verb == "trigger_disarm":
                return json_reply(manager.disarm_trigger(sid))
        except ValueError as exc:
            return json_reply(ok=False, status=400, error=str(exc))
        raise AssertionError(verb)
    return FakeBus(handler)


def same(test, a, b, what, bytes_exact=True):
    test.assertEqual(a[0], b[0], f"{what}: status")
    for header in ("Content-Type", "Cache-Control", "X-Thumbnail-Age", "X-Thumbnail-Program", "X-Thumbnail-Pid", "Content-Length"):
        test.assertEqual(a[1].get(header), b[1].get(header), f"{what}: {header}")
    test.assertEqual(a[2], b[2], f"{what}: body bytes")


class PassThroughTests(unittest.TestCase):
    """engine=legacy (all sources in this cycle): gateway and legacy-core must give the same answers."""

    @classmethod
    def setUpClass(cls):
        cls.rig = GatewayRig([stream("a"), stream("b")], bus=None)

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    def both(self, method, path, body=None, headers=None):
        r = call(self.rig.port, method, path, body, headers)
        d = call(self.rig.direct.port, method, path, body, headers)
        self.assertEqual(r[0], d[0], f"{method} {path}: {r[2][:200]!r} / {d[2][:200]!r}")
        for header in ("Content-Type", "Cache-Control", "Content-Length"):
            self.assertEqual(r[1].get(header), d[1].get(header), f"{method} {path}: {header}")
        if method == "HEAD":
            self.assertEqual(r[2], b"")
        elif "json" in (d[1].get("Content-Type") or ""):
            self.assertEqual(json.loads(r[2]), json.loads(d[2]), f"{method} {path}")
        else:
            self.assertEqual(r[2], d[2])
        self.assertEqual(r[1]["X-Served-By"], "probe-gateway")
        return r

    def test_get_family(self):
        for path in ("/api/streams/a/thumbnail", "/api/streams/unknown/thumbnail", "/api/streams/a/pidstats", "/api/streams/a/pidstats?seconds=30",
                     "/api/streams/a/pidstats?seconds=x", "/api/streams/a/srt?since=1000&until=1600", "/api/streams/a/bitrates?since=1000&until=1600", "/api/streams/a/series?since=1000&until=1600",
                     "/api/streams/a/series?since=1&until=0", "/api/streams/a/other", "/api/streams/", "/api/streams", "/api/streams/a/b/thumbnail"):
            self.both("GET", path)
        self.both("HEAD", "/api/streams/a/thumbnail")
        self.both("HEAD", "/api/streams/a/srt?since=1000&until=1600")

    def test_capture_family(self):
        for method, path, body in (
                ("POST", "/api/capture", {"stream_id": "a"}), ("POST", "/api/capture", {"stream_id": "a", "mode": "record", "duration_s": 5}),
                ("POST", "/api/capture", {"stream_id": "nope"}), ("POST", "/api/capture", {}), ("POST", "/api/capture", "{ nope"),
                ("POST", "/api/capture/stop", {"stream_id": "a"}), ("POST", "/api/capture/stop", {}),
                ("POST", "/api/capture/trigger", {"stream_id": "a", "kind": "pid"}), ("POST", "/api/capture/trigger", {}),
                ("DELETE", "/api/capture/trigger", {"stream_id": "a"}), ("DELETE", "/api/capture/trigger", {"stream_id": "nope"}),
                ("DELETE", "/api/capture/trigger", {}), ("GET", "/api/capture", None), ("PUT", "/api/capture/stop", {"stream_id": "a"}),
                ("OPTIONS", "/api/capture/trigger", None)):
            self.both(method, path, body)

    def test_oversized_json_body_is_refused_like_legacy(self):
        r = call(self.rig.port, "POST", "/api/capture", b"x", {"Content-Type": "application/json"}, advertise_length=(1 << 20) + 1)
        d = call(self.rig.direct.port, "POST", "/api/capture", b"x", {"Content-Type": "application/json"}, advertise_length=(1 << 20) + 1)
        self.assertEqual((r[0], r[2]), (d[0], d[2]))

    def test_legacy_down_is_a_502_json(self):
        rig = GatewayRig([], with_legacy=False)
        try:
            status, headers, body = call(rig.port, "GET", "/api/streams/a/thumbnail")
            self.assertEqual((status, json.loads(body)), (502, {"error": "legacy-core is unavailable; try again"}))
        finally:
            rig.close()


class ProbeParityTests(unittest.TestCase):
    """engine=probe: answers over NATS equal what the unmodified handler returns for the same manager results."""

    def setUp(self):
        self.manager = StubManager()
        self.baseline = Baseline(self.manager)
        self.rig = GatewayRig([], bus=bus_for(self.manager), with_legacy=False)
        self.rig.probe_source("live")

    def tearDown(self):
        self.rig.close()
        self.baseline.close()

    def both(self, method, path, body=None, what=None):
        r = call(self.rig.port, method, path, body)
        d = call(self.baseline.port, method, path, body)
        same(self, r, d, what or f"{method} {path}")
        self.assertEqual(r[1]["X-Served-By"], "probe-gateway")
        return r

    def test_thumbnail_image_headers_and_bytes(self):
        r = self.both("GET", "/api/streams/live/thumbnail")
        self.assertEqual(r[0], 200)
        self.assertEqual(r[2], IMAGE)
        self.assertEqual((r[1]["X-Thumbnail-Age"], r[1]["X-Thumbnail-Program"], r[1]["X-Thumbnail-Pid"]), ("2", "1", "256"))
        self.assertEqual(r[1]["X-Si-Upstream"], "probe")

    def test_thumbnail_profiles_and_errors(self):
        for mode, status in (("generating", 202), ("ineligible", 200), ("timeout", 400)):
            self.manager.mode = mode
            time.sleep(1.1)                                           # past the 1 s thumbnail cache
            r = self.both("GET", "/api/streams/live/thumbnail", what=mode)
            self.assertEqual(r[0], status)

    def test_pidstats(self):
        self.both("GET", "/api/streams/live/pidstats")
        self.both("GET", "/api/streams/live/pidstats?seconds=5")                  # clamped to 10
        self.both("GET", "/api/streams/live/pidstats?seconds=99999")              # clamped to 3600
        self.both("GET", "/api/streams/live/pidstats?seconds=x")                  # int() error text
        self.assertEqual([r[1]["args"]["seconds"] for r in self.rig.bus.requests if r[0].endswith("pidstats")], [900, 10, 3600])
        self.manager.mode = "error"
        self.both("GET", "/api/streams/live/pidstats")

    def test_capture_record_stop_trigger(self):
        self.both("POST", "/api/capture", {"stream_id": "live"})
        self.both("POST", "/api/capture", {"stream_id": "live", "analyze": False, "meta": {"a": 1}})
        r = self.both("POST", "/api/capture", {"stream_id": "live", "mode": "record", "duration_s": 30, "include_buffer": True, "meta": {"n": "x"}})
        self.assertEqual(r[0], 202)
        self.both("POST", "/api/capture", {"stream_id": "live", "mode": "record"})
        self.both("POST", "/api/capture", {"stream_id": "live", "mode": "record", "duration_s": "abc"})   # float() error text
        self.both("POST", "/api/capture/stop", {"stream_id": "live"})
        self.manager.mode = "error"
        self.both("POST", "/api/capture/stop", {"stream_id": "live"})
        self.manager.mode = "image"
        r = self.both("POST", "/api/capture/trigger", {"stream_id": "live", "kind": "pid", "pid": 256})
        self.assertEqual(r[0], 201)
        r = self.both("DELETE", "/api/capture/trigger", {"stream_id": "live"})
        self.assertEqual(json.loads(r[2]), {"trigger": {"armed": False}})

    def test_headers_carry_request_id_and_timeout(self):
        call(self.rig.port, "GET", "/api/streams/live/pidstats")
        subject, body, headers, timeout = self.rig.bus.requests[-1]
        self.assertEqual(subject, "si.v1.probe.cmd.live.pidstats")
        self.assertEqual(body, {"v": 1, "args": {"seconds": 900}})
        self.assertTrue(headers["Si-Request-Id"])
        self.assertEqual((headers["Si-Timeout-Ms"], timeout), ("10000", 10.0))


class ErrorMappingTests(unittest.TestCase):
    def rig(self, handler):
        rig = GatewayRig([], bus=FakeBus(handler), with_legacy=False)
        rig.probe_source("live")
        return rig

    def test_bus_failures_use_the_legacy_texts(self):
        def raiser(exc):
            def handler(*a):
                raise exc
            return handler
        for exc, status, text in ((NoResponders(), 400, "receiver is starting or restarting; retry shortly"),
                                  (BusTimeout(), 400, "receiver command timed out"),
                                  (BusUnavailable(), 503, "probe command bus is unavailable; try again")):
            rig = self.rig(raiser(exc))
            try:
                for method, path, body in (("GET", "/api/streams/live/pidstats", None), ("POST", "/api/capture/stop", {"stream_id": "live"}),
                                           ("DELETE", "/api/capture/trigger", {"stream_id": "live"})):
                    s, _, b = call(rig.port, method, path, body)
                    self.assertEqual((s, json.loads(b)), (status, {"error": text}), path)
            finally:
                rig.close()

    def test_no_responders_is_fast(self):
        rig = self.rig(lambda *a: (_ for _ in ()).throw(NoResponders()))
        try:
            started = time.monotonic()
            call(rig.port, "GET", "/api/streams/live/pidstats")
            self.assertLess(time.monotonic() - started, 0.1)
        finally:
            rig.close()

    def test_probe_side_errors_keep_status_and_text(self):
        rig = self.rig(lambda *a: json_reply(ok=False, status=409, error="busy recording"))
        try:
            s, _, b = call(rig.port, "POST", "/api/capture/stop", {"stream_id": "live"})
            self.assertEqual((s, json.loads(b)), (409, {"error": "busy recording"}))
            rig.bus.handler = lambda *a: Reply({}, b"not json")
            s, _, b = call(rig.port, "GET", "/api/streams/live/pidstats")
            self.assertEqual(s, 500)
        finally:
            rig.close()

    def test_bus_missing_entirely(self):
        rig = GatewayRig([], bus=None, with_legacy=False)
        rig.probe_source("live")
        try:
            self.assertEqual(call(rig.port, "GET", "/api/streams/live/pidstats")[0], 503)
        finally:
            rig.close()

    def test_disabled_probe_source_texts(self):
        rig = self.rig(lambda *a: json_reply({}))
        rig.probe_source("off", enabled=False)
        try:
            self.assertEqual(json.loads(call(rig.port, "GET", "/api/streams/off/thumbnail")[2]), {"eligible": False, "reason": "Input is disabled"})
            self.assertEqual(call(rig.port, "GET", "/api/streams/off/thumbnail")[0], 200)
            for method, path, body, text in (("GET", "/api/streams/off/pidstats", None, "input is not running"),
                                             ("POST", "/api/capture", {"stream_id": "off"}, "stream is not running"),
                                             ("POST", "/api/capture/stop", {"stream_id": "off"}, "stream is not running"),
                                             ("POST", "/api/capture/trigger", {"stream_id": "off"}, "stream is not running"),
                                             ("DELETE", "/api/capture/trigger", {"stream_id": "off"}, "stream is not running")):
                s, _, b = call(rig.port, method, path, body)
                self.assertEqual((s, json.loads(b)), (400, {"error": text}), path)
            self.assertEqual(rig.bus.requests, [])
        finally:
            rig.close()


class SingleFlightTests(unittest.TestCase):
    def test_ten_parallel_thumbnail_gets_make_one_nats_request(self):
        gate = threading.Event()

        def handler(*a):
            gate.wait(2)
            return Reply({"Si-Content-Type": "image/jpeg", "Si-Status": "200"}, IMAGE)

        rig = GatewayRig([], bus=FakeBus(handler), with_legacy=False)
        rig.probe_source("live")
        try:
            results = []
            threads = [threading.Thread(target=lambda: results.append(call(rig.port, "GET", "/api/streams/live/thumbnail")[0])) for _ in range(10)]
            [t.start() for t in threads]
            time.sleep(0.3)
            gate.set()
            [t.join() for t in threads]
            self.assertEqual(results, [200] * 10)
            self.assertEqual(len(rig.bus.requests), 1)
            call(rig.port, "GET", "/api/streams/live/thumbnail")                       # within the 1 s cache
            self.assertEqual(len(rig.bus.requests), 1)
            time.sleep(1.1)
            call(rig.port, "GET", "/api/streams/live/thumbnail")
            self.assertEqual(len(rig.bus.requests), 2)
        finally:
            rig.close()

    def test_failures_are_shared_but_not_cached(self):
        clock = {"t": 0.0}
        flights = SingleFlight(1.0, clock=lambda: clock["t"])
        calls = []

        def boom():
            calls.append(1)
            raise BusTimeout()

        with self.assertRaises(BusTimeout):
            flights.do("k", boom)
        with self.assertRaises(BusTimeout):
            flights.do("k", boom)
        self.assertEqual(len(calls), 2)
        self.assertEqual(flights.do("k", lambda: "ok"), "ok")
        self.assertEqual(flights.do("k", lambda: "newer"), "ok")
        clock["t"] = 1.5
        self.assertEqual(flights.do("k", lambda: "newer"), "newer")


class RoutingTests(unittest.TestCase):
    def test_engine_annotation_selects_the_path_and_changes_follow_the_watch(self):
        legacy = Stub(body=b'{"from":"legacy"}')
        bus = FakeBus(lambda *a: json_reply({"seconds": 10}))
        rig = GatewayRig([], bus=bus, with_legacy=False, legacy_url=legacy.url)
        try:
            call(rig.port, "GET", "/api/streams/x/pidstats")
            self.assertEqual(len(legacy.seen), 1)                                     # unknown id -> legacy
            rig.probe_source("x", engine=None)                                       # CR without annotation = legacy
            call(rig.port, "GET", "/api/streams/x/pidstats")
            self.assertEqual((len(legacy.seen), len(bus.requests)), (2, 0))
            rig.probe_source("x", engine="probe")
            r = call(rig.port, "GET", "/api/streams/x/pidstats")
            self.assertEqual((len(legacy.seen), len(bus.requests), r[1]["X-Si-Upstream"]), (2, 1, "probe"))
            rig.kube.put("x", engine="legacy")
            wait_until(lambda: json.loads(call(rig.port, "GET", "/api/streams/x/pidstats")[2]) == {"from": "legacy"}, what="flip back")
            rig.kube.remove("x")
            wait_until(lambda: rig.cache.by_source_id("x") is None, what="delete event")
        finally:
            rig.close()
            legacy.close()

    def test_history_goes_to_history_url_everything_else_to_legacy(self):
        legacy, history = Stub(body=b'{"who":"legacy"}'), Stub(body=b'{"who":"history"}')
        rig = GatewayRig([], bus=None, with_legacy=False, legacy_url=legacy.url, history_url=history.url)
        rig.probe_source("x", engine="probe")
        try:
            for suffix in ("bitrates", "srt", "series"):
                r = call(rig.port, "GET", f"/api/streams/x/{suffix}?since=1")
                self.assertEqual((json.loads(r[2]), r[1]["X-Si-Upstream"]), ({"who": "history"}, "history"), suffix)
            self.assertEqual(history.seen[0][1], "/api/streams/x/bitrates?since=1")
            self.assertEqual(json.loads(call(rig.port, "GET", "/api/streams/x/unknown")[2]), {"who": "legacy"})
            self.assertEqual(legacy.seen[-1][1], "/api/streams/x/unknown")
        finally:
            rig.close()
            legacy.close()
            history.close()

    def test_method_split_fallback_hands_writes_to_the_registry(self):
        legacy, registry = Stub(body=b'{"who":"legacy"}'), Stub(status=201, body=b'{"who":"registry"}')
        rig = GatewayRig([], bus=None, with_legacy=False, legacy_url=legacy.url, registry_url=registry.url)
        try:
            r = call(rig.port, "POST", "/api/streams", {"id": "n"})
            self.assertEqual((r[0], json.loads(r[2])), (201, {"who": "registry"}))
            self.assertEqual(registry.seen[0][2], b'{"id": "n"}')
            self.assertEqual(json.loads(call(rig.port, "DELETE", "/api/streams/n")[2]), {"who": "registry"})
            self.assertEqual(json.loads(call(rig.port, "GET", "/api/streams/n/srt")[2]), {"who": "legacy"})      # reads stay
            self.assertEqual(json.loads(call(rig.port, "POST", "/api/capture/stop", {"stream_id": "n"})[2]), {"who": "legacy"})
        finally:
            rig.close()
            legacy.close()
            registry.close()

    def test_without_the_fallback_writes_to_streams_go_to_legacy(self):
        legacy = Stub(body=b'{"who":"legacy"}')
        rig = GatewayRig([], bus=None, with_legacy=False, legacy_url=legacy.url)
        try:
            self.assertEqual(json.loads(call(rig.port, "POST", "/api/streams", {"id": "n"})[2]), {"who": "legacy"})
        finally:
            rig.close()
            legacy.close()


class V1ProbeTests(unittest.TestCase):
    def test_v1_probe(self):
        rig = GatewayRig([], bus=FakeBus(lambda s, p, h, t: json_reply({"in_use": False, "args": json.loads(p)["args"]})), with_legacy=False)
        rig.probe_source("live")
        rig.probe_source("old", engine=None)
        try:
            r = call(rig.port, "POST", "/v1/probe/live/in_use", {"args": {"path": "/x.ts"}})
            self.assertEqual((r[0], json.loads(r[2])), (200, {"in_use": False, "args": {"path": "/x.ts"}}))
            self.assertEqual(call(rig.port, "POST", "/v1/probe/old/state", {})[0], 409)
            self.assertEqual(json.loads(call(rig.port, "POST", "/v1/probe/old/state", {})[2]), {"error": "source is run by legacy-core"})
            self.assertEqual(call(rig.port, "POST", "/v1/probe/ghost/state", {})[0], 404)
            self.assertEqual(call(rig.port, "POST", "/v1/probe/live/rm_rf", {})[0], 404)
            self.assertEqual(call(rig.port, "POST", "/v1/probe/live/state", "[]")[0], 400)
        finally:
            rig.close()

    def test_health_ready_metrics(self):
        rig = GatewayRig([], bus=None, with_legacy=False)
        try:
            self.assertEqual(call(rig.port, "GET", "/healthz")[0], 200)
            self.assertEqual(call(rig.port, "GET", "/readyz")[0], 200)
            rig.informer._watching = False
            self.assertEqual(call(rig.port, "GET", "/readyz")[0], 503)
            self.assertIn("gateway_sources", call(rig.port, "GET", "/metrics")[2].decode())
        finally:
            rig.close()


class ProxyTests(unittest.TestCase):
    def test_streaming_head_and_big_bodies(self):
        big = bytes(range(256)) * 4096                                              # 1 MiB
        legacy = Stub(body=big, headers={"X-Thumbnail-Age": "3", "Content-Disposition": 'attachment; filename="x"'})
        rig = GatewayRig([], bus=None, with_legacy=False, legacy_url=legacy.url)
        try:
            r = call(rig.port, "GET", "/api/streams/x/thumbnail")
            self.assertEqual((r[2], r[1]["X-Thumbnail-Age"], r[1]["Content-Disposition"]), (big, "3", 'attachment; filename="x"'))
            h = call(rig.port, "HEAD", "/api/streams/x/thumbnail")
            self.assertEqual((h[2], h[1]["Content-Length"]), (b"", str(len(big))))
        finally:
            rig.close()
            legacy.close()


class WireFormatTests(unittest.TestCase):
    def test_cr_names_are_pinned_to_the_registry_vectors(self):
        for source_id, name in (("SPORTS2", "ls-sports2-1dda7fd2fd"), ("sports2", "ls-sports2-b710fce7e4"), ("a_b", "ls-a-b-648fa9b31b"),
                                ("NEWS1-SRT-DIRECT-MAIN", "ls-news1-srt-direct-main-f855cf9d2b"), ("café", "ls-caf-850f7dc439"),
                                ("東京", "ls-130016b259")):
            self.assertEqual(cr_name(source_id), name)

    def test_subject_tokens(self):
        for bad in ("a.b", "a*", "a>", "a b", "", "a\nb"):
            self.assertFalse(natscmd.valid_subject_token(bad))
        self.assertTrue(natscmd.valid_subject_token("café_1-A"))
        self.assertEqual(natscmd.subject("x", "thumbnail"), "si.v1.probe.cmd.x.thumbnail")

    def test_decode(self):
        self.assertEqual(natscmd.decode(Reply({}, b'{"ok":true,"result":{"a":1}}')).result, {"a": 1})
        failed = natscmd.decode(Reply({}, b'{"ok":false,"status":409,"error":"busy"}'))
        self.assertEqual((failed.ok, failed.status, failed.error), (False, 409, "busy"))
        binary = natscmd.decode(Reply({"Si-Content-Type": "image/jpeg", "Si-Status": "200", "Si-Header-X-Thumbnail-Age": "2"}, b"JPEG"))
        self.assertEqual((binary.binary, binary.body, binary.headers), (True, b"JPEG", {"X-Thumbnail-Age": "2"}))


class NatsBusTests(unittest.TestCase):
    """The nats-py adapter against a fake connection (no NATS server is available offline: the real wire is gate G7)."""

    class Msg:
        def __init__(self, data, headers=None):
            self.data, self.headers = data, headers

    class Conn:
        is_connected = True

        flush_error = None
        flushed = False

        def __init__(self, behaviour):
            self.behaviour, self.seen = behaviour, []

        async def request(self, subject, payload, timeout=0.5, headers=None):
            self.seen.append((subject, payload, timeout, headers))
            return await self.behaviour(subject, payload, timeout)

        async def flush(self, timeout=1):
            if self.flush_error is not None:
                raise self.flush_error
            self.flushed = True

        async def close(self):
            self.is_connected = False

    def bus(self, behaviour):
        conn = self.Conn(behaviour)

        async def connector():
            return conn

        return NatsBus("nats://unused", connector=connector), conn

    def test_success_and_headers(self):
        async def ok(*a):
            return self.Msg(b'{"ok":true,"result":1}', {"Si-X": "1"})
        bus, conn = self.bus(ok)
        reply = bus.request("si.v1.probe.cmd.a.state", b"{}", {"Si-Request-Id": "r"}, 2.0)
        self.assertEqual((reply.data, reply.headers), (b'{"ok":true,"result":1}', {"Si-X": "1"}))
        self.assertEqual(conn.seen[0][3], {"Si-Request-Id": "r"})
        bus.close()

    def test_error_mapping(self):
        import nats.errors as errors
        for raised, expected in ((errors.NoRespondersError(), NoResponders), (errors.TimeoutError(), BusTimeout),
                                 (asyncio.TimeoutError(), BusTimeout), (errors.ConnectionClosedError(), BusUnavailable),
                                 (errors.NoServersError(), BusUnavailable), (OSError("refused"), BusUnavailable)):
            async def fail(*a, _e=raised):
                raise _e
            bus, _ = self.bus(fail)
            with self.assertRaises(expected):
                bus.request("s", b"{}", {}, 1.0)
            bus.close()


class BusDownTests(unittest.TestCase):
    """F-G1 (docs/design/cycle12-probe-worker.md section 7): 503 when the bus is down, 400 only when the probe is slow."""

    def bus(self, behaviour, **attrs):
        conn = NatsBusTests.Conn(behaviour)
        for key, value in attrs.items():
            setattr(conn, key, value)

        async def connector():
            return conn

        return NatsBus("nats://unused", connector=connector), conn

    def test_not_connected_is_refused_at_once_without_publishing(self):
        async def never(*a):
            raise AssertionError("nats-py would buffer this publish")
        bus, conn = self.bus(never, is_connected=False)
        started = time.monotonic()
        with self.assertRaises(BusUnavailable):
            bus.request("s", b"{}", {}, 5.0)
        self.assertLess(time.monotonic() - started, 0.1)
        self.assertEqual(conn.seen, [])
        bus.close()

    def test_closed_client_is_refused_at_once(self):
        async def never(*a):
            raise AssertionError("no request on a closed client")

        class Closed(NatsBusTests.Conn):
            is_closed = True
            is_connected = False
        conn = Closed(never)

        async def connector():
            return conn
        bus = NatsBus("nats://unused", connector=connector)
        with self.assertRaises(BusUnavailable):
            bus.request("s", b"{}", {}, 5.0)
        bus.close()

    def test_timeout_with_a_dead_connection_is_503(self):
        import nats.errors as errors

        async def silent(*a):
            raise errors.TimeoutError()
        bus, conn = self.bus(silent, flush_error=errors.TimeoutError())
        with self.assertRaises(BusUnavailable):
            bus.request("s", b"{}", {}, 0.5)
        bus.close()

    def test_timeout_with_a_live_connection_is_a_slow_probe(self):
        import nats.errors as errors

        async def silent(*a):
            raise errors.TimeoutError()
        bus, conn = self.bus(silent)
        with self.assertRaises(BusTimeout):
            bus.request("s", b"{}", {}, 0.5)
        self.assertTrue(conn.flushed)
        bus.close()

    def test_no_responders_does_not_flush(self):
        import nats.errors as errors

        async def none(*a):
            raise errors.NoRespondersError()
        bus, conn = self.bus(none)
        with self.assertRaises(NoResponders):
            bus.request("s", b"{}", {}, 0.5)
        self.assertFalse(conn.flushed)
        bus.close()

    def test_connection_options_detect_a_blackhole_within_about_30_seconds(self):
        options = NatsBus.connect_options()
        self.assertEqual((options["ping_interval"], options["max_outstanding_pings"]), (10, 2))
        self.assertNotIn("retry_on_failed_connect", options)      # not a nats-py option (TypeError)
        self.assertEqual(options["max_reconnect_attempts"], -1)

    def test_http_answers_through_the_real_adapter(self):
        import nats.errors as errors

        async def silent(*a):
            raise errors.TimeoutError()
        for flush_error, status, text, outcome in ((errors.TimeoutError(), 503, "probe command bus is unavailable; try again", "bus_down"),
                                                   (None, 400, "receiver command timed out", "timeout")):
            bus, _ = self.bus(silent, flush_error=flush_error)
            rig = GatewayRig([], bus=bus, with_legacy=False)
            rig.probe_source("live")
            try:
                s, _, b = call(rig.port, "GET", "/api/streams/live/pidstats")
                self.assertEqual((s, json.loads(b)), (status, {"error": text}))
                self.assertEqual(rig.metrics.get("gateway_nats_total", outcome=outcome), 1)
            finally:
                rig.close()
                bus.close()


class InUseTests(unittest.TestCase):
    def test_owner_is_the_longest_id_followed_by_a_stamp(self):
        from probe_gateway.api import owner_of
        ids = ["la", "la-2", "a", "SPORTS1-VVC"]
        self.assertEqual(owner_of("la-20260102-030405-buffer.ts", ids), "la")
        self.assertEqual(owner_of("la-2-20260102-030405-rec-30s.ts", ids), "la-2")
        self.assertEqual(owner_of("SPORTS1-VVC-20260102-030405-trigger-alarm.ts", ids), "SPORTS1-VVC")
        self.assertIsNone(owner_of("la-2-note.ts", ids))
        self.assertIsNone(owner_of("lab-20260102-030405-buffer.ts", ids))
        self.assertIsNone(owner_of("upload.ts", ids))
        self.assertIsNone(owner_of("la-2026-0102-030405-x.ts", ids))

    def test_names_with_a_utc_offset(self):
        """cycle 23 U4d: new names carry the server's UTC offset ([+-]hhmm, also +0000 and positive ones); old names none."""
        from probe_gateway.api import owner_of
        from streamscope.monitor import CAPTURE_NAME
        ids = ["la", "la-2", "SPORTS1-VVC"]
        cases = [("la-20261111-134702-0500-buffer.ts", "la"), ("la-20261111-134702+0530-buffer.ts", "la"),
                 ("la-20261111-134702+0000-rec-30s.ts", "la"), ("la-2-20261111-134702-0000-trigger-alarm.ts", "la-2"),
                 ("la-2-20261111-134702+1245-buffer.ts", "la-2"), ("SPORTS1-VVC-20261111-134702+0100-buffer.ts", "SPORTS1-VVC"),
                 ("la-20261111-134702-buffer.ts", "la")]
        for name, owner in cases:
            self.assertEqual(owner_of(name, ids), owner, name)
            self.assertEqual(CAPTURE_NAME.match(name).group("stream"), owner, name)     # same reading as the monolith
        for bad in ("la-20261111-134702+05-buffer.ts", "la-20261111-134702+05300-buffer.ts", "la-20261111-134702_0500-buffer.ts"):
            self.assertIsNone(owner_of(bad, ids), bad)

    def test_names_written_by_the_monolith_stamp(self):
        """capture_stamp in every kind of zone produces a name that owner_of attributes to its source."""
        import os
        import time as _time
        from probe_gateway.api import owner_of
        from streamscope import monitor
        if not hasattr(monitor, "capture_stamp"):
            self.skipTest("baseline before cycle 23 U4d")
        old = os.environ.get("TZ")
        try:
            for zone in ("UTC", "Asia/Kolkata", "America/New_York", "Pacific/Chatham"):
                os.environ["TZ"] = zone
                _time.tzset()
                name = f"la-2-{monitor.capture_stamp(1_700_000_000)}-buffer.ts"
                self.assertEqual(owner_of(name, ["la", "la-2"]), "la-2", name)
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            _time.tzset()

    def rig(self, handler):
        rig = GatewayRig([], bus=FakeBus(handler), with_legacy=False)
        rig.probe_source("la")
        rig.probe_source("la-2")
        rig.probe_source("legacy-one", engine="legacy")
        return rig

    def test_in_use_asks_the_owner_over_nats(self):
        rig = self.rig(lambda *a: json_reply({"in_use": True, "reason": "stop the active recording before deleting it"}))
        try:
            path = "/var/lib/streamscope/captures/la-2-20260102-030405-rec-manual.ts"
            s, _, b = call(rig.port, "GET", "/v1/in-use?path=" + path.replace("/", "%2F"))
            self.assertEqual((s, json.loads(b)), (200, {"in_use": True, "reason": "stop the active recording before deleting it"}))
            subject, args, headers, timeout = rig.bus.requests[0]
            self.assertEqual((subject, args["args"], timeout), ("si.v1.probe.cmd.la-2.in_use", {"path": path}, 2.0))
            n = len(rig.bus.requests)
            for name in ("legacy-one-20260102-030405-buffer.ts", "upload.ts", "unknown-20260102-030405-buffer.ts"):
                s, _, b = call(rig.port, "GET", "/v1/in-use?path=/x/" + name)
                self.assertEqual((s, json.loads(b)), (200, {"in_use": False, "reason": ""}), name)
            self.assertEqual(len(rig.bus.requests), n)
            self.assertEqual(call(rig.port, "GET", "/v1/in-use")[0], 400)
        finally:
            rig.close()

    def test_error_mapping(self):
        path = "/v1/in-use?path=/c/la-20260102-030405-buffer.ts"
        for exc, status, body in ((NoResponders(), 200, {"in_use": False, "reason": ""}),
                                  (BusTimeout(), 503, {"error": "probe command bus is unavailable; try again"}),
                                  (BusUnavailable(), 503, {"error": "probe command bus is unavailable; try again"})):
            def raiser(*a, _e=exc):
                raise _e
            rig = self.rig(raiser)
            try:
                s, _, b = call(rig.port, "GET", path)
                self.assertEqual((s, json.loads(b)), (status, body), type(exc).__name__)
            finally:
                rig.close()


if __name__ == "__main__":
    unittest.main()
