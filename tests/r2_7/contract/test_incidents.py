import json
import unittest

from streamscope import incidents

from .scenario import FIXTURES, T, build, item


def channels(*items):
    return incidents.channels_from_status(items)


def apply(store, changed):
    """A minimal store: give new incidents a number, keep the latest version of each."""
    for incident in changed:
        if incident["id"] is None:
            incident["id"] = len(store) + 1
        store[incident["id"]] = incident


class Writer:
    def __init__(self, links=None):
        self.store, self.pending, self.links = {}, {}, links or {}

    def look(self, now, *items):
        opened = [i for i in self.store.values() if i["state"] == "open"]
        changed, self.pending = incidents.step(opened, channels(*items), self.links, now, self.pending)
        apply(self.store, changed)
        return changed

    def members(self):
        return [sorted(m["id"] for m in i["channels"]) for i in self.store.values()]


def down(cid, since, **extra):
    return item(cid, "down", since, ["NO_SIGNAL"], **extra)


class OpenTest(unittest.TestCase):
    def test_down_opens_at_once_degraded_after_60_s(self):
        writer = Writer()
        writer.look(T, item("ch-1", "degraded", T, ["ERRORED"]), item("ch-2", "ok", None))
        writer.look(T + 59, item("ch-1", "degraded", T, ["ERRORED"]))
        self.assertEqual(writer.store, {})
        writer.look(T + 60, item("ch-1", "degraded", T, ["ERRORED"]))
        self.assertEqual((writer.store[1]["severity"], writer.store[1]["started"]), ("degraded", T))
        writer.look(T + 70, down("ch-1", T + 61))
        self.assertEqual((len(writer.store), writer.store[1]["severity"]), (1, "down"))

    def test_a_degraded_channel_whose_since_moves_still_counts_from_the_first_look(self):
        writer = Writer()
        writer.look(T, item("ch-1", "degraded", T, ["ERRORED"]))
        writer.look(T + 30, item("ch-1", "degraded", T + 29, ["PARTIAL"]))
        writer.look(T + 60, item("ch-1", "degraded", T + 29, ["PARTIAL"]))
        self.assertEqual(writer.store[1]["started"], T)

    def test_a_short_degradation_is_forgotten(self):
        writer = Writer()
        writer.look(T, item("ch-1", "degraded", T, ["ERRORED"]))
        writer.look(T + 30, item("ch-1", "ok", None))
        self.assertEqual(writer.pending, {})

    def test_planned_maintenance_and_switched_off_open_nothing(self):
        planned = down("ch-1", T)
        planned["channel"]["planned"] = {"name": "work", "until": T + 100}
        writer = Writer()
        writer.look(T + 10, planned, down("ch-2", T, status="disabled"), item("ch-3", "not_monitored", None))
        self.assertEqual(writer.store, {})


class GroupTest(unittest.TestCase):
    def test_eight_channels_of_one_interface_are_one_incident(self):
        writer = Writer()
        writer.look(T + 12, *[down(f"ch-{n}", T + n) for n in range(1, 9)])
        self.assertEqual(len(writer.store), 1)
        self.assertEqual(len(writer.store[1]["channels"]), 8)
        self.assertEqual(writer.store[1]["related"], ["interface"])

    def test_the_window_is_60_s_from_the_start(self):
        writer = Writer()
        writer.look(T + 10, down("ch-1", T))
        writer.look(T + 70, down("ch-1", T), down("ch-2", T + 60), down("ch-3", T + 61))
        self.assertEqual(writer.members(), [["ch-1", "ch-2"], ["ch-3"]])

    def test_a_degraded_channel_joins_by_when_its_fault_began(self):
        writer = Writer()
        writer.look(T + 10, down("ch-1", T))
        writer.look(T + 80, down("ch-1", T), item("ch-2", "degraded", T + 5, ["ERRORED"]))
        self.assertEqual(writer.members(), [["ch-1", "ch-2"]])

    def test_unrelated_channels_stay_apart(self):
        writer = Writer()
        writer.look(T + 10, down("ch-1", T), down("ch-2", T, interface="eth2"),
                    down("ch-3", T, interface="", url="srt://192.0.2.1:9000"), down("ch-4", T, interface="", url="srt://192.0.2.2:9000"))
        self.assertEqual(len(writer.store), 4)

    def test_sender_and_link_relate(self):
        srt = {"interface": "", "url": "srt://192.0.2.1:9000"}
        writer = Writer({"ch-3": [{"stream_id": "ch-4", "relation": "backup"}]})
        writer.look(T + 10, down("ch-1", T, **srt), down("ch-2", T, **{**srt, "url": "srt://192.0.2.1:9001"}),
                    down("ch-3", T, interface="a"), down("ch-4", T, interface="b"))
        self.assertEqual(writer.members(), [["ch-1", "ch-2"], ["ch-3", "ch-4"]])
        self.assertEqual([i["related"] for i in writer.store.values()], [["sender"], ["linked"]])

    def test_sender_and_interface_of_an_address(self):
        for url, mode, sender, interface in (
                ("udp://239.1.1.1:5000", "caller", "", "default"), ("udp://192.0.2.7@232.1.1.1:5000", "caller", "192.0.2.7", "default"),
                ("rtp://239.1.1.1:5000?sources=192.0.2.8,192.0.2.9", "caller", "192.0.2.8", "default"),
                ("srt://example.org:9000", "caller", "example.org", ""), ("srt://0.0.0.0:9000", "listener", "", ""),
                ("rist://@:9000", "caller", "", ""), ("udp://[bad", "caller", "", "default")):
            self.assertEqual((incidents.sender_of(url, mode), incidents.interface_of(url, "")), (sender, interface), url)


class CloseTest(unittest.TestCase):
    def test_closes_after_5_min_ok_and_flapping_stays_one(self):
        writer = Writer()
        ok = item("ch-1", "ok", None)
        writer.look(T + 10, down("ch-1", T))
        writer.look(T + 100, ok)
        writer.look(T + 399, down("ch-1", T + 389))
        writer.look(T + 450, ok)
        writer.look(T + 749, ok)
        self.assertEqual(writer.store[1]["state"], "open")
        writer.look(T + 750, ok)
        self.assertEqual((len(writer.store), writer.store[1]["state"], writer.store[1]["closed"]), (1, "closed", T + 750))
        writer.look(T + 800, down("ch-1", T + 790))
        self.assertEqual(len(writer.store), 2)

    def test_no_current_data_is_not_ok_but_a_removed_channel_does_not_hold_it_open(self):
        writer = Writer()
        writer.look(T + 10, down("ch-1", T), down("ch-2", T))
        writer.look(T + 20, item("ch-1", "ok", None), item("ch-2", "not_monitored", None))
        writer.look(T + 900, item("ch-1", "ok", None), item("ch-2", "not_monitored", None))
        self.assertEqual(writer.store[1]["state"], "open")
        writer.look(T + 901, item("ch-1", "ok", None))
        writer.look(T + 1201, item("ch-1", "ok", None))
        self.assertEqual(writer.store[1]["state"], "closed")

    def test_nothing_changes_nothing_is_written_and_a_restart_makes_no_duplicate(self):
        writer = Writer()
        writer.look(T + 10, down("ch-1", T))
        self.assertEqual(writer.look(T + 15, down("ch-1", T)), [])
        restarted = Writer()
        restarted.store = json.loads(json.dumps(writer.store), object_hook=lambda d: d)
        restarted.store = {int(k): v for k, v in restarted.store.items()}
        self.assertEqual(restarted.look(T + 30, down("ch-1", T)), [])
        self.assertEqual(len(restarted.store), 1)


class ActionTest(unittest.TestCase):
    def setUp(self):
        writer = Writer()
        writer.look(T + 10, down("ch-1", T))
        self.incident = writer.store[1]

    def test_own_and_note(self):
        owned = incidents.own(self.incident, {"name": " Alex "}, T + 20)
        self.assertEqual((owned["owner"], owned["revision"]), ({"name": "Alex", "at": T + 20}, 2))
        self.assertIsNone(self.incident["owner"])
        self.assertIsNone(incidents.own(owned, {"name": ""}, T + 30)["owner"])
        self.assertEqual(incidents.add_note(owned, {"text": "a\r\nb"}, T)["notes"], [{"id": 1, "at": T, "name": "", "text": "a\nb"}])

    def test_refusals(self):
        for body in (None, [], {}, {"name": 1}, {"name": "a\nb"}, {"name": "x" * 61}, {"name": "a", "more": 1}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                incidents.own(self.incident, body, T)
        for body in ({}, {"text": " "}, {"text": "x" * 2001}, {"text": "a\x00"}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                incidents.add_note(self.incident, body, T)
        closed = {**self.incident, "state": "closed"}
        with self.assertRaises(incidents.Closed):
            incidents.own(closed, {"name": "a"}, T)
        self.assertEqual(len(incidents.add_note(closed, {"text": "cause found"}, T)["notes"]), 1)

    def test_list_query(self):
        self.assertEqual(incidents.list_query({}), ("open", 50))
        self.assertEqual(incidents.list_query({"state": "all", "limit": "900"}), ("all", 200))
        for query in ({"state": "x"}, {"limit": "0"}, {"limit": "a"}):
            with self.assertRaises(ValueError):
                incidents.list_query(query)


class MessageTest(unittest.TestCase):
    def setUp(self):
        self.writer = Writer()
        self.writer.look(T + 10, down("ch-1", T))
        self.incident = self.writer.store[1]

    def test_one_opened_then_updates_at_most_every_30_s_then_cleared(self):
        self.assertEqual(incidents.message(self.incident, None, T + 14), (None, None))
        first, sent = incidents.message(self.incident, None, T + 15)
        self.assertEqual(first["event"], "opened")
        self.assertIsNone(incidents.message(self.incident, sent, T + 500)[0])
        self.writer.look(T + 30, down("ch-1", T), down("ch-2", T + 20))
        both = self.writer.store[1]
        self.assertIsNone(incidents.message(both, sent, T + 44)[0])
        updated, sent = incidents.message(both, sent, T + 45)
        self.assertEqual((updated["event"], updated["id"]), ("updated", "incident-1-2"))
        closed = {**both, "state": "closed", "closed": T + 400}
        cleared, sent = incidents.message(closed, sent, T + 46)
        self.assertEqual(cleared["event"], "cleared")
        self.assertIsNone(incidents.message(closed, sent, T + 500)[0])

    def test_muted_and_filtered(self):
        self.assertEqual(incidents.message(self.incident, None, T + 60, silent={"ch-1"}), (None, None))
        self.assertEqual(incidents.message(self.incident, None, T + 60, only={"ch-9"}), (None, None))
        closed = {**self.incident, "state": "closed", "closed": T + 400}
        self.assertEqual(incidents.message(closed, None, T + 500), (None, None))
        sent = incidents.message(self.incident, None, T + 60)[1]
        payload, sent = incidents.message(closed, sent, T + 500, silent={"ch-1"})
        self.assertIsNone(payload)
        self.assertTrue(sent["done"])


class LinkTest(unittest.TestCase):
    def test_verdicts(self):
        states = lambda a, b: {"a": {"name": "A", "state": a}, "b": {"name": "B", "state": b}}
        for relation, a, b, verdict in (
                ("backup", "down", "ok", "main_bad"), ("backup", "ok", "degraded", "backup_bad"), ("backup", "down", "down", "both_bad"),
                ("backup", "ok", "ok", "both_ok"), ("backup", "ok", "not_monitored", "unknown"),
                ("downstream", "down", "down", "fault_at_or_before"), ("downstream", "ok", "down", "fault_between"),
                ("downstream", "down", "ok", "only_earlier_bad")):
            found = incidents.compare_links({"a": [{"stream_id": "b", "relation": relation}]}, states(a, b))
            self.assertEqual([f["verdict"] for f in found], [verdict], (relation, a, b))
        self.assertEqual(incidents.compare_links({"a": [{"stream_id": "z", "relation": "backup"}]}, states("ok", "ok")), [])


class FixtureTest(unittest.TestCase):
    def test_examples_are_what_the_module_returns(self):
        for name, body in build().items():
            self.assertEqual(json.loads((FIXTURES / f"{name}.json").read_text()), json.loads(json.dumps(body)), name)
