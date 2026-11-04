"""RECEIVER_RESTART cases 2 and 3 (marker, previous KV entry), the watchdog and the nodeprep slot check."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from probe_worker.__main__ import slot_problems
from probe_worker.restart import container_restart, pod_replaced, record_exit, restart_message
from probe_worker.watchdog import Watchdog

from . import helpers  # noqa: F401


class ContainerRestartTests(unittest.TestCase):
    def test_first_start_has_no_alarm_and_leaves_a_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(container_restart(tmp))
            self.assertEqual((Path(tmp) / "boot").read_text(), "1")

    def test_second_start_alarms_with_the_default_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            container_restart(tmp)
            self.assertEqual(container_restart(tmp), "Receiver exited (container restart 1); unexpected exit; restarting. Live counters and buffers reset.")
            self.assertEqual(container_restart(tmp), "Receiver exited (container restart 2); unexpected exit; restarting. Live counters and buffers reset.")

    def test_the_recorded_reason_is_used_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            container_restart(tmp)
            record_exit(tmp, "watchdog: supervisor: receiver snapshot is 40 s old for 31 s")
            self.assertIn("watchdog: supervisor: receiver snapshot is 40 s old for 31 s; restarting.", container_restart(tmp))
            self.assertIn("unexpected exit", container_restart(tmp))

    def test_an_unreadable_marker_still_counts_as_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "boot").write_text("garbage")
            self.assertIn("container restart 1", container_restart(tmp))

    def test_text_is_the_legacy_text(self):
        self.assertEqual(restart_message("pod replaced"), "Receiver exited (pod replaced); unexpected exit; restarting. Live counters and buffers reset.")
        # receiver.py: f"Receiver exited ({code}); {reason or 'unexpected exit'}; restarting. Live counters and buffers reset."
        self.assertEqual(restart_message("1", "Receiver heartbeat timed out"),
                         "Receiver exited (1); Receiver heartbeat timed out; restarting. Live counters and buffers reset.")


class PodReplacedTests(unittest.TestCase):
    NOW = 1000.0

    def prev(self, **kw):
        return {"status": "running", "published_at": self.NOW - 5, "pod_uid": "old-uid", "boot": "old-boot", **kw}

    def test_young_running_entry_of_another_pod_raises(self):
        self.assertEqual(pod_replaced(self.prev(), self.NOW, "new-uid", "new-boot"), restart_message("pod replaced"))

    def test_old_entry_stopped_entry_same_pod_and_no_entry_do_not(self):
        self.assertIsNone(pod_replaced(self.prev(published_at=self.NOW - 61), self.NOW, "new-uid", "b"))
        self.assertIsNotNone(pod_replaced(self.prev(published_at=self.NOW - 59), self.NOW, "new-uid", "b"))
        self.assertIsNone(pod_replaced(self.prev(status="stopped"), self.NOW, "new-uid", "b"))
        self.assertIsNone(pod_replaced(self.prev(pod_uid="new-uid"), self.NOW, "new-uid", "b"))      # same pod: the boot marker owns it
        self.assertIsNone(pod_replaced(None, self.NOW, "new-uid", "b"))
        self.assertIsNone(pod_replaced({"status": "running"}, self.NOW, "new-uid", "b"))               # no published_at
        self.assertIsNone(pod_replaced(self.prev(published_at=self.NOW + 30), self.NOW, "new-uid", "b"))   # clock skew into the future
        for status in ("starting", "restarting", "unresponsive", "failed"):
            self.assertIsNotNone(pod_replaced(self.prev(status=status), self.NOW, "new-uid", "b"), status)

    def test_without_pod_uids_the_boot_decides(self):
        prev = {"status": "running", "published_at": self.NOW - 1, "boot": "same"}
        self.assertIsNone(pod_replaced(prev, self.NOW, "", "same"))
        self.assertIsNotNone(pod_replaced(prev, self.NOW, "", "other"))


class WatchdogTests(unittest.TestCase):
    def make(self, tmp, checks, stall=30.0):
        self.now = [0.0]
        self.exits: list[int] = []
        return Watchdog(tmp, checks, stall_s=stall, clock=lambda: self.now[0], exit_fn=self.exits.append)

    def test_healthy_touches_the_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            dog = self.make(tmp, {"a": lambda: None})
            self.assertIsNone(dog.check())
            self.assertTrue(dog.heartbeat.exists())
            self.assertEqual(self.exits, [])

    def test_exits_after_a_continuous_stall_and_records_why(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {"bad": True}
            dog = self.make(tmp, {"supervisor": lambda: "receiver snapshot is 40 s old" if state["bad"] else None})
            dog.beat()
            first = dog.heartbeat.stat().st_mtime
            self.assertIsNone(dog.check())                                              # the failure is first seen at t=0
            self.now[0] = 10.0
            self.assertIsNone(dog.check())
            self.now[0] = 29.9
            self.assertIsNone(dog.check())
            self.assertEqual(self.exits, [])
            self.now[0] = 30.0
            reason = dog.check()
            self.assertEqual(self.exits, [3])
            self.assertIn("supervisor: receiver snapshot is 40 s old for 30 s", reason)
            self.assertIn("watchdog:", (Path(tmp) / "last-exit").read_text())
            self.assertEqual(dog.heartbeat.stat().st_mtime, first)                      # a failing check never refreshes the heartbeat

    def test_a_recovery_resets_the_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {"bad": True}
            dog = self.make(tmp, {"bus": lambda: "x" if state["bad"] else None})
            dog.check()
            self.now[0] = 25.0
            state["bad"] = False
            dog.check()
            state["bad"] = True
            self.now[0] = 40.0
            dog.check()
            self.now[0] = 69.0
            self.assertIsNone(dog.check())
            self.assertEqual(self.exits, [])
            self.now[0] = 70.0
            dog.check()
            self.assertEqual(self.exits, [3])

    def test_a_crashing_check_counts_as_failing(self):
        with tempfile.TemporaryDirectory() as tmp:
            def boom():
                raise RuntimeError("x")
            dog = self.make(tmp, {"a": boom}, stall=1.0)
            dog.check()
            self.now[0] = 2.0
            self.assertIn("check crashed (RuntimeError)", dog.check())

    def test_the_restart_alarm_text_carries_the_watchdog_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            container_restart(tmp)
            dog = self.make(tmp, {"bus": lambda: "NATS loop is not ticking"}, stall=0.0)
            dog.check()
            self.assertIn("watchdog: bus: NATS loop is not ticking", container_restart(tmp))


class NodePrepTests(unittest.TestCase):
    def test_slot_problems(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "slots"
            self.assertEqual(slot_problems(directory, 2), [f"{directory}: missing"])
            directory.mkdir(mode=0o700)
            directory.chmod(0o700)
            self.assertIn(f"{directory}: mode 700, want 777", slot_problems(directory, 2))
            directory.chmod(0o777)
            self.assertEqual(slot_problems(directory, 2), ["slot-0: missing", "slot-1: missing"])
            for i in range(2):
                (directory / f"slot-{i}").touch()
                (directory / f"slot-{i}").chmod(0o666)
            self.assertEqual(slot_problems(directory, 2), [])
            (directory / "slot-1").chmod(0o644)
            self.assertEqual(slot_problems(directory, 2), ["slot-1: mode 644, want 666"])


if __name__ == "__main__":
    unittest.main()
