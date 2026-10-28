import json
import multiprocessing
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from streamscope.monitor import MonitorManager
from streamscope.receiver import ThumbnailSlots


def wait_until(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        threading.Event().wait(0.05)
    raise AssertionError("condition did not become true before timeout")


def datagram(sequence, pid):
    header = (
        b"\x80\x21"
        + (sequence & 65535).to_bytes(2, "big")
        + ((sequence * 90) & 0xFFFFFFFF).to_bytes(4, "big")
        + pid.to_bytes(4, "big")
    )
    return header + b"".join(
        bytes([0x47, pid >> 8, pid & 255, 0x10 | ((sequence * 7 + index) & 15)])
        + bytes(184)
        for index in range(7)
    )


def hold_thumbnail_slot(directory, connection):
    slots = ThumbnailSlots(Path(directory), 1)
    connection.send(slots.acquire(blocking=False))
    threading.Event().wait(30)


class ReceiverProcessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        config = root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "capture_dir": str(root / "captures"),
                    "database": str(root / "test.db"),
                    "streams": [],
                }
            )
        )
        self.manager = MonitorManager(config)
        self.send_stop = threading.Event()
        self.senders = []
        self.ports = []

    def tearDown(self):
        self.send_stop.set()
        for sender in self.senders:
            sender.join(3)
        self.manager.stop()
        self.assertTrue(
            all(not worker.is_alive() for worker in self.manager.workers.values())
        )
        self.manager.store.db.close()
        self.directory.cleanup()

    def add(self, index):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        stream_id = f"input-{index}"
        self.manager.save_stream(
            {
                "id": stream_id,
                "name": stream_id,
                "url": f"udp://127.0.0.1:{port}",
                "capture_seconds": 10,
            }
        )
        self.ports.append((port, 256 + index))
        worker = self.manager.workers[stream_id]
        wait_until(lambda: worker.state()["status"] == "running")
        return worker

    def send(self, skip_at=None):
        def run():
            sequence = 0
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                while not self.send_stop.is_set():
                    if sequence == skip_at:
                        sequence += 11
                    for port, pid in self.ports:
                        sender.sendto(datagram(sequence, pid), ("127.0.0.1", port))
                    sequence += 1
                    self.send_stop.wait(0.002)

        sender = threading.Thread(target=run, daemon=True)
        sender.start()
        self.senders.append(sender)

    def test_multiple_processes_receive_independent_streams(self):
        workers = [self.add(index) for index in range(3)]
        self.send()
        wait_until(
            lambda: all(
                worker.state()["metrics"].get("rtp_packets", 0) > 700
                for worker in workers
            )
        )
        pids = [worker.state()["receiver_pid"] for worker in workers]
        self.assertEqual(len(set(pids)), 3)
        self.assertNotIn(os.getpid(), pids)
        for index, worker in enumerate(workers):
            metrics = worker.state()["metrics"]
            self.assertEqual(set(metrics["pid_packets"]), {256 + index})
            self.assertEqual(
                (
                    metrics["rtp_loss"],
                    metrics["cc_errors"],
                    metrics["socket_drops_total"],
                ),
                (0, 0, 0),
            )
            self.assertGreater(worker.pid_stats(60)["samples"], 0)
            profile = worker.request_thumbnail()
            self.assertFalse(profile["eligible"])

    def test_parent_database_stall_does_not_stall_receiver(self):
        worker = self.add(0)
        self.send()
        try:
            wait_until(lambda: worker.state()["metrics"].get("rtp_packets", 0) > 500)
        except AssertionError:
            self.fail(repr(worker.state()))
        before = worker.pid_stats(60)["samples"]
        with self.manager.store.lock:
            threading.Event().wait(2.5)
            after = worker.pid_stats(60)["samples"]
            self.assertGreater(after, before)
        wait_until(lambda: worker.state()["metrics"].get("rtp_packets", 0) > 1800)
        self.assertEqual(worker.state()["metrics"]["rtp_loss"], 0)
        self.assertEqual(worker.state()["metrics"]["socket_drops_total"], 0)

    def test_frozen_receiver_is_restarted_by_watchdog(self):
        worker = self.add(0)
        old_pid = worker.state()["receiver_pid"]
        os.kill(old_pid, signal.SIGSTOP)
        wait_until(
            lambda: worker.state()["receiver_restarts"] > 0
            and worker.state()["receiver_pid"] != old_pid
            and worker.state()["status"] == "running",
            timeout=30,
        )
        self.assertIn(
            "RECEIVER_RESTART",
            {row["code"] for row in self.manager.store.rows("alarms")},
        )

    def test_capture_recording_and_receiver_restart(self):
        worker = self.add(0)
        self.send()
        wait_until(lambda: worker.state()["metrics"].get("rtp_packets", 0) > 500)
        captured = worker.capture()
        self.assertGreater(captured.stat().st_size, 0)
        recording = worker.start_recording(None, True, False)
        self.assertTrue(worker.capture_in_use(recording["path"]))
        wait_until(lambda: Path(recording["path"]).exists())
        with self.assertRaisesRegex(ValueError, "stop the active recording"):
            self.manager.delete_capture(recording["path"])
        finished = worker.stop_recording()
        self.assertGreater(Path(finished["path"]).stat().st_size, 0)
        old_pid = worker.state()["receiver_pid"]
        worker.process.kill()
        wait_until(
            lambda: worker.state()["receiver_restarts"] > 0
            and worker.state()["receiver_pid"] != old_pid
            and worker.state()["status"] == "running",
            timeout=20,
        )
        wait_until(lambda: worker.state()["metrics"].get("rtp_packets", 0) > 100)
        self.assertEqual(worker.state()["metrics"]["rtp_loss"], 0)
        self.assertIn(
            "RECEIVER_RESTART",
            {row["code"] for row in self.manager.store.rows("alarms")},
        )

    def test_no_fixed_input_limit(self):
        rows = [
            {
                "id": f"disabled-{index}",
                "name": f"Disabled {index}",
                "url": "udp://127.0.0.1:5000",
                "enabled": False,
            }
            for index in range(25)
        ]
        preview = self.manager.import_streams(rows)
        self.assertEqual(preview["errors"], [])
        self.assertTrue(
            self.manager.import_streams(rows, True, preview["revision"])["applied"]
        )
        self.manager.save_stream(
            {
                "id": "disabled-extra",
                "name": "Extra",
                "url": "udp://127.0.0.1:5000",
                "enabled": False,
            }
        )
        self.assertEqual(len(self.manager.streams()), 26)

    def test_planned_shutdown_does_not_raise_receiver_restart(self):
        workers = [self.add(index) for index in range(2)]
        self.manager.begin_shutdown()
        self.assertTrue(all(worker.stop_event.is_set() for worker in workers))
        for worker in workers:
            if worker.process.is_alive():
                worker.process.terminate()
        self.manager.stop()
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual([worker.restarts for worker in workers], [0, 0])
        self.assertNotIn(
            "RECEIVER_RESTART",
            {row["code"] for row in self.manager.store.rows("alarms")},
        )

    def test_loss_trigger_capture_and_analysis_callback(self):
        paths = []
        self.manager.analyze_async = lambda path: paths.append(path) or 12345
        worker = self.add(0)
        worker.arm_trigger(
            {
                "packet_loss": True,
                "pre_s": 1,
                "post_s": 1,
                "analyze": True,
                "rearm": False,
            }
        )
        self.send(skip_at=1000)
        wait_until(
            lambda: (worker.state().get("last_recording") or {}).get("analysis_id")
            == 12345,
            timeout=15,
        )
        recording = worker.state()["last_recording"]
        self.assertEqual(recording["kind"], "trigger")
        self.assertGreater(Path(recording["path"]).stat().st_size, 0)
        self.assertEqual(paths, [Path(recording["path"])])
        self.assertIsNone(worker.state()["trigger"])

    def test_thumbnail_slot_is_released_on_process_death(self):
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        directory = str(Path(self.directory.name) / "slots")
        process = context.Process(target=hold_thumbnail_slot, args=(directory, child))
        process.start()
        child.close()
        try:
            self.assertTrue(parent.poll(10))
            self.assertTrue(parent.recv())
            slots = ThumbnailSlots(Path(directory), 1)
            self.assertFalse(slots.acquire(blocking=False))
            process.kill()
            process.join(5)
            self.assertTrue(slots.acquire(blocking=False))
            slots.release()
        finally:
            parent.close()
            if process.is_alive():
                process.kill()
            process.join(5)

    @unittest.skipUnless(
        shutil.which("srt-live-transmit"), "srt-live-transmit is not installed"
    )
    def test_real_srt_statistics_latency_and_disconnect(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            udp_port = probe.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            srt_port = probe.getsockname()[1]
        listener = subprocess.Popen(
            [
                shutil.which("srt-live-transmit"),
                "-q",
                f"udp://127.0.0.1:{udp_port}",
                f"srt://:{srt_port}?mode=listener&latency=120",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.ports.append((udp_port, 256))
            self.send()
            self.manager.save_stream(
                {
                    "id": "srt-test",
                    "name": "SRT test",
                    "url": f"srt://127.0.0.1:{srt_port}",
                    "capture_seconds": 10,
                    "srt_latency_ms": 250,
                }
            )
            worker = self.manager.workers["srt-test"]
            wait_until(
                lambda: worker.state()["metrics"].get("rtp_packets", 0) > 700,
                timeout=20,
            )
            report = worker.srt_report()
            self.assertTrue(report["available"])
            self.assertTrue(report["connected"])
            self.assertEqual(report["latency"]["negotiated_ms"], 250)
            self.assertEqual(worker.state()["metrics"]["rtp_loss"], 0)
            self.assertEqual(worker.state()["metrics"]["cc_errors"], 0)
            old_pid = worker.state()["receiver_pid"]
            worker.process.kill()
            wait_until(
                lambda: worker.state()["receiver_restarts"] > 0
                and worker.state()["receiver_pid"] != old_pid
                and worker.state()["metrics"].get("rtp_packets", 0) > 300,
                timeout=20,
            )
            self.assertTrue(worker.srt_report()["connected"])
            listener.terminate()
            listener.wait(timeout=5)
            wait_until(lambda: worker.state().get("reconnects", 0) > 0, timeout=15)
        finally:
            if listener.poll() is None:
                listener.kill()
            listener.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
