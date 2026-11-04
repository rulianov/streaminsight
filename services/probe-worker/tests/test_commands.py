"""Command handler: ProbeManager parity with the baseline MonitorManager, schema conformance, error texts, binary thumbnail headers."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from streamscope.monitor import MonitorManager

from probe_worker.clients import HttpError
from probe_worker.commands import Commands, IN_USE_TEXT, VERB_TIMEOUT_S
from probe_worker.manager import ProbeManager
from probe_worker.store import SafeMeta

from . import helpers  # noqa: F401  (silences logging)
from .stubs import StubWorker

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "api" / "probe-cmd.schema.json").read_text())
GATEWAY_SCHEMA = Path(__file__).resolve().parents[2] / "probe-gateway" / "api" / "probe-cmd.schema.json"


class FakeCatalog:
    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.fail = False

    def put_meta(self, path, title, reference, description, source):
        if self.fail:
            raise HttpError("media-catalog answered 503")
        self.rows.append((path, title, reference, description, source))
        return {}


class FakeStore:
    """ProbeStore's set_capture_meta over a FakeCatalog (no NATS needed for these tests)."""

    def __init__(self, catalog: FakeCatalog) -> None:
        self.catalog, self.meta_failures = catalog, 0

    def set_capture_meta(self, path, title, reference, description, source=None):
        return self.catalog.put_meta(path, title, reference, description, source or "")


class FakeAnalysis:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.fail = False

    def analyze(self, path: str) -> int:
        if self.fail:
            raise HttpError("ts-analysis answered 503")
        self.paths.append(path)
        return 40 + len(self.paths)


class Rig:
    def __init__(self, source_id: str = "la", name: str = "LA") -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.captures = root / "captures"
        self.public = {"id": source_id, "name": name, "url": "udp://127.0.0.1:1", "enabled": True}
        self.worker = StubWorker(source_id, self.captures)
        self.catalog, self.analysis = FakeCatalog(), FakeAnalysis()
        self.store = FakeStore(self.catalog)
        self.manager = ProbeManager(self.public, self.worker, SafeMeta(self.store), self.analysis)
        self.commands = Commands(self.manager, self.worker, source_id, lambda: {"status": "running", "id": source_id}, lambda: 1048576)
        # the reference: the unmodified baseline manager with a second stub worker
        config = root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(root / "ref-captures"), "database": str(root / "ref.db"), "streams": [self.public]}))
        self.ref = MonitorManager(config)
        self.ref_worker = StubWorker(source_id, root / "ref-captures")
        self.ref.workers[source_id] = self.ref_worker                      # type: ignore[assignment]

    def close(self) -> None:
        self.ref.store.db.close()
        self.tmp.cleanup()

    def call(self, verb: str, args: dict[str, Any] | None = None, headers: dict[str, str] | None = None, raw: bytes | None = None):
        body = raw if raw is not None else json.dumps({"v": 1, "args": args or {}}).encode()
        return self.commands(f"si.v1.probe.cmd.{self.public['id']}.{verb}", body, headers or {})


def decode(reply) -> dict[str, Any]:
    return json.loads(reply.data)


class ParityTests(unittest.TestCase):
    """The unbound MonitorManager methods give the monolith's results, texts and metadata."""

    def setUp(self):
        self.rig = Rig()

    def tearDown(self):
        self.rig.close()

    def ref_meta(self, path: Path) -> dict[str, str]:
        row = self.rig.ref.store.capture_meta().get(str(path.resolve()))
        return {k: row[k] for k in ("title", "reference", "description", "source")} if row else {}

    def test_capture_metadata_and_source_text(self):
        meta = {"title": " Title\x00 ", "reference": "R-1", "description": "line1\nline2"}
        got = decode(self.rig.call("capture", {"meta": meta, "analyze": False}))
        path = Path(got["result"]["path"])
        ref_path = self.rig.ref.capture_buffer("la", meta)
        self.assertEqual(got["result"]["analysis_id"], None)
        ref = self.ref_meta(ref_path)
        row = self.rig.catalog.rows[0]
        self.assertEqual(row[0], str(path.resolve()))
        self.assertEqual({"title": row[1], "reference": row[2], "description": row[3], "source": row[4]}, ref)
        self.assertEqual(row[4], "Rolling buffer snapshot of input LA (la)")

    def test_capture_with_analysis_returns_the_id_synchronously(self):
        got = decode(self.rig.call("capture", {"meta": None, "analyze": True}))
        self.assertEqual(got, {"ok": True, "result": {"path": got["result"]["path"], "analysis_id": 41}})
        self.assertEqual(self.rig.analysis.paths, [got["result"]["path"]])

    def test_recording_start_stop_and_texts(self):
        meta = {"title": "T", "reference": "", "description": "D"}
        got = decode(self.rig.call("record_start", {"duration_s": 30, "include_buffer": True, "analyze": False, "meta": meta}))
        ref = self.rig.ref.start_recording("la", 30.0, True, False, meta)
        self.assertEqual(got["ok"], True)
        self.assertEqual(got["result"]["duration_s"], ref["duration_s"])
        self.assertEqual(self.rig.worker.calls[-1], ("start_recording", (30.0, True, False)))
        self.assertEqual(self.rig.catalog.rows[0][4], "Live recording of input LA (la)")
        self.assertEqual(self.ref_meta(Path(ref["path"]))["source"], "Live recording of input LA (la)")
        self.assertEqual(decode(self.rig.call("record_stop"))["result"], self.rig.ref.stop_recording("la"))
        # duration 0/None means "until stopped"
        decode(self.rig.call("record_start", {"duration_s": None, "include_buffer": False, "analyze": True, "meta": None}))
        self.assertEqual(self.rig.worker.calls[-1], ("start_recording", (None, False, True)))

    def test_trigger_arm_strips_meta_and_disarm(self):
        spec = {"stream_id": "la", "packet_loss": True, "pre_s": 2, "meta": {"title": "TT", "reference": "R", "description": "D"}}
        got = decode(self.rig.call("trigger_arm", {"spec": spec}))
        ref = self.rig.ref.arm_trigger("la", spec)
        self.assertEqual(got["result"], ref)
        self.assertNotIn("meta", self.rig.worker.calls[-1][1][0])
        self.assertEqual(self.rig.worker.trigger_meta, self.rig.ref_worker.trigger_meta)
        self.assertEqual(self.rig.worker.trigger_meta["input"], "LA (la)")
        self.assertEqual(decode(self.rig.call("trigger_disarm"))["result"], self.rig.ref.disarm_trigger("la"))

    def test_pidstats_clamps_like_the_handler(self):
        for given, used in ((900, 900), (5, 10), (99999, 3600)):
            decode(self.rig.call("pidstats", {"seconds": given}))
            self.assertEqual(self.rig.worker.calls[-1], ("pid_stats", (used,)))
        decode(self.rig.call("pidstats"))
        self.assertEqual(self.rig.worker.calls[-1], ("pid_stats", (900,)))
        self.assertEqual(decode(self.rig.call("pidstats", {"seconds": 60}))["result"], self.rig.ref.pid_stats("la", 60))

    def test_history_verbs_and_state(self):
        self.assertEqual(decode(self.rig.call("bitrate_history", {"seconds": 120}))["result"]["seconds"], 120)
        self.assertEqual(decode(self.rig.call("srt_report"))["result"], {"connected": True, "rtt_ms": 0.2})
        self.assertEqual(decode(self.rig.call("clear_history")), {"ok": True, "result": {"deleted": {}}})
        self.assertEqual(self.rig.worker.calls[-1], ("clear_history", ()))
        self.assertEqual(decode(self.rig.call("state")), {"ok": True, "result": {"status": "running", "id": "la"}})

    def test_in_use(self):
        path = str(self.rig.captures / "la-20260102-030405-rec-manual.ts")
        self.rig.worker.in_use_paths.add(path)
        self.assertEqual(decode(self.rig.call("in_use", {"path": path}))["result"], {"in_use": True, "reason": IN_USE_TEXT})
        self.assertEqual(IN_USE_TEXT, "stop the active recording before deleting it")
        self.assertEqual(decode(self.rig.call("in_use", {"path": "/other.ts"}))["result"], {"in_use": False, "reason": ""})
        self.assertEqual(decode(self.rig.call("in_use", {"path": 5})), {"ok": False, "status": 400, "error": "path must be text"})


class ThumbnailTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()

    def tearDown(self):
        self.rig.close()

    def test_binary_reply_headers_equal_the_handler_values(self):
        reply = self.rig.call("thumbnail")
        self.assertEqual(reply.data, b"\xff\xd8JPEG\xff\xd9")
        self.assertEqual(reply.headers, {"Si-Content-Type": "image/jpeg", "Si-Status": "200", "Si-Header-X-Thumbnail-Age": "2.5",
                                         "Si-Header-X-Thumbnail-Program": "1", "Si-Header-X-Thumbnail-PID": "256"})
        # missing values: age 0, empty strings (app.py: profile.get("age_s", 0) or 0, str(profile.get("program", "")))
        self.rig.worker.thumb = ({"eligible": True, "age_s": None}, b"JPG")
        self.assertEqual(self.rig.call("thumbnail").headers["Si-Header-X-Thumbnail-Age"], "0")
        self.assertEqual(self.rig.call("thumbnail").headers["Si-Header-X-Thumbnail-Program"], "")

    def test_json_profile_when_there_is_no_image(self):
        self.rig.worker.thumb = ({"eligible": True, "reason": "waiting"}, None)
        self.assertEqual(decode(self.rig.call("thumbnail")), {"ok": True, "result": {"eligible": True, "reason": "waiting"}})
        self.rig.worker.thumb = ({"eligible": False, "reason": "AV1 in TS"}, None)
        self.assertEqual(decode(self.rig.call("thumbnail"))["result"]["eligible"], False)

    def test_too_large_for_the_server_max_payload(self):
        self.rig.commands.max_payload = lambda: 8192 + 100
        self.rig.worker.thumb = ({"eligible": True}, b"x" * 101)
        self.assertEqual(decode(self.rig.call("thumbnail")), {"ok": False, "status": 500, "error": "thumbnail too large"})
        self.rig.worker.thumb = ({"eligible": True}, b"x" * 100)
        self.assertEqual(self.rig.call("thumbnail").data, b"x" * 100)


class ErrorTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()

    def tearDown(self):
        self.rig.close()

    def test_user_errors_are_400_with_the_legacy_text(self):
        for exc, text in ((ValueError("receiver is starting or restarting; retry shortly"), "receiver is starting or restarting; retry shortly"),
                          (ValueError("a recording is already running on this input"), "a recording is already running on this input"),
                          (ValueError("receiver command timed out"), "receiver command timed out"),
                          (ValueError("input is not running"), "input is not running"),
                          (OSError("disk full"), "disk full"), (RuntimeError("boom"), "boom"), (TypeError("bad"), "bad")):
            self.rig.worker.error = exc
            for verb, args in (("pidstats", {}), ("capture", {"analyze": False}), ("record_start", {}), ("record_stop", {}),
                               ("trigger_arm", {"spec": {"stream_id": "la"}}), ("trigger_disarm", {}), ("srt_report", {})):
                self.assertEqual(decode(self.rig.call(verb, args)), {"ok": False, "status": 400, "error": text}, verb)

    def test_a_missing_argument_is_a_400_with_the_key_like_the_handler(self):
        self.assertEqual(decode(self.rig.call("trigger_arm", {})), {"ok": False, "status": 400, "error": "'spec'"})
        self.assertEqual(decode(self.rig.call("in_use", {})), {"ok": False, "status": 400, "error": "'path'"})

    def test_other_exceptions_are_500_internal_error(self):
        self.rig.worker.error = ZeroDivisionError("secret detail")
        self.assertEqual(decode(self.rig.call("pidstats")), {"ok": False, "status": 500, "error": "internal error"})

    def test_invalid_requests_and_unknown_verbs(self):
        bad = {"ok": False, "status": 400, "error": "invalid probe command"}
        for raw in (b"", b"not json", b"[]", b"{}", b'{"v":1}', b'{"args":{}}', b'{"v":2,"args":{}}', b'{"v":1,"args":[]}', b'{"v":1,"args":{},"x":1}'):
            self.assertEqual(decode(self.rig.call("state", raw=raw)), bad, raw)
        self.assertEqual(decode(self.rig.call("nope")), {"ok": False, "status": 404, "error": "unknown probe command"})

    def test_analysis_down_gives_a_capture_with_null_id(self):
        self.rig.analysis.fail = True
        got = decode(self.rig.call("capture", {"analyze": True}))
        self.assertEqual((got["ok"], got["result"]["analysis_id"]), (True, None))
        self.assertTrue(Path(got["result"]["path"]).exists())
        self.assertEqual(self.rig.manager.analysis_failures, 1)

    def test_catalog_down_still_answers_the_capture(self):
        self.rig.catalog.fail = True
        got = decode(self.rig.call("capture", {"analyze": False, "meta": {"title": "t"}}))
        self.assertEqual(got["ok"], True)
        # SafeMeta (command path) swallows and counts through the real ProbeStore; here the rig's store is a FakeStore
        self.assertEqual(self.rig.manager.store.store.meta_failures, 1)

    def test_on_recording_done_returns_none_when_ts_analysis_is_down(self):
        self.assertEqual(self.rig.manager.on_recording_done(Path("/x/a.ts")), 41)
        self.rig.analysis.fail = True
        self.assertIsNone(self.rig.manager.on_recording_done(Path("/x/a.ts")))


class DeadlineTests(unittest.TestCase):
    def test_a_late_reply_is_not_sent(self):
        rig = Rig()
        try:
            now = [100.0]
            rig.commands.clock = lambda: now[0]
            orig = rig.worker.pid_stats

            def slow(seconds):
                now[0] += 3.0                                   # the call takes 3 s
                return orig(seconds)
            rig.worker.pid_stats = slow
            self.assertIsNone(rig.call("pidstats", headers={"Si-Timeout-Ms": "1000"}))          # deadline 101 + 0.5 grace < 103
            self.assertEqual(rig.commands.late, 1)
            now[0] = 100.0
            self.assertIsNotNone(rig.call("pidstats", headers={"si-timeout-ms": "2600"}))        # 103 <= 100 + 2.6 + 0.5
            now[0] = 100.0
            self.assertIsNotNone(rig.call("pidstats"))                                           # default 10 s: 103 < 110.5 -> answered
        finally:
            rig.close()

    def test_default_timeouts_match_the_schema(self):
        verbs = SCHEMA["$defs"]["verbs"]
        self.assertEqual(set(VERB_TIMEOUT_S), set(verbs))
        for verb, spec in verbs.items():
            self.assertEqual(VERB_TIMEOUT_S[verb], float(spec["timeout_s"]), verb)


class SchemaTests(unittest.TestCase):
    def test_the_schema_is_a_byte_copy_of_probe_gateways(self):
        if not GATEWAY_SCHEMA.exists():
            self.skipTest("probe-gateway source tree not present (image build)")
        self.assertEqual((Path(__file__).resolve().parents[1] / "api" / "probe-cmd.schema.json").read_bytes(), GATEWAY_SCHEMA.read_bytes())

    def test_every_verb_of_the_schema_has_a_handler_and_nothing_else(self):
        rig = Rig()
        try:
            self.assertEqual(set(rig.commands.handlers), set(SCHEMA["$defs"]["verbs"]))
        finally:
            rig.close()

    def test_replies_conform_to_the_reply_definition(self):
        rig = Rig()
        try:
            replies = [rig.call(v, a) for v, a in (("state", {}), ("pidstats", {}), ("srt_report", {}), ("clear_history", {}), ("nope", {}))]
            rig.worker.error = ValueError("x")
            replies.append(rig.call("pidstats", {}))
            for reply in replies:
                doc = decode(reply)
                if doc["ok"]:
                    self.assertEqual(set(doc), {"ok", "result"})
                else:
                    self.assertEqual(set(doc), {"ok", "status", "error"})
                    self.assertTrue(400 <= doc["status"] <= 599 and isinstance(doc["error"], str))
        finally:
            rig.close()

    def test_error_mapping_texts_are_the_ones_probe_gateway_maps(self):
        mapping = SCHEMA["$defs"]["error_mapping"]
        self.assertIn("receiver is starting or restarting; retry shortly", mapping["no responders (server status 503)"])
        self.assertIn("probe command bus is unavailable; try again", mapping["NATS unreachable"])


if __name__ == "__main__":
    unittest.main()
