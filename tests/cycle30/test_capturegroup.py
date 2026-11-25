"""Cycle 30 WP1: the pure group planner (streamscope/capturegroup.py): validation texts, ids, names, timing, rollback."""
import unittest

from streamscope import capturegroup as cg

NOW = 1795625700.0
GB = 10**9


def inputs(**overrides):
    base = {
        "la": {"id": "la", "name": "LA", "enabled": True, "status": "running", "capture_seconds": 30,
               "bitrate_bps": 10_000_000, "recording": None, "trigger": None},
        "out": {"id": "out", "name": "LA out", "enabled": True, "status": "running", "capture_seconds": 60,
                "bitrate_bps": 8_000_000, "recording": None, "trigger": None},
        "bak": {"id": "bak", "name": "Backup", "enabled": True, "status": "running", "capture_seconds": 20,
                "bitrate_bps": 6_000_000, "recording": None, "trigger": None},
    }
    for key, patch in overrides.items():
        base[key] = {**base[key], **patch} if patch is not None else None
    return [v for v in base.values() if v]


def request(**extra):
    return {"stream_id": "la", "mode": "record", "duration_s": 900, "companions": [{"stream_id": "out", "label": "Output"}],
            "label": "Source", **extra}


def plan(req=None, ins=None, settings=None, **kw):
    return cg.plan(req or request(), ins or inputs(), settings or {}, NOW, gid="g7f3a9c", **kw)


class PlannerTests(unittest.TestCase):
    def test_record_plan_shape(self):
        planned = plan(meta={"title": "NHL feed", "reference": "INC-1", "description": "d"})
        group = planned["group"]
        self.assertEqual((group["id"], group["mode"], group["t0"], group["size"]), ("g7f3a9c", "record", NOW, 2))
        first, second = planned["members"]
        self.assertEqual((first["stream_id"], first["label"], first["index"]), ("la", "Source", 0))
        spec = second["spec"]
        self.assertEqual((spec["start_at"], spec["duration_s"], spec["name_suffix"]), (NOW, 900.0, "-g7f3a9c"))
        self.assertEqual(spec["meta"]["title"], "NHL feed · Output")
        self.assertEqual(spec["meta"]["reference"], "INC-1")
        self.assertEqual(spec["group"]["siblings"], ["la", "out"])
        self.assertEqual(spec["source"], 'Live recording of input LA out (out), group "NHL feed" 2 of 2')

    def test_manual_mode_and_titles(self):
        planned = plan(request(duration_s=None), mode="manual", meta={"title": "x"})
        self.assertEqual(planned["group"]["mode"], "manual")
        self.assertIsNone(planned["members"][0]["spec"]["duration_s"])
        planned = plan(request(label="", companions=[{"stream_id": "out"}]), meta={"title": "Only name"})
        self.assertEqual([m["spec"]["meta"]["title"] for m in planned["members"]], ["Only name", "Only name"])
        planned = plan(meta={})
        self.assertEqual(planned["members"][0]["spec"]["meta"]["title"], "")
        self.assertIn("group g7f3a9c 1 of 2", planned["members"][0]["spec"]["source"])
        long = plan(meta={"title": "n" * 120})
        self.assertEqual(len(long["members"][0]["spec"]["meta"]["title"]), 120)

    def test_group_id_shape(self):
        for _ in range(20):
            self.assertTrue(cg.valid_group_id(cg.new_group_id()))
        self.assertFalse(cg.valid_group_id("g12"))
        self.assertTrue(cg.plan(request(), inputs(), {}, NOW)["group"]["id"].startswith("g"))

    def test_prepend_uses_smallest_ring(self):
        planned = plan(request(include_buffer=True, companions=[{"stream_id": "out"}, {"stream_id": "bak"}]))
        self.assertEqual({m["spec"]["pre_s"] for m in planned["members"]}, {20.0})
        self.assertIsNone(plan()["members"][0]["spec"]["pre_s"])

    def test_buffer_window_is_min_ring(self):
        planned = plan(request(mode="buffer"), mode="buffer")
        spec = planned["members"][1]["spec"]
        self.assertEqual((spec["since"], spec["until"]), (NOW - 30, NOW))

    def test_errors(self):
        def refused(text, req=None, ins=None, settings=None, **kw):
            with self.assertRaises(cg.GroupError) as caught:
                plan(req, ins, settings, **kw)
            self.assertEqual(str(caught.exception), text)

        refused("each input can be in the group once", request(companions=[{"stream_id": "la"}]))
        refused("each input can be in the group once", request(companions=[{"stream_id": "out"}, {"stream_id": "out"}]))
        refused("ghost: unknown input", request(companions=[{"stream_id": "ghost"}]))
        refused("LA out: input is not running", ins=inputs(out={"status": "failed"}))
        refused("LA out: input is not running", ins=inputs(out={"enabled": False}))
        refused("stream is not running", request(stream_id="nope"))
        refused("a group can have at most 2 streams", request(companions=[{"stream_id": "out"}, {"stream_id": "bak"}]),
                settings={"capture_group_max_members": 1})  # clamped up to 2
        refused("LA out is already recording; stop it first", ins=inputs(out={"recording": {"name": "x"}}))
        refused("duration must be between 1 s and 24 h", request(duration_s=90000))
        refused("label is longer than 32 characters", request(label="x" * 33))
        refused("on_member_stop must be stop_all or continue", request(group={"on_member_stop": "bogus"}))

    def test_member_limit_setting(self):
        three = request(companions=[{"stream_id": "out"}, {"stream_id": "bak"}])
        with self.assertRaisesRegex(cg.GroupError, "at most 4 streams"):
            plan(request(companions=[{"stream_id": s} for s in ("out", "bak", "d", "e")]),
                 inputs() + [{**inputs()[0], "id": "d"}, {**inputs()[0], "id": "e"}])
        self.assertEqual(plan(three)["group"]["size"], 3)
        self.assertEqual(cg.max_members({"capture_group_max_members": 99}), 8)
        self.assertEqual(cg.max_members({"capture_group_max_members": 0}), 2)
        self.assertEqual(cg.max_members({}), 4)

    def test_size_estimate(self):
        # 18 Mb/s for 900 s = 2.0 GB
        plan(free_bytes=10 * GB)
        with self.assertRaises(cg.GroupError) as caught:
            plan(request(duration_s=3600), free_bytes=6 * GB)
        self.assertRegex(str(caught.exception), r"^this group needs about 8 GB; \d GB are free above the 2 GiB reserve$")
        plan(request(duration_s=None), mode="manual", free_bytes=1)  # manual: length unknown, never refused

    def test_write_budget(self):
        with self.assertRaisesRegex(cg.GroupError, r"capture write budget reached \(24 of 20 Mb/s in use\)"):
            plan(settings={"max_capture_write_bps": 20_000_000}, write_bps_in_use=6_000_000)
        plan(settings={"max_capture_write_bps": 0}, write_bps_in_use=10**12)

    def test_trigger_plan(self):
        req = request(mode="trigger", duration_s=None, scte35=True, pre_s=15, post_s=40, group={"watch": "any"})
        planned = plan(req, mode="trigger")
        self.assertEqual([m["role"] for m in planned["members"]], ["leader", "leader"])
        self.assertIsNone(planned["group"]["t0"])
        main = plan({**req, "group": {}}, mode="trigger")
        self.assertEqual([m["role"] for m in main["members"]], ["leader", "follower"])
        follower = main["members"][1]["spec"]["trigger"]
        self.assertEqual((follower["scte35"], follower["pre_s"], follower["post_s"]), (False, 15.0, 40.0))
        self.assertEqual(main["members"][0]["spec"]["trigger"]["scte35"], True)

    def test_trigger_errors(self):
        req = request(mode="trigger", duration_s=None, scte35=True)
        with self.assertRaisesRegex(cg.GroupError, "choose at least one trigger condition"):
            plan({**req, "scte35": False}, mode="trigger")
        with self.assertRaises(cg.GroupError) as caught:
            plan({**req, "pre_s": 45}, mode="trigger")
        self.assertEqual(
            str(caught.exception), 'LA keeps only 30 s of rolling buffer; "before" can be at most 30 s for this group')
        with self.assertRaisesRegex(cg.GroupError, "watch must be main or any"):
            plan({**req, "group": {"watch": "x"}}, mode="trigger")
        with self.assertRaisesRegex(cg.GroupError, "unknown SCTE-35 command: nope"):
            plan({**req, "scte35_commands": ["nope"]}, mode="trigger")
        with self.assertRaisesRegex(cg.GroupError, "LA out already has a trigger armed"):
            plan(req, ins=inputs(out={"trigger": {"scte35": True}}), mode="trigger")


class HelperTests(unittest.TestCase):
    def test_stop_and_fire_windows(self):
        self.assertEqual(cg.stop_plan(100.0, 0.5), 100.5)
        self.assertEqual(cg.fire_window(100.0, 30, 60), (70.0, 160.0))

    def test_rollback_needed(self):
        ok = [{"index": 0, "ok": True}, {"index": 1, "ok": True}]
        self.assertEqual(cg.rollback_needed(ok), [])
        self.assertEqual(cg.rollback_needed([ok[0], {"index": 1, "ok": False, "error": "x"}, {"index": 2, "ok": True}]), [0, 2])

    def test_start_failure_text(self):
        planned = plan()
        replies = [{"index": 0, "ok": True}, {"index": 1, "ok": False, "error": "input is not running"}]
        self.assertEqual(cg.start_failure(planned, replies), "LA out: input is not running; nothing was recorded")

    def test_early_end_policy(self):
        self.assertFalse(cg.is_early_end("duration reached"))
        self.assertFalse(cg.is_early_end("stopped manually"))
        self.assertFalse(cg.is_early_end('companion "Output" stopped: disk too slow'))
        for reason in ("write error: x", "disk too slow", "low disk space", "size limit 50.0 GiB reached", "receiver restarted"):
            self.assertTrue(cg.is_early_end(reason), reason)
        self.assertEqual(cg.cascade_reason("Output", "low disk space"), 'companion "Output" stopped: low disk space')

    def test_liveness(self):
        self.assertEqual(cg.liveness({"a": 100.0, "b": 70.0, "c": 79.9}, 100.0), ["b", "c"])
        self.assertEqual(cg.liveness({"a": 100.0, "b": 79.0}, 100.0), ["b"])
        self.assertEqual(cg.liveness({"a": 90.0}, 100.0, timeout=5), ["a"])

    def test_member_names_and_origin(self):
        names = cg.member_names("la-20261125-101500-0500-rec-manual-g7f3a9c.ts", "la", ["la", "out"])
        self.assertEqual(names, ["la-20261125-101500-0500-rec-manual-g7f3a9c.ts",
                                 "out-20261125-101500-0500-rec-manual-g7f3a9c.ts"])
        group = plan(meta={"title": "N"})["members"][1]["spec"]["group"]
        origin = cg.build_origin(group, "out-20261125-101500-0500-rec-900s-g7f3a9c.ts", "out",
                                 {"t_end": NOW + 900, "end_reason": "duration reached", "start_skew_ms": 0.9})
        self.assertEqual((origin["kind"], origin["v"]), ("capture", 1))
        block = origin["group"]
        self.assertEqual((block["id"], block["index"], block["label"], block["size"]), ("g7f3a9c", 1, "Output", 2))
        self.assertEqual([m["name"] for m in block["members"]],
                         ["la-20261125-101500-0500-rec-900s-g7f3a9c.ts", "out-20261125-101500-0500-rec-900s-g7f3a9c.ts"])
        self.assertEqual((block["end_reason"], block["start_skew_ms"], block["clock_offset_ms"]),
                         ("duration reached", 0.9, 0.0))
        self.assertEqual(set(block), {
            "id", "name", "mode", "index", "label", "size", "watch", "on_member_stop", "members", "t0", "t_end", "pre_roll_s",
            "first_packet_at", "start_skew_ms", "cmd_latency_ms", "clock_offset_ms", "backfill_short_ms", "stop_late_ms",
            "end_reason", "trigger_reason"})

    def test_group_response(self):
        planned = plan()
        rows = [{"index": 0, "name": "a.ts", "cmd_latency_ms": 9.8}, {"index": 1, "name": "b.ts", "cmd_latency_ms": 14.2}]
        block = cg.group_response(planned, rows, "recording")
        self.assertEqual(block["id"], "g7f3a9c")
        self.assertEqual(block["t0"], NOW)
        self.assertEqual([m["state"] for m in block["members"]], ["recording", "recording"])
        self.assertEqual(block["members"][1]["cmd_latency_ms"], 14.2)
        self.assertEqual(set(block["members"][0]), {"index", "stream_id", "label", "name", "state", "cmd_latency_ms",
                                                    "clock_offset_ms"})

    def test_capabilities(self):
        self.assertEqual(cg.capabilities({}), {
            "groups": True, "version": 1, "max_members": 4, "watch": ["main", "any"],
            "on_member_stop": ["stop_all", "continue"], "stop_margin_s": 0.5, "ad_hoc_urls": False})
        self.assertEqual(cg.capabilities({"capture_group_max_members": 6, "capture_group_stop_margin_s": 1})["max_members"], 6)

    def test_no_such_group(self):
        self.assertEqual(str(cg.NoSuchGroup("g7f3a9c")), "no running group g7f3a9c")


if __name__ == "__main__":
    unittest.main()
