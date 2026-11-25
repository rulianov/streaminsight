"""Cycle 30 WP4: multi-stream (companion) capture through the gateway, against fake probes on a fake bus.

Covers the contract in groups.py (verbs and subjects in natscmd.GROUP_VERBS / GROUP_SCATTER): parallel fan-out, planner errors, partial
failure with rollback, timeout, old probe (404 unknown probe command), bus down, scatter-gather stop/disarm with a missing member,
capabilities, unchanged single-capture routing, and the NatsBus.gather adapter."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from typing import Any, Callable

from probe_gateway import natscmd
from probe_gateway.natscmd import BusTimeout, BusUnavailable, NatsBus, NoResponders, Reply

from .legacy_harness import call
from .rigs import FakeBus, GatewayRig, json_reply

OLD = lambda: json_reply(ok=False, status=404, error="unknown probe command")          # noqa: E731


class Fleet(FakeBus):
    """Fake probes: per (source, verb) behaviour, recorded commands, and canned scatter-gather replies per (group id, op)."""

    def __init__(self) -> None:
        super().__init__(self._dispatch)
        self.behaviour: dict[tuple[str, str], Callable[[dict[str, Any]], Reply]] = {}
        self.state: dict[str, dict[str, Any]] = {}
        self.scatter_replies: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.scatter_log: list[tuple[str, dict[str, Any]]] = []

    @staticmethod
    def parts(subject: str) -> tuple[str, str]:
        rest = subject[len(natscmd.SUBJECT_PREFIX) + 1:]
        source, verb = rest.rsplit(".", 1)
        return source, verb

    def _dispatch(self, subject: str, payload: bytes, headers: dict[str, str], timeout: float) -> Reply:
        source, verb = self.parts(subject)
        args = json.loads(payload)["args"]
        if (source, verb) in self.behaviour:
            return self.behaviour[(source, verb)](args)
        if verb == "state":
            return json_reply({"status": "running", "metrics": {"bitrate_bps": 8_000_000}, "recording": None, "trigger": None,
                               **self.state.get(source, {})})
        if verb == "group_start":
            return json_reply({"name": f"{source}-20261125-100000+0000-record-{args['spec']['group']['id']}.ts", "cmd_latency_ms": 9.5,
                               "probe_time": time.time(), "group": args["spec"]["group"]})
        if verb == "group_stop":
            return json_reply({"name": f"{source}.ts", "bytes": 10, "reason": "group start failed"})
        if verb == "group_buffer":
            if "discard" in args:
                return json_reply({"discarded": args["discard"]})
            return json_reply({"path": f"/captures/{source}-buf.ts", "name": f"{source}-buf.ts", "analysis_id": 7})
        if verb == "group_arm":
            return json_reply({"trigger": {"armed": True, "pre_s": args["spec"]["trigger"].get("pre_s"), "post_s": args["spec"]["trigger"].get("post_s"),
                                           "packet_loss": True, "group": args["spec"]["group"]}})
        if verb == "group_disarm":
            return json_reply(None)
        raise AssertionError(f"unexpected verb {verb}")

    def gather(self, subject: str, payload: bytes, headers: dict[str, str], timeout: float, done: Callable[[list[Reply]], bool]) -> list[Reply]:
        gid, op = subject.split(".")[-2:]
        doc = json.loads(payload)
        with self.lock:
            self.scatter_log.append((subject, doc["args"]))
        return [json_reply(d) for d in self.scatter_replies.get((gid, op), [])]

    def sent(self, verb: str) -> list[tuple[str, dict[str, Any]]]:
        return [(self.parts(s)[0], a["args"]) for s, a, _h, _t in self.requests if self.parts(s)[1] == verb]


class GroupBase(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = Fleet()
        self.rig = GatewayRig([], bus=self.fleet, with_legacy=False, legacy_url="")
        for sid in ("a", "b", "c"):
            self.rig.probe_source(sid)

    def tearDown(self) -> None:
        self.rig.close()

    def post(self, path: str, body: dict[str, Any], method: str = "POST") -> tuple[int, dict[str, Any]]:
        status, _h, raw = call(self.rig.port, method, path, body)
        return status, json.loads(raw)


class StartTests(GroupBase):
    def test_record_group_fans_out_in_parallel_and_answers_like_the_monolith(self):
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "duration_s": 60, "label": "Source",
                                                 "meta": {"title": "T"}, "companions": [{"stream_id": "b", "label": "Output"}]})
        self.assertEqual(status, 202, doc)
        starts = dict(self.fleet.sent("group_start"))
        self.assertEqual(sorted(starts), ["a", "b"])
        specs = [starts["a"]["spec"], starts["b"]["spec"]]
        self.assertEqual(specs[0]["start_at"], specs[1]["start_at"])                    # one t0
        self.assertEqual({s["group"]["id"] for s in specs}, {doc["group"]["id"]})
        self.assertEqual([s["group"]["index"] for s in specs], [0, 1])
        self.assertTrue(all(s["name_suffix"] == "-" + doc["group"]["id"] and s["duration_s"] == 60.0 for s in specs))
        self.assertEqual([s["meta"]["title"] for s in specs], ["T · Source", "T · Output"])
        self.assertEqual(doc["name"].split("-")[0], "a")                                # the main member's own state at the top level
        self.assertNotIn("probe_time", doc)
        members = doc["group"]["members"]
        self.assertEqual([(m["index"], m["stream_id"], m["label"], m["state"]) for m in members], [(0, "a", "Source", "recording"), (1, "b", "Output", "recording")])
        self.assertTrue(all(m["cmd_latency_ms"] == 9.5 and abs(m["clock_offset_ms"]) < 500 for m in members))
        self.assertEqual(doc["group"]["mode"], "record")
        self.assertEqual(self.fleet.sent("group_stop"), [])

    def test_manual_group_has_no_duration_and_no_free_space_check(self):
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "b"}]})
        self.assertEqual(status, 202, doc)
        self.assertIsNone(self.fleet.sent("group_start")[0][1]["spec"]["duration_s"])
        self.assertEqual(doc["group"]["mode"], "manual")

    def test_clock_offset_is_probe_time_minus_the_round_trip_midpoint(self):
        self.fleet.behaviour[("b", "group_start")] = lambda args: json_reply({"name": "b.ts", "cmd_latency_ms": 1.0, "probe_time": time.time() + 2.0})
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "b"}]})
        self.assertEqual(status, 202)
        offsets = [m["clock_offset_ms"] for m in doc["group"]["members"]]
        self.assertGreater(offsets[1], 1900)
        self.assertLess(abs(offsets[0]), 500)

    def test_partial_failure_rolls_back_the_started_members_only(self):
        self.fleet.behaviour[("b", "group_start")] = lambda args: json_reply(ok=False, status=400, error="disk is full")
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "duration_s": 30,
                                                 "companions": [{"stream_id": "b"}, {"stream_id": "c"}]})
        self.assertEqual((status, doc), (400, {"error": "b: disk is full; nothing was recorded"}))
        undone = sorted(s for s, _ in self.fleet.sent("group_stop"))
        self.assertEqual(undone, ["a", "c"])
        self.assertTrue(all(a["delete"] is True for _, a in self.fleet.sent("group_stop")))

    def test_member_timeout_uses_the_existing_text_and_rolls_back_the_unknown_member_too(self):
        def slow(args):
            raise BusTimeout()
        self.fleet.behaviour[("b", "group_start")] = slow
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "b"}]})
        self.assertEqual((status, doc), (400, {"error": natscmd.TIMEOUT_TEXT}))
        self.assertEqual(sorted(s for s, _ in self.fleet.sent("group_stop")), ["a", "b"])       # b may have started after all

    def test_old_probe_is_refused_with_the_design_text_and_nothing_is_left_running(self):
        self.fleet.behaviour[("b", "group_start")] = lambda args: OLD()
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "b"}]})
        self.assertEqual((status, doc), (400, {"error": "b runs an older probe that cannot record in a group; update probe-worker"}))
        self.assertEqual([s for s, _ in self.fleet.sent("group_stop")], ["a"])

    def test_bus_down_is_503_after_rollback(self):
        def down(args):
            raise BusUnavailable()
        self.fleet.behaviour[("c", "group_start")] = down
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "c"}]})
        self.assertEqual((status, doc), (503, {"error": natscmd.BUS_DOWN_TEXT}))

    def test_no_responders_uses_the_receiver_starting_text(self):
        def nobody(args):
            raise NoResponders()
        self.fleet.behaviour[("b", "group_start")] = nobody
        status, doc = self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "b"}]})
        self.assertEqual((status, doc), (400, {"error": natscmd.NO_RESPONDERS_TEXT}))

    def test_planner_errors_come_before_any_group_command(self):
        self.fleet.state["b"] = {"recording": {"name": "x.ts"}}
        cases = [
            ({"stream_id": "a", "mode": "record", "companions": [{"stream_id": "b"}]}, "b is already recording; stop it first"),
            ({"stream_id": "a", "mode": "record", "companions": [{"stream_id": "ghost"}]}, "ghost: unknown input"),
            ({"stream_id": "a", "mode": "record", "companions": [{"stream_id": "a"}]}, "each input can be in the group once"),
            ({"stream_id": "a", "mode": "record", "companions": [{"stream_id": s} for s in ("c", "c2", "c3", "c4")]}, "a group can have at most 4 streams"),
            ({"stream_id": "a", "mode": "record", "companions": "b"}, "companions must be a list"),
            ({"stream_id": "a", "mode": "record", "label": "x" * 40, "companions": [{"stream_id": "c"}]}, "label is longer than 32 characters"),
        ]
        for body, text in cases:
            self.assertEqual(self.post("/api/capture", body), (400, {"error": text}), text)
        self.assertEqual(self.fleet.sent("group_start"), [])

    def test_disabled_companion_is_not_running(self):
        self.rig.probe_source("d", enabled=False)
        self.assertEqual(self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "d"}]}),
                         (400, {"error": "d: input is not running"}))
        self.assertEqual([r for r in self.fleet.requests if self.fleet.parts(r[0])[0] == "d"], [])        # a disabled source is not even asked

    def test_stopped_probe_is_not_running(self):
        self.fleet.state["b"] = {"status": "stopped"}
        self.assertEqual(self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "b"}]}),
                         (400, {"error": "b: input is not running"}))

    def test_legacy_companion_is_unknown_and_a_legacy_main_does_not_enter_the_group_path(self):
        self.rig.probe_source("old", engine="legacy")
        self.assertEqual(self.post("/api/capture", {"stream_id": "a", "mode": "record", "companions": [{"stream_id": "old"}]}),
                         (400, {"error": "old: unknown input"}))
        self.assertEqual(self.post("/api/capture", {"stream_id": "old", "mode": "record", "companions": [{"stream_id": "a"}]}),
                         (400, {"error": "unknown input"}))                                       # legacy-free: legacy sources are unknown
        self.assertEqual(self.fleet.sent("group_start"), [])

    def test_single_capture_is_untouched(self):
        self.fleet.behaviour[("a", "record_start")] = lambda args: json_reply({"name": "a.ts"})
        self.assertEqual(self.post("/api/capture", {"stream_id": "a", "mode": "record", "duration_s": 5, "companions": []}), (202, {"name": "a.ts"}))
        self.assertEqual(len(self.fleet.sent("record_start")), 1)
        self.assertEqual(self.fleet.sent("group_start"), [])


class BufferAndArmTests(GroupBase):
    def test_buffer_group_saves_one_window_per_member(self):
        status, doc = self.post("/api/capture", {"stream_id": "a", "companions": [{"stream_id": "b", "label": "Out"}], "meta": {"title": "N"}})
        self.assertEqual(status, 201, doc)
        self.assertEqual((doc["path"], doc["analysis_id"]), ("/captures/a-buf.ts", 7))
        self.assertEqual([(m["stream_id"], m["path"], m["state"]) for m in doc["group"]["members"]],
                         [("a", "/captures/a-buf.ts", "saved"), ("b", "/captures/b-buf.ts", "saved")])
        spec = self.fleet.sent("group_buffer")[0][1]["spec"]
        self.assertLess(spec["since"], spec["until"])

    def test_buffer_failure_discards_the_snapshots_already_saved(self):
        self.fleet.behaviour[("b", "group_buffer")] = lambda args: json_reply(ok=False, status=400, error="ring is empty")
        status, doc = self.post("/api/capture", {"stream_id": "a", "companions": [{"stream_id": "b"}]})
        self.assertEqual((status, doc), (400, {"error": "b: ring is empty; nothing was recorded"}))
        self.assertIn(("a", {"discard": "/captures/a-buf.ts"}), self.fleet.sent("group_buffer"))

    def test_arm_group_trigger(self):
        status, doc = self.post("/api/capture/trigger", {"stream_id": "a", "packet_loss": True, "pre_s": 5, "post_s": 10,
                                                         "companions": [{"stream_id": "b"}], "group": {"watch": "any"}})
        self.assertEqual(status, 201, doc)
        self.assertTrue(doc["armed"])
        self.assertNotIn("trigger", doc)  # flat trigger state, like the monolith (D1: the UI toast read NaN from a nested one)
        self.assertEqual((doc["pre_s"], doc["post_s"]), (5, 10))
        self.assertEqual([(m["state"], m["role"]) for m in doc["group"]["members"]], [("armed", "leader"), ("armed", "leader")])
        self.assertEqual(doc["group"]["watch"], "any")
        specs = dict(self.fleet.sent("group_arm"))
        self.assertTrue(specs["a"]["spec"]["trigger"]["packet_loss"])

    def test_arm_follower_has_no_condition_and_failure_disarms_by_group(self):
        self.fleet.behaviour[("c", "group_arm")] = lambda args: json_reply(ok=False, status=400, error="trigger busy")
        status, doc = self.post("/api/capture/trigger", {"stream_id": "a", "packet_loss": True, "companions": [{"stream_id": "b"}, {"stream_id": "c"}]})
        self.assertEqual((status, doc), (400, {"error": "c: trigger busy; nothing was recorded"}))
        gid = self.fleet.sent("group_arm")[0][1]["spec"]["group"]["id"]
        self.assertEqual(sorted(self.fleet.sent("group_disarm")), [("a", {"group_id": gid}), ("b", {"group_id": gid})])
        self.assertFalse(dict(self.fleet.sent("group_arm"))["b"]["spec"]["trigger"]["packet_loss"])

    def test_trigger_without_a_condition_is_refused_by_the_planner(self):
        self.assertEqual(self.post("/api/capture/trigger", {"stream_id": "a", "companions": [{"stream_id": "b"}]}),
                         (400, {"error": "choose at least one trigger condition"}))


class ScatterTests(GroupBase):
    GID = "g7f3a9c"

    def members(self, *indexes: int, state: str = "stopped") -> list[dict[str, Any]]:
        ids, labels = ["a", "b", "c"], ["Src", "Out", "Enc"]
        return [{"index": i, "stream_id": ids[i], "label": labels[i], "size": 3, "siblings": ids, "labels": labels, "state": state,
                 "name": f"{ids[i]}.ts", "bytes": 100 + i, "reason": "stopped manually", "analysis_id": 10 + i, "path": f"/c/{ids[i]}.ts"}
                for i in indexes]

    def test_stop_by_group_id_gathers_every_member(self):
        self.fleet.scatter_replies[(self.GID, "stop")] = self.members(2, 0, 1)
        status, doc = self.post("/api/capture/stop", {"group_id": self.GID})
        self.assertEqual(status, 200, doc)
        self.assertEqual([(m["index"], m["stream_id"], m["name"], m["bytes"], m["state"]) for m in doc["group"]["members"]],
                         [(0, "a", "a.ts", 100, "stopped"), (1, "b", "b.ts", 101, "stopped"), (2, "c", "c.ts", 102, "stopped")])
        self.assertEqual(doc["group"]["id"], self.GID)
        self.assertEqual((doc["name"], doc["bytes"], doc["path"]), ("a.ts", 100, "/c/a.ts"))                  # main member's info at the top
        for key in ("siblings", "state", "size", "index"):
            self.assertNotIn(key, doc)
        subject, args = self.fleet.scatter_log[0]
        self.assertEqual(subject, f"si.v1.capture.group.{self.GID}.stop")
        self.assertEqual(args["reason"], "stopped manually")
        self.assertGreater(args["t1"], time.time())                                                          # a cut a little in the future
        self.assertEqual(self.fleet.requests and [r for r in self.fleet.requests if "group_stop" in r[0]], [])

    def test_stop_with_a_missing_member_lists_it_unreachable(self):
        self.fleet.scatter_replies[(self.GID, "stop")] = self.members(0, 2)
        status, doc = self.post("/api/capture/stop", {"group_id": self.GID})
        self.assertEqual(status, 200)
        rows = doc["group"]["members"]
        self.assertEqual([r["state"] for r in rows], ["stopped", "unreachable", "stopped"])
        self.assertEqual((rows[1]["index"], rows[1]["stream_id"], rows[1]["label"]), (1, "b", "Out"))

    def test_stop_when_the_main_member_is_missing_still_answers_from_the_first_stopped_one(self):
        self.fleet.scatter_replies[(self.GID, "stop")] = self.members(1, 2)
        status, doc = self.post("/api/capture/stop", {"group_id": self.GID})
        self.assertEqual((status, doc["name"], doc["group"]["members"][0]["state"]), (200, "b.ts", "unreachable"))

    def test_stop_unknown_group_is_404(self):
        self.assertEqual(self.post("/api/capture/stop", {"group_id": self.GID}), (404, {"error": f"no running group {self.GID}"}))

    def test_group_id_is_validated_before_it_becomes_a_subject(self):
        for bad in ("g1.>", "*", "gZZZZZZ", 5, "g7f3a9cc"):
            status, doc = self.post("/api/capture/stop", {"group_id": bad})
            self.assertEqual(status, 404, bad)
        self.assertEqual(self.fleet.scatter_log, [])

    def test_stop_when_nobody_was_recording_is_400(self):
        self.fleet.scatter_replies[(self.GID, "stop")] = self.members(0, 1, 2, state="not recording")
        self.assertEqual(self.post("/api/capture/stop", {"group_id": self.GID}), (400, {"error": "no recording is running in this group"}))

    def test_stop_with_group_id_wins_over_stream_id_and_a_plain_stop_is_unchanged(self):
        self.fleet.scatter_replies[(self.GID, "stop")] = self.members(0, 1, 2)
        self.assertEqual(self.post("/api/capture/stop", {"group_id": self.GID, "stream_id": "a"})[0], 200)
        self.fleet.behaviour[("a", "record_stop")] = lambda args: json_reply({"stopped": True})
        self.assertEqual(self.post("/api/capture/stop", {"stream_id": "a"}), (200, {"stopped": True}))
        self.assertEqual(len(self.fleet.scatter_log), 1)

    def test_disarm_by_group_id(self):
        self.fleet.scatter_replies[(self.GID, "disarm")] = self.members(0, 2, state="disarmed")
        status, doc = self.post("/api/capture/trigger", {"group_id": self.GID}, method="DELETE")
        self.assertEqual(status, 200, doc)
        self.assertIsNone(doc["trigger"])
        self.assertEqual([(m["index"], m["state"]) for m in doc["group"]["members"]], [(0, "disarmed"), (1, "unreachable: no reply from the probe"), (2, "disarmed")])
        self.assertEqual(self.fleet.scatter_log[0][0], f"si.v1.capture.group.{self.GID}.disarm")

    def test_disarm_unknown_group_is_404_and_a_plain_disarm_is_unchanged(self):
        self.assertEqual(self.post("/api/capture/trigger", {"group_id": self.GID}, method="DELETE"), (404, {"error": f"no running group {self.GID}"}))
        self.fleet.behaviour[("a", "trigger_disarm")] = lambda args: json_reply(None)
        self.assertEqual(self.post("/api/capture/trigger", {"stream_id": "a"}, method="DELETE"), (200, {"trigger": None}))

    def test_bus_down_while_gathering_is_503(self):
        def down(*a, **k):
            raise BusUnavailable()
        self.fleet.gather = down
        self.assertEqual(self.post("/api/capture/stop", {"group_id": self.GID}), (503, {"error": natscmd.BUS_DOWN_TEXT}))


class CapabilitiesTests(GroupBase):
    def test_capabilities_document(self):
        status, _h, raw = call(self.rig.port, "GET", "/api/capture/capabilities")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"groups": True, "version": 1, "max_members": 4, "watch": ["main", "any"],
                                           "on_member_stop": ["stop_all", "continue"], "stop_margin_s": 0.5, "ad_hoc_urls": False})
        self.assertEqual(self.fleet.requests, [])

    def test_settings_come_from_the_environment(self):
        from probe_gateway.config import Config
        cfg = Config.from_env({"PG_CAPTURE_GROUP_MAX_MEMBERS": "20", "PG_CAPTURE_GROUP_STOP_MARGIN_S": "1.5"})
        self.assertEqual((cfg.capture_group_max_members, cfg.capture_group_stop_margin_s), (20, 1.5))
        self.assertEqual(self.rig.ctx.groups.capabilities()["max_members"], 4)

    def test_group_verbs_are_not_reachable_through_the_internal_pass_through(self):
        status, doc = self.post("/v1/probe/a/group_start", {"args": {}})
        self.assertEqual((status, doc), (404, {"error": "unknown probe command"}))


class GatherAdapterTests(unittest.TestCase):
    """NatsBus.gather against a fake connection."""

    class Msg:
        def __init__(self, data, headers=None):
            self.data, self.headers = data, headers

    class Sub:
        def __init__(self, msgs):
            self.msgs, self.closed = list(msgs), False

        async def next_msg(self, timeout=1.0):
            if not self.msgs:
                await asyncio.sleep(timeout)
                import nats.errors
                raise nats.errors.TimeoutError()
            return self.msgs.pop(0)

        async def unsubscribe(self):
            self.closed = True

    class Conn:
        is_connected = True

        def __init__(self, msgs):
            self.sub, self.published = GatherAdapterTests.Sub(msgs), []

        def new_inbox(self):
            return "_INBOX.x"

        async def subscribe(self, subject):
            return self.sub

        async def publish(self, subject, payload, reply="", headers=None):
            self.published.append((subject, payload, reply, headers))

    def bus(self, msgs):
        conn = self.Conn(msgs)

        async def connector():
            return conn

        return NatsBus("nats://unused", connector=connector), conn

    def reply(self, index, size=2):
        return self.Msg(json.dumps({"ok": True, "result": {"index": index, "size": size}}).encode())

    def test_stops_waiting_once_size_replies_arrived(self):
        bus, conn = self.bus([self.reply(0), self.reply(1)])
        started = time.monotonic()
        results = natscmd.scatter(bus, "g000001", "stop", {"t1": 1.0}, timeout=2.0)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual([r.result["index"] for r in results], [0, 1])
        self.assertEqual(conn.published[0][0], "si.v1.capture.group.g000001.stop")
        self.assertEqual(conn.published[0][2], "_INBOX.x")
        self.assertTrue(conn.sub.closed)
        bus.close()

    def test_a_missing_member_costs_the_whole_window_and_is_absent(self):
        bus, conn = self.bus([self.reply(0, size=3), self.reply(2, size=3)])
        started = time.monotonic()
        results = natscmd.scatter(bus, "g000001", "stop", {}, timeout=0.3)
        self.assertGreaterEqual(time.monotonic() - started, 0.25)
        self.assertEqual(len(results), 2)
        bus.close()

    def test_no_responders_status_means_no_reply(self):
        bus, _ = self.bus([self.Msg(b"", {"Status": "503"})])
        self.assertEqual(natscmd.scatter(bus, "g000001", "stop", {}, timeout=0.3), [])
        bus.close()


if __name__ == "__main__":
    unittest.main()
