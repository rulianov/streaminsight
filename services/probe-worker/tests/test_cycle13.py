"""1.1.0 additions for the cycle 13 operator: cgroup fields in the KV state, the pod-addressed set_active control subject, the active annotation file."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from nats import errors

from probe_worker import cgroup
from probe_worker.app import Runtime, cmd_pattern
from probe_worker.bus import Bus
from probe_worker.control import Control, ctl_subject

from . import helpers  # noqa: F401
from .fake_nats import FakeNats
from .helpers import wait_until
from .stubs import StubWorker
from .test_commands import Rig as CommandRig
from .test_config import Dir, spec
from .test_wire import Requester
from .jsonschema_lite import validate

API = Path(__file__).resolve().parents[1] / "api"


def cgroup_dir(current="402653184", inactive="52428800", maximum="1073741824", oom="0") -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "memory.current").write_text(f"{current}\n")
    (root / "memory.max").write_text(f"{maximum}\n")
    (root / "memory.stat").write_text(f"anon 1\nfile 2\ninactive_file {inactive}\nactive_file 5\n")
    (root / "memory.events").write_text(f"low 0\nhigh 0\nmax 3\noom {oom}\noom_kill {oom}\n")
    return tmp


class CgroupTests(unittest.TestCase):
    def test_reads_the_four_counters(self):
        tmp = cgroup_dir(oom="2")
        self.addCleanup(tmp.cleanup)
        self.assertEqual(cgroup.read(tmp.name), {"memory_current": 402653184, "inactive_file": 52428800, "memory_max": 1073741824, "oom_kill": 2})

    def test_max_means_no_limit_and_missing_files_are_null(self):
        tmp = cgroup_dir(maximum="max")
        self.addCleanup(tmp.cleanup)
        self.assertIsNone(cgroup.read(tmp.name)["memory_max"])
        self.assertEqual(cgroup.read("/nonexistent-cgroup"), {"memory_current": None, "inactive_file": None, "memory_max": None, "oom_kill": None})

    def test_state_value_carries_cgroup_and_matches_the_schema(self):
        tmp = cgroup_dir()
        self.addCleanup(tmp.cleanup)
        d = Dir(spec(), PROBE_SOURCE_NAME="ls-la-0123456789", POD_UID="uid-9", POD_NAME="probe-x", NODE_NAME="n1", PROBE_CGROUP_ROOT=tmp.name)
        self.addCleanup(d.close)
        rt = Runtime(d.load(), clock=lambda: 1.0)
        rt.worker = StubWorker("la", "/nonexistent")
        state = rt.state_value()
        self.assertEqual(state["cgroup"]["memory_current"], 402653184)
        schema = json.loads((API / "events" / "state.kv.schema.json").read_text())
        self.assertEqual(validate(json.loads(rt.encode_state(state)), schema), [])
        self.assertIn("cgroup", json.loads(rt.encode_state({**state, "last_recording": {"error": "x" * 200_000}})))   # survives the essential-fields fallback
        info = {"programs": [{"number": 1, "video": [], "audio": [], "captions": None, "scte35": False}]}
        big = json.loads(rt.encode_state({**state, "service_info": info, "content": {"v": 1, "differences": []},
                                          "last_recording": {"error": "x" * 200_000}}))
        self.assertEqual((big["truncated"], big["service_info"], big["content"]), (True, info, {"v": 1, "differences": []}))


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.control = Control("uid-1", lambda active, epoch: self.calls.append((active, epoch)))

    def send(self, args, subject="si.v1.probe.ctl.uid-1.set_active", raw=None):
        body = raw if raw is not None else json.dumps({"v": 1, "args": args}).encode()
        return json.loads(self.control(subject, body, {}).data)

    def test_applies_and_is_idempotent(self):
        self.assertEqual(self.send({"active": False, "epoch": 10}), {"ok": True, "result": {"active": False, "epoch": 10}})
        self.assertEqual(self.send({"active": False, "epoch": 10})["ok"], True)
        self.assertEqual(self.calls, [(False, 10)])
        self.send({"active": True, "epoch": 11})
        self.assertEqual(self.calls, [(False, 10), (True, 11)])

    def test_stale_epoch_and_conflicting_replay_are_refused(self):
        self.send({"active": True, "epoch": 20})
        self.assertEqual(self.send({"active": False, "epoch": 19})["status"], 409)
        self.assertEqual(self.send({"active": False, "epoch": 20})["status"], 409)
        self.assertEqual(self.calls, [(True, 20)])

    def test_malformed_requests(self):
        for args in ({}, {"active": "yes", "epoch": 1}, {"active": True, "epoch": 1.5}, {"active": True, "epoch": True}, {"active": True, "epoch": 1, "x": 1}):
            self.assertEqual(self.send(args)["status"], 400, args)
        self.assertEqual(self.send({}, raw=b"junk")["status"], 400)
        self.assertEqual(self.send({"active": True, "epoch": 1}, subject="si.v1.probe.ctl.uid-1.other")["status"], 404)
        self.assertEqual(self.calls, [])

    def test_schema_file_is_valid_json_with_the_documented_subject(self):
        doc = json.loads((API / "probe-ctl.schema.json").read_text())
        self.assertEqual(doc["request"]["properties"]["args"]["required"], ["active", "epoch"])
        self.assertEqual(ctl_subject("abc"), "si.v1.probe.ctl.abc.set_active")


class ActiveFlagTests(unittest.TestCase):
    def runtime(self, active_file=None, **env):
        d = Dir(spec(), PROBE_SOURCE_NAME="ls-la-0123456789", POD_UID="uid-7", POD_NAME="probe-x", **env)
        self.addCleanup(d.close)
        if active_file is not None:
            (d.root / "active").write_text(active_file)
            d.settings = type(d.settings).from_env({"PROBE_SPEC_FILE": str(d.spec_file), "POD_UID": "uid-7", "POD_NAME": "probe-x",
                                                    "PROBE_SOURCE_NAME": "ls-la-0123456789", **env})
        return d, Runtime(d.load(), clock=lambda: 1.0)

    def test_annotation_file_overrides_the_default_only_when_it_says_true_or_false(self):
        for text, expected in (("false", False), ('"false"', False), ("true\n", True), ("", True), ("maybe", True)):
            _, rt = self.runtime(active_file=text)
            self.assertEqual(rt.ident.active, expected, text)
        _, rt = self.runtime()
        self.assertTrue(rt.ident.active)
        _, rt = self.runtime(active_file="true", PROBE_ACTIVE="false")
        self.assertTrue(rt.ident.active)
        _, rt = self.runtime(PROBE_ACTIVE="false")
        self.assertFalse(rt.ident.active)

    def test_file_backstop_follows_the_file_until_the_operator_has_spoken(self):
        d, rt = self.runtime(active_file="false")
        rt.worker = StubWorker("la", "/nonexistent")
        rt.commands = object()
        rt.bus = type("B", (), {"connected": False, "unsubscribe_commands": lambda self: None})()
        (d.root / "active").write_text("true")
        rt._check_active_file()
        self.assertTrue(rt.ident.active)
        rt.control.epoch = 5                                  # a control message arrived: the (possibly lagging) file is ignored
        rt._active_file_checked = -100.0
        (d.root / "active").write_text("false")
        rt._check_active_file()
        self.assertTrue(rt.ident.active)


class ControlWireTests(unittest.TestCase):
    """Real Bus against the in-process NATS stand-in: an inactive pod is reachable on its control subject only."""

    def setUp(self):
        self.nats = FakeNats()
        self.rig = CommandRig("la", "LA")
        self.bus = Bus(self.nats.url, "probe-test")
        self.bus.start()
        self.assertTrue(self.bus.wait_connected(5))
        self.gw = Requester(self.nats.url)
        d = Dir(spec(), PROBE_SOURCE_NAME="ls-la-0123456789", POD_UID="uid-7", POD_NAME="probe-x", PROBE_ACTIVE="false")
        self.d = d
        self.rt = Runtime(d.load(), bus=self.bus, clock=lambda: 1.0)
        self.rt.commands = self.rig.commands
        self.rt.worker = self.rig.worker
        self.rt._subscribe_control()

    def tearDown(self):
        self.gw.close()
        self.bus.stop(drain_s=0.5)
        self.nats.close()
        self.rig.close()
        self.d.close()

    def ask(self, active, epoch, uid="uid-7"):
        return json.loads(self.gw.request(ctl_subject(uid), {"v": 1, "args": {"active": active, "epoch": epoch}}).data)

    def test_set_active_moves_the_command_subscription(self):
        cmd = "si.v1.probe.cmd.la.state"
        with self.assertRaises(errors.NoRespondersError):
            self.gw.request(cmd, {"v": 1, "args": {}})
        self.assertTrue(self.ask(True, 1)["ok"])
        self.assertTrue(self.rt.ident.active)
        self.assertTrue(json.loads(self.gw.request(cmd, {"v": 1, "args": {}}).data)["ok"])
        self.assertTrue(self.ask(True, 2)["ok"])                                   # twice: still one subscription, one answer
        self.assertTrue(self.ask(False, 3)["ok"])
        wait_until(lambda: not self.rt.ident.active)
        with self.assertRaises((errors.NoRespondersError, errors.TimeoutError)):
            self.gw.request(cmd, {"v": 1, "args": {}}, timeout=0.5)
        self.assertEqual(self.ask(True, 2)["status"], 409)
        with self.assertRaises(errors.NoRespondersError):                         # other pods' uids are not addressed
            self.ask(True, 9, uid="other")


if __name__ == "__main__":
    unittest.main()
