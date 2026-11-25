"""Cycle 30 WP3: the group verbs, the per-group core NATS subjects (fired / ended / alive / stop / disarm), origin via media-catalog, and the
ProbeManager binding of the unmodified MonitorManager group_member_* functions. Two probes (two Bus connections, two Groups) on one FakeNats
play the gateway-less cluster; the 'gateway' is a nats-py client."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import nats
from streamscope import capturegroup as cg

from probe_worker.app import cmd_pattern
from probe_worker.bus import Bus
from probe_worker.clients import CatalogClient, HttpError
from probe_worker.commands import Commands, VERB_TIMEOUT_S
from probe_worker.groups import Groups, LINGER_S, subject
from probe_worker.manager import ProbeManager
from probe_worker.store import SafeMeta, ProbeStore

from .fake_nats import FakeNats
from .helpers import HttpStub, ident, wait_until
from .stubs import StubWorker

NOW = 1795625700.0
GID = "g7f3a9c"


class GroupWorker(StubWorker):
    """StubWorker with the cycle 30 StreamWorker/ProcessWorker surface used by the group_member_* functions."""

    def __init__(self, source_id: str, capture_dir: Path) -> None:
        super().__init__(source_id, capture_dir)
        self.recording: dict[str, Any] | None = None
        self.trigger: dict[str, Any] | None = None
        self.last_recording: dict[str, Any] | None = None
        self.on_group_event = None

    def state(self) -> dict[str, Any]:
        return {**super().state(), "recording": self.recording, "trigger": self.trigger, "last_recording": self.last_recording}

    def _file(self, kind: str, suffix: str) -> Path:
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        path = self.capture_dir / f"{self.source_id}-20261125-101500-{kind}{suffix}.ts"
        path.write_bytes(b"\x47" * 188)
        return path

    def start_recording(self, duration_s, include_buffer, analyze, pre_s=None, start_at=None, name_suffix="", group=None, **kw):
        self._call("start_recording", duration_s, include_buffer, analyze, pre_s, start_at, name_suffix, group)
        path = self._file("rec-manual" if not duration_s else f"rec-{int(duration_s)}s", name_suffix)
        self.recording = {"path": str(path), "name": path.name, "started": start_at, "duration_s": duration_s, "bytes": 188, "group": group,
                          "cmd_latency_ms": 4.0}
        return self.recording

    def stop_recording(self, stop_at=None, reason=None):
        self._call("stop_recording", stop_at, reason)
        if not self.recording:
            raise ValueError("input is not recording")
        rec, self.recording = self.recording, None
        self.last_recording = {"path": rec["path"], "name": rec["name"], "bytes": 188, "reason": reason or "stopped manually",
                               "group": rec["group"], "analysis_id": None}
        return self.last_recording

    def capture(self, since=None, until=None, name_suffix=""):
        self._call("capture", since, until, name_suffix)
        return self._file("buffer", name_suffix)

    def arm_trigger(self, spec):
        self._call("arm_trigger", spec)
        self.trigger = {**spec, "armed": True}
        return self.trigger

    def disarm_trigger(self):
        self._call("disarm_trigger")
        self.trigger = None
        return None

    def group_fire(self, t, reason, pre_s, post_s, rearm=False, group_id=None):
        self._call("group_fire", t, reason, pre_s, post_s, rearm, group_id)
        if not self.trigger:
            raise ValueError("no trigger is armed on this input for this group")
        return {"fired": True}


class FakeCatalog:
    def __init__(self) -> None:
        self.meta: list[tuple] = []
        self.origins: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.fail_origin = False

    def put_meta(self, path, title, reference, description, source):
        self.meta.append((path, title, reference, description, source))
        return {}

    def put_origin(self, path, origin):
        if self.fail_origin:
            raise HttpError("media-catalog answered 400")
        self.origins.append((path, origin))
        return {}

    def delete_file(self, path):
        self.deleted.append(path)


def inputs():
    return [{"id": sid, "name": name, "enabled": True, "status": "running", "capture_seconds": 30, "bitrate_bps": 10_000_000,
             "recording": None, "trigger": None} for sid, name in (("la", "LA"), ("out", "LA out"))]


def plan(mode: str = "manual", **extra):
    request = {"stream_id": "la", "label": "Source", "companions": [{"stream_id": "out", "label": "Output"}], "mode": mode, **extra}
    return cg.plan(request, inputs(), {}, NOW, mode=mode, meta={"title": "NHL feed", "reference": "R", "description": "d"}, gid=GID)


class Probe:
    """One probe pod's worth: stub worker, ProbeManager over a real ProbeStore with a fake catalog, Commands, Groups, Bus."""

    def __init__(self, nats_url: str | None, source_id: str, name: str, tmp: Path, clock=time.time) -> None:
        self.source_id = source_id
        self.catalog = FakeCatalog()
        self.worker = GroupWorker(source_id, tmp / "captures")
        self.store = ProbeStore(None, ident(source_id=source_id), self.catalog)                    # type: ignore[arg-type]
        self.public = {"id": source_id, "name": name, "url": "udp://127.0.0.1:1", "enabled": True}
        self.manager = ProbeManager(self.public, self.worker, SafeMeta(self.store), None, capture_dir=tmp / "captures")
        self.bus = Bus(nats_url, name=f"probe-{source_id}") if nats_url else _NoBus()
        self.groups = Groups(source_id, self.manager, self.bus, clock)
        self.commands = Commands(self.manager, self.worker, source_id, lambda: self.worker.state(), lambda: 1048576, groups=self.groups)
        self.worker.on_group_event = self.groups.on_event
        if nats_url:
            self.bus.start()
            assert self.bus.wait_connected(5)

    def call(self, verb: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        reply = self.commands(f"si.v1.probe.cmd.{self.source_id}.{verb}", json.dumps({"v": 1, "args": args or {}}).encode(), {})
        return json.loads(reply.data)

    def member(self, planned: dict[str, Any], index: int) -> dict[str, Any]:
        return planned["members"][index]

    def close(self) -> None:
        self.groups.close()
        if not isinstance(self.bus, _NoBus):
            self.bus.stop(drain_s=0.3)


class _NoBus:
    """Bus stand-in for tests that need no NATS: records subscriptions and publishes."""

    def __init__(self) -> None:
        self.subs: list[str] = []
        self.sent: list[tuple[str, dict]] = []

    def subscribe_group(self, gid, handler):
        if gid not in self.subs:
            self.subs.append(gid)

    def unsubscribe_group(self, gid):
        if gid in self.subs:
            self.subs.remove(gid)

    def publish_core(self, subj, payload):
        self.sent.append((subj, json.loads(payload)))
        return True


class VerbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Probe(None, "la", "LA", Path(self.tmp.name))

    def tearDown(self):
        self.p.close()
        self.tmp.cleanup()

    def test_group_start_binds_the_member_function_and_stamps_probe_time(self):
        planned = plan()
        before = time.time()
        doc = self.p.call("group_start", {"spec": self.p.member(planned, 0)["spec"]})
        self.assertTrue(doc["ok"], doc)
        result = doc["result"]
        self.assertTrue(before <= result["probe_time"] <= time.time())
        self.assertTrue(result["name"].endswith(f"-{GID}.ts"))
        call = self.p.worker.calls[-1]
        self.assertEqual((call[0], call[1][4], call[1][5]), ("start_recording", NOW, f"-{GID}"))       # start_at, name_suffix
        row = self.p.catalog.meta[-1]
        self.assertEqual((row[1], row[2]), ("NHL feed · Source", "R"))                                    # composed title, shared reference
        self.assertIn(f'group "NHL feed" 1 of 2', row[4])
        path, origin = self.p.catalog.origins[-1]
        self.assertEqual((Path(path).name, origin["kind"], origin["group"]["id"], origin["group"]["index"]), (result["name"], "capture", GID, 0))
        self.assertEqual([m["name"] for m in origin["group"]["members"]][0], result["name"])
        self.assertEqual(self.p.groups.snapshot()[GID]["state"], "recording")
        self.assertIn(GID, self.p.bus.subs)

    def test_origin_write_failure_never_fails_the_capture(self):
        self.p.catalog.fail_origin = True
        doc = self.p.call("group_start", {"spec": self.p.member(plan(), 0)["spec"]})
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(self.p.store.origin_failures, 1)
        self.assertEqual(self.p.catalog.origins, [])

    def test_no_catalog_still_records(self):
        self.p.store.catalog = None
        self.assertTrue(self.p.call("group_start", {"spec": self.p.member(plan(), 0)["spec"]})["ok"])
        self.assertEqual(self.p.store.origin_failures, 1)

    def test_group_buffer_returns_path_name_analysis_and_probe_time(self):
        planned = plan("buffer")
        doc = self.p.call("group_buffer", {"spec": self.p.member(planned, 0)["spec"]})
        self.assertTrue(doc["ok"], doc)
        result = doc["result"]
        self.assertEqual(set(result), {"path", "name", "analysis_id", "probe_time"})
        self.assertTrue(result["name"].endswith(f"-buffer-{GID}.ts"))
        self.assertIsNone(result["analysis_id"])                                  # no ts-analysis configured: the snapshot still succeeds
        self.assertEqual(self.p.manager.analysis_failures, 1)
        origin = self.p.catalog.origins[-1][1]
        self.assertEqual((origin["kind"], origin["group"]["id"]), ("capture", GID))
        self.assertNotIn(GID, self.p.groups.snapshot())                           # a snapshot is not a running member

    def test_group_stop_stops_this_member_and_checks_the_group_id(self):
        self.p.call("group_start", {"spec": self.p.member(plan(), 0)["spec"]})
        self.p.worker.recording["group"] = {"id": GID}
        refused = self.p.call("group_stop", {"group_id": "gffffff"})
        self.assertEqual((refused["ok"], refused["status"], refused["error"]), (False, 404, "no running group gffffff"))
        doc = self.p.call("group_stop", {"group_id": GID, "stop_at": NOW + 1, "reason": "stopped manually"})
        self.assertTrue(doc["ok"], doc)
        self.assertEqual((doc["result"]["reason"], "probe_time" in doc["result"]), ("stopped manually", True))
        self.assertEqual(self.p.worker.calls[-1], ("stop_recording", (NOW + 1, "stopped manually")))

    def test_group_stop_with_delete_removes_the_file_and_the_catalog_row(self):
        start = self.p.call("group_start", {"spec": self.p.member(plan(), 0)["spec"]})["result"]
        self.p.worker.recording["group"] = {"id": GID}
        doc = self.p.call("group_stop", {"group_id": GID, "delete": True})
        self.assertTrue(doc["ok"], doc)
        self.assertFalse(Path(start["path"]).exists())
        self.assertEqual(self.p.catalog.deleted, [str(Path(start["path"]).resolve())])
        self.assertNotIn(GID, self.p.groups.snapshot())

    def test_group_buffer_discard_deletes_the_snapshot(self):
        path = self.p.call("group_buffer", {"spec": self.p.member(plan("buffer"), 0)["spec"]})["result"]["path"]
        self.assertTrue(Path(path).exists())
        self.assertTrue(self.p.call("group_buffer", {"discard": path})["ok"])
        self.assertFalse(Path(path).exists())
        self.assertFalse(self.p.call("group_buffer", {"discard": path})["ok"])

    def test_group_stop_not_recording_is_a_400_with_the_worker_text(self):
        doc = self.p.call("group_stop", {})
        self.assertEqual((doc["ok"], doc["status"], doc["error"]), (False, 400, "input is not recording"))

    def test_group_arm_and_disarm(self):
        planned = plan("trigger", scte35=True, pre_s=5, post_s=10, rearm=True)
        spec = self.p.member(planned, 0)["spec"]
        doc = self.p.call("group_arm", {"spec": spec})
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(set(doc["result"]), {"trigger", "probe_time"})
        self.assertEqual(doc["result"]["trigger"]["group"]["id"], GID)
        self.assertEqual(self.p.worker.trigger_meta["input"], spec["source_tail"])
        self.assertEqual(self.p.groups.snapshot()[GID]["state"], "armed")
        mismatch = self.p.call("group_disarm", {"group_id": "gffffff"})
        self.assertEqual(mismatch["result"]["trigger"]["group"]["id"], GID)           # another group's trigger is left alone
        self.assertIsNotNone(self.p.worker.trigger)
        done = self.p.call("group_disarm", {"group_id": GID})
        self.assertEqual(done["result"]["trigger"], None)
        self.assertIsNone(self.p.worker.trigger)

    def test_bad_arguments_are_400(self):
        self.assertEqual(self.p.call("group_start", {})["status"], 400)                  # KeyError 'spec'
        self.assertEqual(self.p.call("group_arm", {"spec": "x"})["error"], "spec must be an object")

    def test_new_verbs_have_timeouts_and_handlers(self):
        for verb, seconds in (("group_start", 70.0), ("group_stop", 70.0), ("group_buffer", 70.0), ("group_arm", 10.0), ("group_disarm", 10.0)):
            self.assertEqual(VERB_TIMEOUT_S[verb], seconds)
            self.assertIn(verb, self.p.commands.handlers)

    def test_an_older_probe_answers_404_for_the_new_verbs(self):
        """What probe-gateway maps to 'runs an older probe': a 1.3.x Commands has no handler (simulated by removing it)."""
        del self.p.commands.handlers["group_start"]
        self.assertEqual(self.p.call("group_start", {"spec": {}}), {"ok": False, "status": 404, "error": "unknown probe command"})


class WireRig:
    """Two probes (la = main, out = companion) and a gateway-like client on one FakeNats; Groups run on a controllable clock."""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.nats = FakeNats()
        self.now = [NOW]
        clock = lambda: self.now[0]                                                        # noqa: E731
        root = Path(self.tmp.name)
        self.la = Probe(self.nats.url, "la", "LA", root / "la", clock)
        self.out = Probe(self.nats.url, "out", "LA out", root / "out", clock)
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.nc = self.run(nats.connect(self.nats.url, name="gateway", connect_timeout=2))

    def run(self, coro, timeout: float = 10.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def scatter(self, gid: str, verb: str, doc: dict[str, Any], expect: int, wait: float = 2.0) -> list[dict[str, Any]]:
        async def go() -> list[dict[str, Any]]:
            inbox = self.nc.new_inbox()
            sub = await self.nc.subscribe(inbox)
            await self.nc.publish(subject(gid, verb), json.dumps(doc).encode(), reply=inbox)
            rows = []
            deadline = time.monotonic() + wait
            while len(rows) < expect and time.monotonic() < deadline:
                try:
                    msg = await sub.next_msg(timeout=max(0.05, deadline - time.monotonic()))
                except Exception:                                                          # noqa: BLE001
                    break
                if msg.data:                                                               # empty = the server's "no responders" 503
                    rows.append(json.loads(msg.data))
            await sub.unsubscribe()
            return rows
        return self.run(go(), wait + 3)

    def subscribed(self, probe: Probe) -> bool:
        return GID in probe.bus._group_subs

    def start(self, planned: dict[str, Any], mode_call: str = "group_start") -> None:
        for probe, member in ((self.la, planned["members"][0]), (self.out, planned["members"][1])):
            doc = probe.call(mode_call, {"spec": member["spec"]})
            assert doc["ok"], doc
            if "group_start" == mode_call:
                probe.worker.recording["group"] = member["spec"]["group"]

    def close(self) -> None:
        self.la.close()
        self.out.close()
        self.run(self.nc.close())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.nats.close()
        self.tmp.cleanup()


class WireTests(unittest.TestCase):
    def setUp(self):
        self.rig = WireRig()

    def tearDown(self):
        self.rig.close()

    def test_both_members_subscribe_and_answer_a_scatter_gather_stop(self):
        planned = plan()
        self.rig.start(planned)
        wait_until(lambda: self.rig.subscribed(self.rig.la) and self.rig.subscribed(self.rig.out), what="subscriptions")
        rows = self.rig.scatter(GID, "stop", {"t1": NOW + 0.5}, expect=2)
        self.assertEqual(sorted(r["result"]["stream_id"] for r in rows), ["la", "out"])
        for reply in rows:
            self.assertTrue(reply["ok"])
            row = reply["result"]
            self.assertEqual((row["state"], row["size"], row["reason"], row["siblings"], row["labels"]), ("stopped", 2, "stopped manually", ["la", "out"], ["Source", "Output"]))
            self.assertIn("probe_time", row)
        self.assertEqual(self.rig.la.worker.calls[-1], ("stop_recording", (NOW + 0.5, "stopped manually")))
        again = self.rig.scatter(GID, "stop", {}, expect=2)                                 # a second stop: nothing running, still answered
        self.assertEqual(sorted(r["result"]["state"] for r in again), ["not recording", "not recording"])

    def test_a_stop_without_t1_uses_the_margin(self):
        self.rig.start(plan())
        wait_until(lambda: self.rig.subscribed(self.rig.la), what="subscription")
        self.rig.scatter(GID, "stop", {"margin_s": 2}, expect=2)
        self.assertEqual(self.rig.la.worker.calls[-1][1][0], NOW + 2)

    def test_a_probe_not_in_the_group_does_not_answer(self):
        self.rig.start(plan())
        wait_until(lambda: self.rig.subscribed(self.rig.la), what="subscription")
        self.assertEqual(self.rig.scatter("gabcdef", "stop", {}, expect=1, wait=0.4), [])

    def test_alive_heartbeats_refresh_the_sibling_and_own_echo_is_ignored(self):
        self.rig.start(plan())
        wait_until(lambda: self.rig.subscribed(self.rig.la) and self.rig.subscribed(self.rig.out), what="subscriptions")
        self.rig.now[0] = NOW + 10
        self.rig.out.groups.on_event("group_heartbeat", {"stream_id": "out", "group": self.rig.out.worker.recording["group"], "state": "recording"})
        wait_until(lambda: self.rig.la.groups.members[GID]["seen"]["out"] == NOW + 10, what="la sees out alive")
        self.assertEqual(list(self.rig.out.groups.members[GID]["seen"]), ["la"])           # its own echo did not add itself

    def test_a_sibling_that_ended_early_stops_the_others_with_the_companion_reason(self):
        self.rig.start(plan())
        wait_until(lambda: self.rig.subscribed(self.rig.la) and self.rig.subscribed(self.rig.out), what="subscriptions")
        self.rig.out.groups.on_event("group_ended", {"stream_id": "out", "group": self.rig.out.worker.recording["group"], "reason": "write error: disk full", "early": True})
        wait_until(lambda: self.rig.la.worker.recording is None, what="la stopped")
        stop = [c for c in self.rig.la.worker.calls if c[0] == "stop_recording"][-1]
        self.assertEqual(stop[1][1], 'companion "Output" stopped: write error: disk full')
        self.assertEqual(stop[1][0], NOW + 0.5)                                            # the group stop margin
        self.assertEqual(self.rig.la.groups.cascades, 1)

    def test_continue_policy_and_normal_ends_never_cascade(self):
        planned = plan(group={"on_member_stop": "continue"})
        self.rig.start(planned)
        wait_until(lambda: self.rig.subscribed(self.rig.la) and self.rig.subscribed(self.rig.out), what="subscriptions")
        group = self.rig.out.worker.recording["group"]
        self.rig.out.groups.on_event("group_ended", {"stream_id": "out", "group": group, "reason": "write error", "early": True})
        self.rig.out.groups.on_event("group_ended", {"stream_id": "out", "group": group, "reason": "stopped manually", "early": False})
        wait_until(lambda: "out" not in self.rig.la.groups.members[GID]["seen"], what="la heard the ended messages")
        self.assertIsNotNone(self.rig.la.worker.recording)
        self.assertEqual(self.rig.la.groups.cascades, 0)

    def test_a_silent_sibling_is_ended_early_after_20_s(self):
        self.rig.start(plan())
        self.rig.now[0] = NOW + 19
        self.rig.la.groups._checked = 0
        self.rig.la.groups.tick()
        self.assertIsNotNone(self.rig.la.worker.recording)                                 # 19 s: still alive
        self.rig.now[0] = NOW + 21
        self.rig.la.groups._checked = 0
        self.rig.la.groups.tick()
        stop = [c for c in self.rig.la.worker.calls if c[0] == "stop_recording"][-1]
        self.assertEqual(stop[1][1], 'companion "Output" stopped: stopped responding')

    def test_a_vanished_recording_after_a_receiver_restart_is_published_as_ended_early(self):
        self.rig.start(plan())
        wait_until(lambda: self.rig.subscribed(self.rig.la) and self.rig.subscribed(self.rig.out), what="subscriptions")
        self.rig.out.worker.recording = None                                               # the child died: no group_ended event
        self.rig.out.worker.restarts = 1
        self.rig.now[0] = NOW + 6                                                          # past the 5 s grace
        self.rig.out.groups._checked = 0
        self.rig.out.groups.tick()
        self.assertEqual(self.rig.out.groups.members[GID]["ended"], "receiver restarted")
        wait_until(lambda: self.rig.la.worker.recording is None, what="la stopped by the cascade")
        stop = [c for c in self.rig.la.worker.calls if c[0] == "stop_recording"][-1]
        self.assertEqual(stop[1][1], 'companion "Output" stopped: receiver restarted')

    def test_an_ended_member_still_answers_stop_during_the_linger_then_unsubscribes(self):
        self.rig.start(plan())
        wait_until(lambda: self.rig.subscribed(self.rig.la), what="subscription")
        self.rig.la.groups.on_event("group_ended", {"stream_id": "la", "group": self.rig.la.worker.recording["group"], "reason": "duration reached", "early": False})
        self.rig.la.worker.recording = None
        rows = self.rig.scatter(GID, "stop", {}, expect=2, wait=1.0)
        by = {r["result"]["stream_id"]: r["result"]["state"] for r in rows}
        self.assertEqual(by["la"], "not recording")
        self.rig.now[0] = NOW + LINGER_S + 5
        self.rig.la.groups._checked = 0
        self.rig.la.groups.tick()
        self.assertNotIn(GID, self.rig.la.groups.members)
        self.assertFalse(self.rig.subscribed(self.rig.la))


class TriggerWireTests(unittest.TestCase):
    def setUp(self):
        self.rig = WireRig()
        planned = plan("trigger", scte35=True, pre_s=5, post_s=10)
        self.rig.start(planned, "group_arm")
        wait_until(lambda: self.rig.subscribed(self.rig.la) and self.rig.subscribed(self.rig.out), what="subscriptions")

    def tearDown(self):
        self.rig.close()

    def fired(self, probe: Probe, **extra: Any) -> None:
        probe.groups.on_event("group_fired", {"stream_id": probe.source_id, "group": probe.worker.trigger["group"], "t": NOW + 100,
                                              "reason": "SCTE-35 splice_insert", "pre_s": 5.0, "post_s": 10.0, "rearm": False, **extra})

    def test_the_leaders_fire_reaches_the_follower_with_the_window(self):
        self.fired(self.rig.la)
        wait_until(lambda: any(c[0] == "group_fire" for c in self.rig.out.worker.calls), what="follower fired")
        call = [c for c in self.rig.out.worker.calls if c[0] == "group_fire"][-1]
        self.assertEqual(call[1], (NOW + 100, "SCTE-35 splice_insert", 5.0, 10.0, False, GID))
        self.assertFalse(any(c[0] == "group_fire" for c in self.rig.la.worker.calls))      # not echoed to the sender

    def test_a_follower_never_decides_in_watch_main(self):
        self.fired(self.rig.out)
        time.sleep(0.4)
        self.assertFalse(any(c[0] == "group_fire" for c in self.rig.la.worker.calls))

    def test_watch_any_accepts_a_fire_from_any_member(self):
        self.rig.close()
        self.rig = WireRig()
        self.rig.start(plan("trigger", scte35=True, pre_s=5, post_s=10, group={"watch": "any"}), "group_arm")
        wait_until(lambda: self.rig.subscribed(self.rig.la) and self.rig.subscribed(self.rig.out), what="subscriptions")
        self.fired(self.rig.out)
        wait_until(lambda: any(c[0] == "group_fire" for c in self.rig.la.worker.calls), what="la followed out's fire")

    def test_when_the_leaders_trigger_ends_the_follower_disarms(self):
        group = self.rig.la.worker.trigger["group"]
        self.rig.la.groups.on_event("group_ended", {"stream_id": "la", "group": group, "reason": "duration reached", "early": False})
        wait_until(lambda: self.rig.out.worker.trigger is None, what="follower disarmed")
        self.assertTrue(self.rig.out.groups.members[GID]["disarmed"])

    def test_a_rearming_leader_window_does_not_disarm_the_follower(self):
        self.rig.la.groups.members[GID]["rearm"] = True
        group = self.rig.la.worker.trigger["group"]
        self.rig.la.groups.on_event("group_ended", {"stream_id": "la", "group": group, "reason": "duration reached", "early": False})
        wait_until(lambda: self.rig.out.groups.members[GID]["seen"].get("la") is not None, what="message processed")
        time.sleep(0.3)
        self.assertIsNotNone(self.rig.out.worker.trigger)
        self.assertIsNone(self.rig.la.groups.members[GID]["ended"])                         # the leader stays registered

    def test_scatter_gather_disarm(self):
        rows = self.rig.scatter(GID, "disarm", {}, expect=2)
        self.assertEqual(sorted((r["result"]["stream_id"], r["result"]["state"]) for r in rows), [("la", "disarmed"), ("out", "disarmed")])
        self.assertIsNone(self.rig.la.worker.trigger)
        self.assertIsNone(self.rig.out.worker.trigger)
        again = self.rig.scatter(GID, "disarm", {}, expect=2)
        self.assertEqual(sorted(r["result"]["state"] for r in again), ["not armed", "not armed"])

    def test_a_vanished_leader_disarms_the_follower_by_liveness(self):
        self.rig.now[0] = NOW + 21
        self.rig.out.groups._checked = 0
        self.rig.out.groups.tick()
        self.assertIsNone(self.rig.out.worker.trigger)


class OriginClientTests(unittest.TestCase):
    def test_put_origin_is_a_partial_put_of_path_and_origin(self):
        http = HttpStub()
        try:
            origin = {"kind": "capture", "v": 1, "group": {"id": GID}}
            CatalogClient(http.url).put_origin("/captures/a.ts", origin)
            self.assertEqual(http.requests, [("PUT", "/v1/files/meta", {"path": "/captures/a.ts", "origin": origin})])
            http.fail = True
            with self.assertRaises(HttpError):
                CatalogClient(http.url).put_origin("/captures/a.ts", origin)
            with self.assertRaises(HttpError):
                CatalogClient("").put_origin("/captures/a.ts", origin)
        finally:
            http.close()

    def test_delete_file_uses_the_v1_route(self):
        class Recorder(HttpStub):
            pass
        http = HttpStub()
        try:
            from http.server import BaseHTTPRequestHandler
            http.server.RequestHandlerClass.do_DELETE = http.server.RequestHandlerClass._go
            CatalogClient(http.url).delete_file("/captures/a b.ts")
            self.assertEqual(http.requests[0][:2], ("DELETE", "/v1/files?path=%2Fcaptures%2Fa%20b.ts"))
        finally:
            http.close()


class SchemaCoverageTests(unittest.TestCase):
    def test_group_subjects_and_verbs_are_documented(self):
        schema = json.loads((Path(__file__).resolve().parents[1] / "api" / "probe-cmd.schema.json").read_text())
        subjects = schema["$defs"]["group_subjects"]
        for verb in ("stop", "disarm", "fired", "ended", "alive"):
            self.assertIn(f"si.v1.capture.group.<gid>.{verb}", subjects)
        for verb in ("group_start", "group_stop", "group_buffer", "group_arm", "group_disarm"):
            self.assertIn(verb, schema["$defs"]["verbs"])

    def test_cmd_pattern_does_not_overlap_the_group_subjects(self):
        self.assertFalse(subject(GID, "stop").startswith(cmd_pattern("la").rstrip("*")))


if __name__ == "__main__":
    unittest.main()
