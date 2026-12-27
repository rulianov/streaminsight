"""2.7.0 package 7B: ad marker supervision, the rules and the single application."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from streamscope import scte35_watch as W
from streamscope.channel_settings import SqliteSettings
from streamscope.store import Store

FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures/scte35_watch.json").read_text())
T = 1_800_000_000.0
ALL = {"v": 1, "no_marker_h": 6, "no_return_s": 600, "overrun_s": 30}


def marker(out=True, event_id=7, duration=None, auto=False, preroll=None, command="splice_insert", crc=True):
    detail = {"splice_event_id": event_id, "out_of_network": out}
    if duration is not None:
        detail["break_duration"] = {"duration_s": duration, "auto_return": auto}
    return {"command": command, "crc_ok": crc, "detail": detail, "summary": {"preroll_s": preroll} if preroll else {}}


class Channel:
    def __init__(self, markers=ALL, at=T):
        self.markers, self.rows, self.alarms, self.n = dict(markers), [], [], 0
        self.state = None
        self.look(at)

    def look(self, now, *events, down=False):
        for ts, data in events:
            self.n += 1
            self.rows.append({"id": self.n, "ts": ts, "data": data})
        rows = [r for r in self.rows if self.state and r["ts"] >= W.since_of(self.state)]
        self.state, new = W.step(self.state, self.markers, rows, now, down)
        self.state = json.loads(json.dumps(self.state))          # as after a restart
        self.alarms += new
        return [a["code"] for a in new]

    def run(self, start, end, every=600.0, down=False):
        out, now = [], start
        while now <= end:
            out += self.look(now, down=down)
            now += every
        return out


class Missing(unittest.TestCase):
    def setUp(self):
        self.c = Channel({"v": 1, "no_marker_h": 1, "no_return_s": None, "overrun_s": None})

    def test_counted_from_the_start_of_watching_and_raised_once(self):
        self.assertEqual(self.c.run(T + 60, T + 3540, 60), [])
        self.assertEqual(self.c.look(T + 3600), [W.MISSING])
        self.assertEqual(self.c.run(T + 3660, T + 9000, 60), [])
        self.assertEqual(self.c.alarms[0]["text"], "No advertisement marker for 1 h")

    def test_a_marker_clears_and_restarts_the_count(self):
        self.c.run(T, T + 3600, 60)
        self.c.look(T + 3660, (T + 3650, marker(command="time_signal", out=None)))
        self.assertEqual(self.c.state["raised"], {})
        self.assertEqual(self.c.run(T + 3720, T + 7240, 60), [])
        self.assertEqual(self.c.look(T + 7260), [W.MISSING])

    def test_heartbeats_and_bad_crc_are_no_markers(self):
        self.c.run(T, T + 3000, 60)
        self.c.look(T + 3060, (T + 3050, marker(command="splice_null")), (T + 3051, marker(crc=False)))
        self.assertIsNone(self.c.state["last_marker_at"])
        self.assertIn(W.MISSING, self.c.run(T + 3120, T + 3660, 60))

    def test_down_and_no_data_time_does_not_count(self):
        self.c.run(T, T + 1800, 60)
        self.assertEqual(self.c.run(T + 1860, T + 9000, 60, down=True), [])
        self.assertEqual(self.c.run(T + 9060, T + 9600, 60, down=None), [])
        self.assertEqual(self.c.run(T + 9660, T + 11340, 60), [])
        self.assertEqual(self.c.run(T + 11400, T + 11520, 60), [W.MISSING])

    def test_a_check_switched_on_later_counts_from_then(self):
        c = Channel({"v": 1, "no_marker_h": None, "no_return_s": 600, "overrun_s": None})
        c.run(T, T + 7200)
        c.markers["no_marker_h"] = 1
        self.assertEqual(c.run(T + 7800, T + 10800), [])
        self.assertEqual(c.look(T + 11400), [W.MISSING])

    def test_a_long_gap_in_watching_starts_again(self):
        self.c.run(T, T + 3000, 60)
        self.assertEqual(self.c.look(T + 100000), [])


class Breaks(unittest.TestCase):
    def test_no_return(self):
        c = Channel()
        c.look(T + 5, (T + 4, marker()))
        self.assertEqual(c.look(T + 603), [])
        self.assertEqual(c.look(T + 605), [W.NO_RETURN])
        self.assertEqual(c.look(T + 700), [])
        c.look(T + 710, (T + 708, marker(out=False)))
        self.assertIsNone(c.state["break"])
        self.assertEqual(c.state["raised"], {})

    def test_longer_than_announced_once_per_break(self):
        c = Channel()
        c.look(T + 5, (T + 4, marker(duration=60.0)))
        c.look(T + 8, (T + 7, marker(duration=60.0)))                   # repeated marker: the same break
        self.assertEqual(c.state["break"]["since"], T + 4)
        self.assertEqual(c.look(T + 95), [W.BREAK_LONG])
        self.assertEqual(c.look(T + 200), [])
        c.look(T + 210, (T + 208, marker(out=False)))
        c.look(T + 305, (T + 300, marker(event_id=8, duration=60.0)))
        self.assertEqual(c.look(T + 395), [W.BREAK_LONG])

    def test_a_late_return_is_judged_at_its_own_time(self):
        c = Channel()
        c.look(T + 5, (T + 4, marker(duration=60.0)))
        self.assertEqual(c.look(T + 200, (T + 150, marker(out=False))), [W.BREAK_LONG])
        self.assertEqual(c.state["raised"], {})
        c.look(T + 305, (T + 300, marker(duration=60.0)))
        self.assertEqual(c.look(T + 400, (T + 362, marker(out=False))), [])

    def test_preroll_delays_the_start(self):
        c = Channel()
        c.look(T + 5, (T + 4, marker(preroll=8.0)))
        self.assertEqual(c.state["break"]["since"], T + 12)

    def test_auto_return_ends_by_itself(self):
        c = Channel()
        c.look(T + 5, (T + 4, marker(duration=60.0, auto=True)))
        self.assertEqual(c.run(T + 10, T + 900, 10), [])
        self.assertIsNone(c.state["break"])

    def test_nested_start_keeps_the_break_and_an_overdue_one_gives_way(self):
        c = Channel()
        c.look(T + 5, (T + 4, marker(event_id=1, duration=120.0)))
        c.look(T + 35, (T + 34, marker(event_id=2, duration=30.0)))
        self.assertEqual(c.state["break"]["event_id"], 1)
        c.look(T + 1000)
        c.look(T + 1005, (T + 1004, marker(event_id=3)))
        self.assertEqual((c.state["break"]["event_id"], c.state["raised"]), (3, {}))

    def test_nothing_is_raised_while_down(self):
        c = Channel()
        c.look(T + 5, (T + 4, marker()))
        self.assertEqual(c.run(T + 10, T + 900, 10, down=True), [])
        self.assertEqual(c.run(T + 910, T + 1800, 10), [])


def signal(*types, duration=None):
    """A time_signal with segmentation descriptors."""
    return {"command": "time_signal", "crc_ok": True, "detail": {}, "summary": {},
            "descriptors": [{"tag": 2, "segmentation_type_id": t, "segmentation_event_id": t,
                             "segmentation_duration_s": duration} for t in types]}


class SegmentationTypes(unittest.TestCase):
    def test_program_chapter_and_network_types_are_markers_but_no_break(self):
        for kind in (0x10, 0x20, 0x40, 0x50):
            with self.subTest(hex(kind)):
                c = Channel()
                c.look(T + 5, (T + 4, signal(kind, duration=60.0)))
                self.assertIsNone(c.state["break"])
                self.assertEqual(c.state["last_marker_at"], T + 4)
                self.assertEqual(c.look(T + 900), [])

    def test_advertisement_and_placement_types_open_and_close(self):
        for kind in (0x22, 0x30, 0x32, 0x34, 0x36, 0x38, 0x3A, 0x44, 0x46):
            with self.subTest(hex(kind)):
                c = Channel()
                c.look(T + 5, (T + 4, signal(kind, duration=60.0)))
                self.assertEqual((c.state["break"]["announced_s"], c.state["break"]["event_id"]), (60.0, kind))
                c.look(T + 35, (T + 34, signal(kind + 1)))
                self.assertIsNone(c.state["break"])

    def test_the_advertisement_descriptor_counts_behind_a_program_one(self):
        c = Channel()
        c.look(T + 5, (T + 4, signal(0x11, 0x34, duration=60.0)))
        self.assertEqual(c.state["break"]["event_id"], 0x34)
        c.look(T + 35, (T + 34, signal(0x11)))                          # a program end leaves the break open
        self.assertIsNotNone(c.state["break"])


class Manager:
    def __init__(self, path):
        self.store = Store(path)
        self.settings = {"streams": [{"id": "ch-1"}, {"id": "ch-2"}]}
        self.down, self.disabled = set(), set()

    def status(self, lite=False):
        return {"streams": [{"id": i["id"], "url": "udp://192.0.2.1:5000", "status": "disabled" if i["id"] in self.disabled else "running",
                             "channel": {"state": "down" if i["id"] in self.down else "ok"}} for i in self.settings["streams"]]}


class Handler:
    def __init__(self, manager):
        self.manager, self.body = manager, None

    def _json(self, body, status=200):
        self.body = body


class Application(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manager = Manager(Path(tmp.name) / "s.db")
        self.addCleanup(self.manager.store.db.close)

    def set(self, sid, markers):
        store = SqliteSettings(self.manager)
        store.put(sid, store.get(sid)[0], {"markers": markers})

    def event(self, ts, sid, data):
        self.manager.store.scte35(sid, {**data, "timestamp": ts})

    def alarms(self):
        return [dict(r) for r in self.manager.store.db.execute("SELECT stream_id,priority,code,message FROM alarms")]

    def view(self):
        handler = Handler(self.manager)
        self.assertTrue(W.handle(handler, "GET", "/api/scte35/watch", {}))
        return handler.body

    def test_off_by_default(self):
        W.SqliteWatch(self.manager).run_once(T)
        self.assertEqual(self.view(), {"v": 1, "channels": []})

    def test_the_view_of_the_fixture(self):
        self.set("ch-1", ALL)
        self.set("ch-2", {"no_marker_h": 6, "no_return_s": None, "overrun_s": None})
        W.SqliteWatch(self.manager).run_once(T)
        self.event(T + 100, "ch-1", marker(duration=120.0))
        for now in (T + 105, T + 260):
            W.SqliteWatch(self.manager).run_once(now)
        self.assertEqual(self.view(), FIXTURE["response"])

    def test_one_alarm_across_restarts_then_switched_off(self):
        self.set("ch-1", ALL)
        W.SqliteWatch(self.manager).run_once(T)
        self.event(T + 1, "ch-1", marker())
        for now in (T + 5, T + 700, T + 705, T + 710):
            W.SqliteWatch(self.manager).run_once(now)          # a new object each time, as after a restart
        self.assertEqual(self.alarms(), [{"stream_id": "ch-1", "priority": 2, "code": W.NO_RETURN,
                                          "message": "The advertisement break has not returned after 600 s"}])
        self.set("ch-1", None)
        W.SqliteWatch(self.manager).run_once(T + 715)
        self.assertEqual(self.view()["channels"], [])

    def test_a_disabled_channel_is_not_watched(self):
        self.set("ch-1", ALL)
        self.manager.disabled.add("ch-1")
        W.SqliteWatch(self.manager).run_once(T)
        self.assertEqual(self.view()["channels"], [])

    def test_other_paths_are_not_taken(self):
        self.assertFalse(W.handle(Handler(self.manager), "GET", "/api/scte35", {}))
        self.assertFalse(W.handle(Handler(self.manager), "POST", "/api/scte35/watch", {}))


if __name__ == "__main__":
    unittest.main()
