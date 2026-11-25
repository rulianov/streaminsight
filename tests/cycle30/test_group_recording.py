"""Cycle 30 WP1: group recording in StreamWorker, the MonitorManager coordinator, ProcessWorker events and the HTTP routes.

Most tests drive real StreamWorker objects in process (a feeder thread plays the receive loop with one shared stamp per tick, so
the start and stop cuts can be compared packet for packet); one class runs real receiver processes over UDP.
"""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import app, capturegroup
from streamscope.monitor import MonitorManager, StreamConfig, StreamWorker, capture_stamp
from streamscope.receiver import ProcessWorker
from streamscope.store import Store

LEGACY_RECORDING_KEYS = {
    "path", "name", "started", "elapsed_s", "duration_s", "bytes", "remaining_s", "analyze", "kind", "trigger_reason"}


def wait_until(predicate, timeout=12.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition did not become true before timeout")


def packet(seq: int) -> bytes:
    return b"\x47" + seq.to_bytes(4, "big") + bytes(183)


def seqs(path) -> list[int]:
    data = Path(path).read_bytes()
    return [int.from_bytes(data[i + 1:i + 5], "big") for i in range(0, len(data), 188)]


def bare_worker(directory, stream_id="t", capture_seconds=60) -> StreamWorker:
    worker = StreamWorker(
        StreamConfig(id=stream_id, name=stream_id.upper(), url="udp://127.0.0.1:1", capture_seconds=capture_seconds),
        Store(Path(directory) / f"{stream_id}.db"), Path(directory))
    worker.status = "running"
    return worker


def fill(worker, start, count, step=0.1, first_seq=0):
    for i in range(count):
        worker.ring.append((start + i * step, packet(first_seq + i)))


def finish(worker, reason="test"):
    worker._finish_recording(reason)
    worker.last_recorder.done.wait(5)


class EventLog:
    def __init__(self):
        self.events = []

    def emit(self, kind, *args):
        self.events.append((kind, args[0]))


class WorkerGroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = self.tmp.name
        self.worker = bare_worker(self.dir)
        self.log = EventLog()
        self.worker.store = self.log
        self.group = {"id": "g7f3a9c", "index": 1, "size": 2, "label": "Output", "role": "member", "t0": None,
                      "siblings": ["la", "t"], "labels": ["Source", "Output"], "mode": "manual", "name": "N"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_single_capture_state_and_name_are_unchanged(self):
        state = self.worker.start_recording(None, False, False)
        self.assertEqual(set(state), LEGACY_RECORDING_KEYS)
        self.assertRegex(state["name"], r"^t-\d{8}-\d{6}[+-]\d{4}-rec-manual\.ts$")
        self.assertNotIn("group", state)
        finish(self.worker)
        self.assertEqual(set(self.worker.last_recording), LEGACY_RECORDING_KEYS - {
            "elapsed_s", "remaining_s", "analyze"} | {"ended", "reason", "analysis_id", "pre_roll_bytes"})
        self.assertEqual(self.log.events, [])

    def test_time_cut_starts_at_t0(self):
        t0 = time.time() - 3
        fill(self.worker, t0 - 2, 50)  # stamps t0-2 ... t0+2.9, seq 0..49
        state = self.worker.start_recording(None, False, False, start_at=t0, name_suffix="-g7f3a9c", group=self.group)
        self.assertEqual(state["started"], t0)
        self.assertEqual(state["name"], f"t-{capture_stamp(t0)}-rec-manual-g7f3a9c.ts")
        self.assertEqual(state["group"]["t0"], t0)
        finish(self.worker)
        written = seqs(self.worker.last_recording["path"])
        self.assertEqual(written[0], 20)  # the first packet stamped at or after t0
        self.assertEqual(written[-1], 49)
        measured = self.worker.last_recording["measured"]
        self.assertAlmostEqual(measured["first_packet_at"], t0, delta=0.001)
        self.assertLess(measured["start_skew_ms"], 1.0)

    def test_prepend_cuts_pre_roll_from_t0(self):
        t0 = time.time() - 3
        fill(self.worker, t0 - 5, 80)
        self.worker.start_recording(None, True, False, pre_s=2.0, start_at=t0, group=self.group)
        finish(self.worker)
        written = seqs(self.worker.last_recording["path"])
        self.assertEqual(written[0], 30)  # stamp t0 - 2.0
        self.assertEqual(self.worker.last_recording["measured"]["pre_roll_s"], 2.0)

    def test_fixed_duration_ends_at_t0_plus_d(self):
        t0 = time.time() - 0.5
        self.worker.start_recording(2.0, False, False, start_at=t0, group=self.group)
        for i in range(30):  # stamps t0 .. t0 + 2.9
            stamp = t0 + i * 0.1
            self.worker._record(packet(i), stamp)
        self.assertEqual(self.worker.recording["bytes"], 188 * 20)  # nothing at or after t0 + 2 is written
        finish(self.worker, "duration reached")
        self.assertEqual(seqs(self.worker.last_recording["path"]), list(range(20)))
        kinds = [k for k, _ in self.log.events]
        self.assertEqual(kinds, ["group_ended"])
        self.assertFalse(self.log.events[0][1]["early"])
        self.assertEqual(self.log.events[0][1]["group"]["id"], "g7f3a9c")

    def test_stop_cut_in_the_future(self):
        t0 = time.time() - 1
        self.worker.start_recording(None, False, False, start_at=t0, group=self.group)
        t1 = time.time() + 0.4
        result = {}
        thread = threading.Thread(target=lambda: result.update(self.worker.stop_recording(stop_at=t1, reason="stopped manually")))
        thread.start()
        deadline = time.time() + 5
        seq = 0
        while thread.is_alive() and time.time() < deadline:  # play the receive loop
            now = time.time()
            if self.worker.recording:
                self.worker._record(packet(seq), now)
                self.worker._check_recording()
            seq += 1
            time.sleep(0.01)
        thread.join(2)
        self.assertEqual(result["reason"], "stopped manually")
        self.assertGreaterEqual(result["ended"], t1)
        self.assertEqual(self.worker.last_recording["measured"]["stop_late_ms"], 0)
        self.assertLess(self.worker.last_recording["measured"]["t_end"], t1)  # the last packet is before the cut
        self.assertGreater(len(seqs(result["path"])), 10)

    def test_stop_cut_already_passed_is_recorded(self):
        self.worker.start_recording(None, False, False, start_at=time.time() - 1, group=self.group)
        thread = threading.Thread(target=lambda: self.worker.stop_recording(stop_at=time.time() - 0.2, reason="stopped manually"))
        thread.start()
        wait_until(lambda: self.worker.recording is None or not self.worker._check_recording())
        thread.join(5)
        self.assertGreaterEqual(self.worker.last_recording["measured"]["stop_late_ms"], 150)

    def test_early_end_flag(self):
        self.worker.start_recording(None, False, False, start_at=time.time(), group=self.group)
        finish(self.worker, "disk too slow")
        self.assertTrue(self.log.events[0][1]["early"])
        self.assertEqual(self.log.events[0][1]["measured"]["end_reason"], "disk too slow")

    def test_snapshot_window(self):
        now = time.time()
        fill(self.worker, now - 6, 60)  # stamps now-6 ... now-0.1
        path = self.worker.capture(since=now - 3, until=now - 1, name_suffix="-g7f3a9c")
        self.assertEqual(path.name, f"t-{capture_stamp(now - 1)}-buffer-g7f3a9c.ts")
        written = seqs(path)
        self.assertEqual((written[0], written[-1]), (30, 50))
        self.assertEqual(len(seqs(self.worker.capture("plain.ts"))), 60)  # no window: the whole ring, as before

    def test_trigger_leader_and_follower(self):
        leader = {**self.group, "index": 0, "role": "leader", "siblings": ["t", "f"]}
        self.worker.arm_trigger({"scte35": True, "pre_s": 2, "post_s": 1, "group": leader})
        self.assertEqual(self.worker.trigger_state()["group"]["role"], "leader")
        fill(self.worker, time.time() - 5, 50)
        self.worker._maybe_trigger("scte35", "splice_insert")
        recording = self.worker.recording_state()
        self.assertRegex(recording["name"], r"-trigger-SCTE-35-splice-insert-g7f3a9c\.ts$")
        fired = [e for k, e in self.log.events if k == "group_fired"][0]
        self.assertEqual((fired["reason"], fired["pre_s"], fired["post_s"], fired["by"]), ("SCTE-35 splice_insert", 2, 1, 0))

        other = bare_worker(self.dir, "f")
        other.store = EventLog()
        with self.assertRaises(ValueError):  # a leader needs a condition
            other.arm_trigger({"pre_s": 2, "post_s": 1, "group": leader})
        follower = {**self.group, "role": "follower", "siblings": ["t", "f"]}
        other.arm_trigger({"pre_s": 2, "post_s": 1, "group": follower})
        fill(other, time.time() - 5, 50)
        T = fired["t"]
        state = other.group_fire(T, fired["reason"], 2.0, 1.0)
        self.assertEqual(state["name"], recording["name"].replace("t-", "f-", 1))
        self.assertIsNone(other.trigger_state())  # not rearmed
        finish(other)
        stamps = [stamp for stamp, _ in other.ring if T - 2.0 <= stamp]
        self.assertEqual(len(seqs(other.last_recording["path"])), len(stamps))

    def test_busy_follower_keeps_its_window(self):
        follower = {**self.group, "role": "follower"}
        self.worker.arm_trigger({"pre_s": 1, "post_s": 1, "group": follower})
        self.worker.start_recording(None, False, False)
        self.assertIsNone(self.worker.group_fire(time.time(), "alarm X", 1.0, 1.0))
        self.assertIn("missed fire at", self.worker.trigger_state()["last_error"])
        self.assertIn("already recording", self.worker.trigger_state()["last_error"])

    def test_group_fire_needs_an_armed_trigger(self):
        with self.assertRaisesRegex(ValueError, "no trigger is armed"):
            self.worker.group_fire(time.time(), "x", 1.0, 1.0)

    def test_single_trigger_is_unchanged(self):
        self.worker.arm_trigger({"scte35": True, "pre_s": 1, "post_s": 1})
        self.assertNotIn("group", self.worker.trigger_state())
        self.worker._maybe_trigger("scte35", "x")
        self.assertRegex(self.worker.recording_state()["name"], r"-trigger-SCTE-35-x\.ts$")
        self.assertEqual(self.log.events, [])
        with self.assertRaisesRegex(ValueError, "choose at least one trigger condition"):
            bare_worker(self.dir, "z").arm_trigger({"pre_s": 1, "post_s": 1})

    def test_heartbeat_info(self):
        self.assertIsNone(self.worker.group_heartbeat_info())
        self.worker.start_recording(None, False, False, start_at=time.time(), group=self.group)
        beat = self.worker.group_heartbeat_info()
        self.assertEqual((beat["stream_id"], beat["state"], beat["group"]["id"]), ("t", "recording", "g7f3a9c"))


class Direct:
    """A ProcessWorker-shaped adapter over an in-process StreamWorker."""

    def __init__(self, worker, manager):
        self.worker, self.manager = worker, manager
        self.trigger_meta = None
        self.on_group_event = None
        self.lock = threading.RLock()
        self.config = worker.config
        self.telemetry_error = ""
        self.process = ProcessWorker(worker.config, manager.store, worker.capture_dir, {}, None)
        self.process.on_group_event = lambda kind, info: manager._group_event(worker.config.id, kind, info)
        self.process.trigger_meta = None
        worker.store = self  # StreamWorker group events arrive here like telemetry events do in the receiver child

    def emit(self, kind, *args):
        self.process._event(kind, args, {})

    def is_alive(self):
        return True

    def capture_in_use(self, path):
        return self.worker.capture_in_use(path)

    def stop(self):
        pass

    def join(self, timeout=None):
        pass

    @property
    def recording(self):
        return self.worker.recording_state()

    @property
    def trigger(self):
        return self.worker.trigger_state()

    def state(self):
        return {"status": "running", "metrics": {"bitrate_bps": 1_000_000}, "recording": self.recording,
                "trigger": self.trigger, "last_recording": self.worker.last_recording}

    def start_recording(self, *a, **k):
        return self.worker.start_recording(*a, **k)

    def stop_recording(self, **k):
        return self.worker.stop_recording(**k)

    def capture(self, **k):
        return self.worker.capture(**k)

    def arm_trigger(self, spec):
        self.process.trigger_meta = self.trigger_meta
        return self.worker.arm_trigger(spec)

    def disarm_trigger(self):
        return self.worker.disarm_trigger()

    def group_fire(self, *a, **k):
        result = self.worker.group_fire(*a, **k)
        if result:
            self.process._describe_trigger_recording(self.worker.recording_state())
        return result


class Feeder(threading.Thread):
    """Plays the receive loop of several workers with one stamp per tick."""

    def __init__(self, workers):
        super().__init__(daemon=True)
        self.workers, self.stop_event, self.seq = workers, threading.Event(), 0

    def run(self):
        while not self.stop_event.is_set():
            now, raw = time.time(), packet(self.seq)
            self.seq += 1
            for worker in self.workers:
                with worker.lock:
                    worker.ring.append((now, raw))
                    while worker.ring and worker.ring[0][0] < now - 30:
                        worker.ring.popleft()
                if worker.recording:
                    worker._record(raw, now)
                    worker._check_recording()
            time.sleep(0.01)


class ManagerGroupBase(unittest.TestCase):
    ids = ("la", "out")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        streams = [{"id": i, "name": i.upper(), "url": f"udp://127.0.0.1:{9000 + n}", "capture_seconds": 30}
                   for n, i in enumerate(self.ids)]
        (root / "config.json").write_text(json.dumps({
            "capture_dir": str(root / "captures"), "database": str(root / "t.db"), "streams": streams}))
        self.manager = MonitorManager(root / "config.json")
        self.workers = {}
        self.directs = {}
        for item in streams:
            worker = bare_worker(self.manager.capture_dir, item["id"], 30)
            self.workers[item["id"]] = worker
            self.directs[item["id"]] = self.manager.workers[item["id"]] = Direct(worker, self.manager)
        self.feeder = Feeder(list(self.workers.values()))
        self.feeder.start()
        time.sleep(0.15)

    def tearDown(self):
        self.feeder.stop_event.set()
        self.feeder.join(2)
        self.manager.store.db.close()
        self.tmp.cleanup()

    def meta(self, path):
        return self.manager.store.capture_meta()[str(Path(path).resolve())]


class CoordinatorTests(ManagerGroupBase):
    def request(self, **extra):
        return {"stream_id": "la", "mode": "record", "analyze": False, "label": "Source",
                "companions": [{"stream_id": "out", "label": "Output"}],
                "meta": {"title": "NHL feed", "reference": "INC-1", "description": "swap"}, **extra}

    def test_manual_group_start_and_stop_together(self):
        started = self.manager.start_capture_group(self.request())
        self.assertTrue(capturegroup.valid_group_id(started["group"]["id"]))
        self.assertTrue(LEGACY_RECORDING_KEYS <= set(started))  # the main member's recording state, as before
        members = started["group"]["members"]
        self.assertEqual([m["state"] for m in members], ["recording", "recording"])
        self.assertEqual([m["label"] for m in members], ["Source", "Output"])
        gid = started["group"]["id"]
        self.assertTrue(members[0]["name"].endswith(f"-rec-manual-{gid}.ts"))
        self.assertEqual(members[1]["name"], members[0]["name"].replace("la-", "out-", 1))
        time.sleep(0.4)
        stopped = self.manager.stop_capture_group(gid)
        rows = stopped["group"]["members"]
        self.assertEqual([r["state"] for r in rows], ["stopped", "stopped"])
        self.assertEqual([r["reason"] for r in rows], ["stopped manually"] * 2)
        paths = [self.manager.capture_dir / r["name"] for r in rows]
        first, second = (seqs(p) for p in paths)
        self.assertEqual(first[0], second[0])  # same start packet
        self.assertEqual(first[-1], second[-1])  # same stop packet
        self.assertGreater(len(first), 20)
        self.assertEqual(self.manager.groups, {})
        # meta: composed titles, shared reference/description, origin with the members listed by file name
        info = self.meta(paths[1])
        self.assertEqual((info["title"], info["reference"], info["description"]), ("NHL feed · Output", "INC-1", "swap"))
        self.assertIn(f'group "NHL feed" 2 of 2', info["source"])
        origin = info["origin"]
        self.assertEqual((origin["kind"], origin["group"]["id"], origin["group"]["index"]), ("capture", gid, 1))
        self.assertEqual([m["name"] for m in origin["group"]["members"]], [r["name"] for r in rows])
        self.assertEqual(origin["group"]["end_reason"], "stopped manually")
        self.assertLess(origin["group"]["start_skew_ms"], 50)
        self.assertGreater(origin["group"]["t_end"], origin["group"]["t0"])
        self.assertEqual(self.meta(paths[0])["origin"]["group"]["label"], "Source")
        # one capture stamp for every member
        self.assertEqual(rows[0]["name"].split("-rec")[0].split("-", 1)[1], rows[1]["name"].split("-rec")[0].split("-", 1)[1])

    def test_fixed_duration_group_ends_on_the_same_packet(self):
        started = self.manager.start_capture_group(self.request(duration_s=1))
        self.assertEqual(started["duration_s"], 1.0)
        names = [m["name"] for m in started["group"]["members"]]
        self.assertTrue(all("-rec-1s-" in n for n in names))
        wait_until(lambda: not self.manager.groups, 8)
        first, second = (seqs(self.manager.capture_dir / n) for n in names)
        self.assertEqual((first[0], first[-1]), (second[0], second[-1]))
        self.assertAlmostEqual(len(first) * 0.01, 1.0, delta=0.35)
        self.assertEqual(self.meta(self.manager.capture_dir / names[0])["origin"]["group"]["end_reason"], "duration reached")

    def test_prepend_buffer_uses_min_ring(self):
        started = self.manager.start_capture_group(self.request(include_buffer=True))
        time.sleep(0.5)
        self.manager.stop_capture_group(started["group"]["id"])
        names = [m["name"] for m in started["group"]["members"]]
        first, second = (seqs(self.manager.capture_dir / n) for n in names)
        self.assertEqual(first[0], second[0])
        self.assertGreater(len(first), 50)  # the ring held about 0.15 s plus the recording

    def test_request_errors_use_the_documented_texts(self):
        with self.assertRaisesRegex(ValueError, "^each input can be in the group once$"):
            self.manager.start_capture_group(self.request(companions=[{"stream_id": "la"}]))
        with self.assertRaisesRegex(ValueError, "^ghost: unknown input$"):
            self.manager.start_capture_group(self.request(companions=[{"stream_id": "ghost"}]))
        self.workers["out"].start_recording(None, False, False)
        with self.assertRaisesRegex(ValueError, "^OUT is already recording; stop it first$"):
            self.manager.start_capture_group(self.request())
        self.assertEqual(self.manager.groups, {})
        self.assertIsNone(self.workers["la"].recording)  # nothing was started

    def test_partial_start_is_rolled_back(self):
        def refuse(*args, **kwargs):
            raise ValueError("not enough free disk space in the capture directory")

        self.workers["out"].start_recording = refuse
        with self.assertRaises(ValueError) as caught:
            self.manager.start_capture_group(self.request())
        self.assertEqual(str(caught.exception),
                         "OUT: not enough free disk space in the capture directory; nothing was recorded")
        wait_until(lambda: self.workers["la"].recording is None)
        self.assertEqual(self.manager.groups, {})
        self.assertEqual(list(self.manager.capture_dir.glob("*-g*.ts")), [])  # the sub-second file is deleted

    def test_early_end_stops_all_by_default(self):
        started = self.manager.start_capture_group(self.request())
        time.sleep(0.2)
        self.workers["out"].recording["recorder"].error = "disk too slow"
        wait_until(lambda: self.workers["la"].recording is None and self.workers["out"].recording is None)
        self.assertEqual(self.workers["out"].last_recording["reason"], "write error: disk too slow")
        self.assertEqual(self.workers["la"].last_recording["reason"],
                         'companion "Output" stopped: write error: disk too slow')
        wait_until(lambda: not self.manager.groups)
        self.assertEqual(started["group"]["on_member_stop"], "stop_all")

    def test_continue_policy_keeps_the_others(self):
        self.manager.start_capture_group(self.request(group={"on_member_stop": "continue"}))
        time.sleep(0.2)
        self.workers["out"].recording["recorder"].error = "disk too slow"
        wait_until(lambda: self.workers["out"].recording is None)
        time.sleep(1.0)
        self.assertIsNotNone(self.workers["la"].recording)
        (gid,) = self.manager.groups
        self.assertIsNotNone(self.manager.groups[gid]["members"]["out"]["ended"])
        self.manager.stop_capture_group(gid)

    def test_old_api_stop_of_one_member_does_not_cascade(self):
        self.manager.start_capture_group(self.request())
        time.sleep(0.2)
        self.manager.stop_recording("out")
        time.sleep(1.0)
        self.assertIsNotNone(self.workers["la"].recording)
        self.assertEqual(self.workers["out"].last_recording["reason"], "stopped manually")
        (gid,) = self.manager.groups
        self.manager.stop_capture_group(gid)

    def test_supervisor_detects_a_member_that_vanished(self):
        started = self.manager.start_capture_group(self.request())
        time.sleep(0.2)
        self.workers["out"].recording = None  # a restarted receiver: no recording, no last_recording
        self.workers["out"].last_recording = None
        self.manager.supervise_groups(time.time() + 10)
        wait_until(lambda: self.workers["la"].recording is None)
        self.assertEqual(self.workers["la"].last_recording["reason"],
                         'companion "Output" stopped: receiver restarted')
        self.assertEqual(started["group"]["id"] in self.manager.groups or not self.manager.groups, True)

    def test_unknown_group(self):
        with self.assertRaises(capturegroup.NoSuchGroup) as caught:
            self.manager.stop_capture_group("g000000")
        self.assertEqual(str(caught.exception), "no running group g000000")
        with self.assertRaises(capturegroup.NoSuchGroup):
            self.manager.disarm_group_trigger("g000000")

    def test_buffer_group(self):
        data = {"stream_id": "la", "mode": "buffer", "analyze": False, "companions": [{"stream_id": "out", "label": "Output"}],
                "meta": {"title": "snap"}}
        result = self.manager.capture_group_buffer(data)
        gid = result["group"]["id"]
        rows = result["group"]["members"]
        self.assertEqual(result["path"], rows[0]["path"])
        self.assertIsNone(result["analysis_id"])
        for row in rows:
            self.assertTrue(row["path"].endswith(f"-buffer-{gid}.ts"))
            self.assertGreater(Path(row["path"]).stat().st_size, 0)
        self.assertEqual(self.meta(rows[1]["path"])["title"], "snap · Output")
        self.assertEqual(self.meta(rows[1]["path"])["origin"]["group"]["end_reason"], "snapshot")
        self.assertEqual(self.manager.groups, {})

    def test_trigger_group_fires_every_member_for_one_window(self):
        data = {"stream_id": "la", "scte35": True, "pre_s": 0.1, "post_s": 1, "analyze": False,
                "companions": [{"stream_id": "out", "label": "Output"}], "meta": {"title": "trig"}}
        armed = self.manager.arm_group_trigger(data)
        gid = armed["group"]["id"]
        self.assertEqual([m["role"] for m in armed["group"]["members"]], ["leader", "follower"])
        self.assertEqual(armed["group"]["members"][0]["state"], "armed")
        self.assertEqual(armed["group"]["id"], gid)
        self.workers["la"]._maybe_trigger("scte35", "splice_insert")
        wait_until(lambda: self.workers["la"].recording and self.workers["out"].recording)
        names = [self.workers[i].recording["path"].name for i in ("la", "out")]
        self.assertEqual(names[1], names[0].replace("la-", "out-", 1))
        self.assertTrue(names[0].endswith(f"-trigger-SCTE-35-splice-insert-{gid}.ts"))
        self.assertEqual(self.workers["la"].recording["group"]["t0"], self.workers["out"].recording["group"]["t0"])
        wait_until(lambda: not self.manager.groups, 8)
        first, second = (seqs(self.manager.capture_dir / n) for n in names)
        self.assertEqual(first[0], second[0])
        self.assertEqual(first[-1], second[-1])
        info = self.meta(self.manager.capture_dir / names[1])
        self.assertEqual(info["title"], "trig · Output")
        self.assertEqual(info["origin"]["group"]["trigger_reason"], "SCTE-35 splice_insert")
        self.assertEqual(info["origin"]["group"]["end_reason"], "duration reached")
        self.assertEqual(info["source"], 'Triggered capture (SCTE-35 splice_insert) of input OUT (out), group "trig" 2 of 2')

    def test_trigger_group_disarm(self):
        data = {"stream_id": "la", "packet_loss": True, "companions": [{"stream_id": "out"}], "group": {"watch": "any"}}
        armed = self.manager.arm_group_trigger(data)
        gid = armed["group"]["id"]
        self.assertEqual(armed["group"]["watch"], "any")
        with self.assertRaisesRegex(ValueError, "already has a trigger armed"):
            self.manager.arm_group_trigger(data)
        result = self.manager.disarm_group_trigger(gid)
        self.assertEqual([m["state"] for m in result["group"]["members"]], ["disarmed", "disarmed"])
        self.assertIsNone(self.workers["la"].trigger_state())
        self.assertIsNone(self.workers["out"].trigger_state())
        self.assertEqual(self.manager.groups, {})

    def test_leader_end_disarms_followers(self):
        data = {"stream_id": "la", "scte35": True, "pre_s": 0.1, "post_s": 1, "analyze": False,
                "companions": [{"stream_id": "out"}]}
        self.manager.arm_group_trigger(data)
        self.workers["out"].start_recording(None, False, False)  # busy follower: misses the fire
        self.workers["la"]._maybe_trigger("scte35", "x")
        wait_until(lambda: "missed fire" in (self.workers["out"].trigger_state() or {}).get("last_error", ""))
        self.workers["out"].stop_recording()
        wait_until(lambda: self.workers["la"].recording is None, 6)
        wait_until(lambda: self.workers["out"].trigger_state() is None, 6)  # the leader ended: followers are disarmed
        wait_until(lambda: not self.manager.groups)

    def test_capabilities(self):
        self.assertEqual(self.manager.capture_capabilities()["max_members"], 4)
        self.manager.settings["capture_group_max_members"] = 3
        self.assertEqual(self.manager.capture_capabilities()["max_members"], 3)


class ReceiverEventTests(unittest.TestCase):
    def test_group_ended_writes_origin_and_notifies(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = Store(Path(tmp) / "s.db")
            seen = []
            worker = ProcessWorker(StreamConfig(id="la", name="LA", url="udp://127.0.0.1:1"), store, Path(tmp), {}, None)
            worker.on_group_event = lambda kind, info: seen.append((kind, info.get("reason")))
            path = Path(tmp) / "la-20261125-101500-0500-rec-manual-g7f3a9c.ts"
            path.write_bytes(b"\x47" + bytes(187))
            group = {"id": "g7f3a9c", "index": 0, "size": 2, "label": "Source", "siblings": ["la", "out"],
                     "labels": ["Source", "Output"], "mode": "manual", "name": "N", "t0": 5.0}
            info = {"stream_id": "la", "group": group, "name": path.name, "path": str(path), "reason": "stopped manually",
                    "early": False, "measured": {"t_end": 9.0, "end_reason": "stopped manually"}}
            worker._event("group_ended", (info,), {})
            worker._event("group_heartbeat", ({"group": group, "stream_id": "la"},), {})
            origin = store.capture_meta()[str(path.resolve())]["origin"]
            self.assertEqual(origin["group"]["t_end"], 9.0)
            self.assertEqual(origin["group"]["members"][1]["name"], path.name.replace("la-", "out-", 1))
            self.assertEqual(seen, [("group_ended", "stopped manually"), ("group_heartbeat", None)])
            store.db.close()

    def test_single_capture_origin_stays_empty(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = Store(Path(tmp) / "s.db")
            store.set_capture_meta("/x/a.ts", "t", "r", "d", "s")
            self.assertEqual(store.capture_meta()["/x/a.ts"]["origin"], {})
            store.db.close()


class HttpGroupTests(ManagerGroupBase):
    def setUp(self):
        super().setUp()
        self.saved = getattr(app.ApiHandler, "manager", None)
        app.ApiHandler.manager = self.manager
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.GroupApiHandler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        app.ApiHandler.manager = self.saved
        super().tearDown()

    def call(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def test_capabilities_route(self):
        status, body = self.call("GET", "/api/capture/capabilities")
        self.assertEqual((status, body["groups"], body["max_members"], body["ad_hoc_urls"]), (200, True, 4, False))

    def test_group_record_stop_by_group_id(self):
        status, body = self.call("POST", "/api/capture", {
            "stream_id": "la", "mode": "record", "analyze": False, "companions": [{"stream_id": "out", "label": "Output"}]})
        self.assertEqual(status, 202)
        gid = body["group"]["id"]
        self.assertEqual(len(body["group"]["members"]), 2)
        time.sleep(0.3)
        status, body = self.call("POST", "/api/capture/stop", {"group_id": gid})
        self.assertEqual(status, 200)
        self.assertEqual([m["state"] for m in body["group"]["members"]], ["stopped", "stopped"])
        self.assertEqual(body["reason"], "stopped manually")  # the main member's last_recording
        self.assertEqual(self.call("POST", "/api/capture/stop", {"group_id": gid})[0], 404)

    def test_error_statuses_and_texts(self):
        status, body = self.call("POST", "/api/capture/stop", {"group_id": "g000000"})
        self.assertEqual((status, body), (404, {"error": "no running group g000000"}))
        status, body = self.call("POST", "/api/capture", {
            "stream_id": "la", "mode": "record", "companions": [{"stream_id": "la"}]})
        self.assertEqual((status, body), (400, {"error": "each input can be in the group once"}))
        status, body = self.call("POST", "/api/capture", {"stream_id": "la", "mode": "record", "companions": "out"})
        self.assertEqual((status, body), (400, {"error": "companions must be a list"}))
        self.assertEqual(self.call("DELETE", "/api/capture/trigger", {"group_id": "g000000"})[0], 404)
        status, body = self.call("POST", "/api/capture", raw=b"{nope")
        self.assertEqual(status, 400)

    def test_single_capture_paths_are_unchanged(self):
        status, body = self.call("POST", "/api/capture", {"stream_id": "la", "mode": "record", "analyze": False,
                                                          "companions": [], "meta": {"title": "solo"}})
        self.assertEqual(status, 202)
        self.assertEqual(set(body), LEGACY_RECORDING_KEYS)
        self.assertNotIn("-g", body["name"])
        self.assertEqual(self.manager.store.capture_meta()[str(Path(body["path"]).resolve())]["origin"], {})
        status, body = self.call("POST", "/api/capture/stop", {"stream_id": "la"})
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "stopped manually")
        status, body = self.call("POST", "/api/capture", {"mode": "record"})
        self.assertEqual((status, body), (400, {"error": "'stream_id'"}))
        status, body = self.call("POST", "/api/capture", {"stream_id": "la", "analyze": False})
        self.assertEqual(status, 201)
        self.assertIsNone(body["analysis_id"])
        self.assertTrue(body["path"].endswith("-buffer.ts"))
        status, body = self.call("POST", "/api/capture/trigger", {"stream_id": "la", "scte35": True})
        self.assertEqual(status, 201)
        self.assertNotIn("group", body)
        status, body = self.call("DELETE", "/api/capture/trigger", {"stream_id": "la"})
        self.assertEqual((status, body), (200, {"trigger": None}))

    def test_group_buffer_and_trigger_routes(self):
        status, body = self.call("POST", "/api/capture", {
            "stream_id": "la", "analyze": False, "companions": [{"stream_id": "out"}]})
        self.assertEqual(status, 201)
        self.assertEqual(len(body["group"]["members"]), 2)
        status, body = self.call("POST", "/api/capture/trigger", {
            "stream_id": "la", "packet_loss": True, "companions": [{"stream_id": "out"}]})
        self.assertEqual(status, 201)
        gid = body["group"]["id"]
        self.assertEqual([m["state"] for m in body["group"]["members"]], ["armed", "armed"])
        status, body = self.call("DELETE", "/api/capture/trigger", {"group_id": gid})
        self.assertEqual((status, body["trigger"]), (200, None))


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def datagram(sequence, pid):
    header = (b"\x80\x21" + (sequence & 65535).to_bytes(2, "big") + ((sequence * 90) & 0xFFFFFFFF).to_bytes(4, "big")
              + pid.to_bytes(4, "big"))
    return header + b"".join(
        bytes([0x47, pid >> 8, pid & 255, 0x10 | ((sequence * 7 + i) & 15)]) + bytes(184) for i in range(7))


class ReceiverProcessGroupTests(unittest.TestCase):
    """Real receiver processes over UDP: the pipe RPC carries the new kwargs and the telemetry pipe carries group events."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        (root / "config.json").write_text(json.dumps({
            "capture_dir": str(root / "captures"), "database": str(root / "t.db"), "streams": []}))
        self.manager = MonitorManager(root / "config.json")
        self.stop = threading.Event()
        self.ports = []
        for n in range(2):
            port = free_udp_port()
            self.manager.save_stream({"id": f"in{n}", "name": f"In {n}", "url": f"udp://127.0.0.1:{port}", "capture_seconds": 10})
            self.ports.append((port, 256 + n))
        threading.Thread(target=self.send, daemon=True).start()
        for n in range(2):
            wait_until(lambda n=n: self.manager.workers[f"in{n}"].state()["status"] == "running", 20)
            wait_until(lambda n=n: self.manager.workers[f"in{n}"].state()["metrics"].get("rtp_packets", 0) > 300, 20)

    def send(self):
        sequence = 0
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            while not self.stop.is_set():
                for port, pid in self.ports:
                    sender.sendto(datagram(sequence, pid), ("127.0.0.1", port))
                sequence += 1
                self.stop.wait(0.002)

    def tearDown(self):
        self.stop.set()
        self.manager.stop()
        self.manager.store.db.close()
        self.tmp.cleanup()

    def test_group_over_real_receivers_with_cascade(self):
        data = {"stream_id": "in0", "mode": "record", "analyze": False, "label": "Source",
                "companions": [{"stream_id": "in1", "label": "Output"}], "meta": {"title": "real"}}
        started = self.manager.start_capture_group(data)
        gid = started["group"]["id"]
        self.assertEqual([m["state"] for m in started["group"]["members"]], ["recording", "recording"])
        time.sleep(1.5)
        states = [self.manager.workers[i].state() for i in ("in0", "in1")]
        self.assertEqual([s["recording"]["group"]["index"] for s in states], [0, 1])  # status carries the group block
        stopped = self.manager.stop_capture_group(gid)
        rows = stopped["group"]["members"]
        self.assertEqual([r["state"] for r in rows], ["stopped", "stopped"])
        paths = [self.manager.capture_dir / r["name"] for r in rows]
        sizes = [p.stat().st_size for p in paths]
        self.assertTrue(all(s > 188 * 100 for s in sizes), sizes)
        self.assertLess(abs(sizes[0] - sizes[1]) / max(sizes), 0.1)
        wait_until(lambda: not self.manager.groups)
        wait_until(lambda: self.manager.store.capture_meta().get(str(paths[1].resolve()), {}).get("origin", {}).get("group", {})
                   .get("end_reason") == "stopped manually")
        origin = self.manager.store.capture_meta()[str(paths[1].resolve())]["origin"]["group"]
        self.assertLess(abs(origin["start_skew_ms"]), 100)
        self.assertEqual(origin["members"][0]["name"], rows[0]["name"])

        # a receiver that dies takes the group with it (stop_all), found by the supervisor
        started = self.manager.start_capture_group(data)
        time.sleep(1.0)
        self.manager.workers["in1"].process.kill()
        deadline = time.time() + 20
        while self.manager.groups and time.time() < deadline:
            self.manager.supervise_groups(time.time() + 10)
            time.sleep(0.3)
        self.assertEqual(self.manager.groups, {})
        wait_until(lambda: self.manager.workers["in0"].state()["last_recording"] is not None
                   and 'companion' in (self.manager.workers["in0"].state()["last_recording"] or {}).get("reason", ""), 10)


if __name__ == "__main__":
    unittest.main()
