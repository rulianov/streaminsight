import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import asdict
from pathlib import Path

import streamscope.monitor as monitor
from streamscope.monitor import (MonitorManager, StreamConfig, StreamWorker, link_settings, public_config,
                                 rist_command, srt_input_url)
from streamscope.riststats import RistStats, parse_line
from streamscope.store import Store


def wait_until(predicate, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("condition did not become true before timeout")


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def flow(received=1000, missing=0, recovered=0, lost=0, late=0, rtt=20, nacks=(0, 0, 0, 0, 0), flow_id=7):
    return {"flow_id": flow_id, "dead": 0,
            "stats": {"quality": 100.0, "received": received, "missing": missing, "recovered_total": recovered,
                      "lost": lost, "dropped_late": late, "dropped_full": 0, "duplicates": 0, "reordered": 0,
                      "retries": missing, "avg_buffer_time": 1000, "bitrate": 20_000_000, "missing_queue": 0,
                      **dict(zip(("recovered_one_nack", "recovered_two_nacks", "recovered_three_nacks",
                                  "recovered_four_nacks", "recovered_more_nacks"), nacks))},
            "peers": [{"id": 1, "dead": 0, "stats": {"rtt": rtt, "avg_rtt": rtt}}]}


class LinkSettingsTests(unittest.TestCase):
    def config(self, url, **kwargs):
        return link_settings(StreamConfig(id="x", name="x", url=url, **kwargs))

    def test_mode_and_encryption_move_out_of_the_url(self):
        config = self.config("srt://:9000?latency=200&mode=listener&passphrase=Secret_12345&pbkeylen=32")
        self.assertEqual((config.url, config.link_mode, config.passphrase, config.encryption_bits),
                         ("srt://:9000?latency=200", "listener", "Secret_12345", 256))
        config = self.config("rist://@0.0.0.0:8000?cname=a&secret=abc&aes-type=128")
        self.assertEqual((config.url, config.link_mode, config.passphrase, config.encryption_bits),
                         ("rist://0.0.0.0:8000?cname=a", "listener", "abc", 128))
        self.assertEqual(self.config("rist://10.0.0.1:8000", rist_buffer_ms=2000).rist_buffer_ms, 2000)

    def test_invalid_settings_are_rejected(self):
        cases = {
            "srt://10.0.0.1:9000?passphrase=short": "10 to 79",
            "srt://10.0.0.1:9000?passphrase=has%25percent1": "no spaces",
            "srt://10.0.0.1:9000?pbkeylen=16": "enter the passphrase",
            "srt://10.0.0.1:9000?mode=rendezvous": "caller or listener",
            "rist://10.0.0.1:8000?secret=abc": "AES-128 or AES-256",
        }
        for url, message in cases.items():
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, message):
                self.config(url)
        with self.assertRaisesRegex(ValueError, "RIST buffer"):
            self.config("rist://10.0.0.1:8000", rist_buffer_ms=10)
        with self.assertRaisesRegex(ValueError, "AES-128 or AES-256"):
            self.config("rist://10.0.0.1:8000", passphrase="abc", encryption_bits=192)

    def test_receiver_commands(self):
        caller = StreamConfig(id="x", name="x", url="srt://10.0.0.1:9000?latency=1", srt_latency_ms=250,
                              passphrase="Secret_12345", encryption_bits=128)
        self.assertEqual(srt_input_url(caller, False),
                         "srt://10.0.0.1:9000?latency=250&passphrase=Secret_12345&pbkeylen=16")
        self.assertEqual(srt_input_url(caller, True), "srt://10.0.0.1:9000?latency=250000")
        listener = StreamConfig(id="x", name="x", url="srt://:9000", link_mode="listener")
        self.assertEqual(srt_input_url(listener, False), "srt://:9000?mode=listener")
        self.assertEqual(srt_input_url(listener, True), "srt://0.0.0.0:9000?mode=listener")
        rist = StreamConfig(id="x", name="x", url="rist://:8000?cname=a&buffer=500", link_mode="listener",
                            passphrase="abc", encryption_bits=256, rist_buffer_ms=1500)
        self.assertEqual(rist_command("ristreceiver", rist, 5555),
                         ["ristreceiver", "-p", "1", "-S", "1000", "-v", "6", "-i",
                          "rist://@0.0.0.0:8000?cname=a&buffer=1500", "-o", "udp://127.0.0.1:5555",
                          "-s", "abc", "-e", "256"])
        plain = StreamConfig(id="x", name="x", url="rist://192.0.2.104:34004")
        self.assertEqual(rist_command("r", plain, 1)[8], "rist://192.0.2.104:34004")


class PassphrasePrivacyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.config_path = root / "config.json"
        self.config_path.write_text(json.dumps({"capture_dir": str(root / "c"), "database": str(root / "t.db"),
                                                "streams": []}))
        os.chmod(self.config_path, 0o644)
        self.manager = MonitorManager(self.config_path)

    def tearDown(self):
        self.manager.stop()
        self.manager.store.db.close()
        self.directory.cleanup()

    def test_passphrase_is_kept_on_the_server_only(self):
        from streamscope.spreadsheets import read_inputs, write_inputs

        saved = self.manager.save_stream({"id": "r", "name": "R", "url": "rist://10.0.0.1:8000", "enabled": False,
                                          "passphrase": "Secret_1", "encryption_bits": 256})
        self.assertNotIn("passphrase", saved)
        self.assertTrue(saved["passphrase_set"])
        listed = self.manager.streams()[0]
        self.assertNotIn("passphrase", listed)
        self.assertNotIn("Secret_1", json.dumps(listed))
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode) & 0o007, 0)
        self.manager.save_stream({"id": "r", "name": "Renamed", "enabled": False})
        self.assertEqual(self.manager.settings["streams"][0]["passphrase"], "Secret_1")
        workbook = write_inputs(self.manager.settings["streams"], "xlsx")
        self.assertNotIn(b"Secret_1", workbook)
        rows = read_inputs(workbook)
        self.assertNotIn("passphrase", rows[0])
        preview = self.manager.import_streams(rows)
        self.assertNotIn("Secret_1", json.dumps(preview))
        self.manager.import_streams(rows, True, preview["revision"])
        self.assertEqual(self.manager.settings["streams"][0]["passphrase"], "Secret_1")
        self.manager.save_stream({"id": "r", "passphrase": "", "encryption_bits": 0, "enabled": False})
        self.assertFalse(self.manager.streams()[0]["passphrase_set"])

    def test_udp_inputs_reject_link_settings(self):
        with self.assertRaisesRegex(ValueError, "only to SRT and RIST"):
            self.manager.save_stream({"id": "u", "name": "U", "url": "udp://239.1.1.1:5000", "passphrase": "x"})
        with self.assertRaisesRegex(ValueError, "requires a host"):
            self.manager.save_stream({"id": "u", "name": "U", "url": "rist://:8000"})
        with self.assertRaisesRegex(ValueError, "local IP address"):
            self.manager.save_stream({"id": "u", "name": "U", "url": "srt://example.com:9000", "link_mode": "listener"})
        self.manager.save_stream({"id": "l", "name": "L", "url": "srt://:9000", "link_mode": "listener",
                                  "enabled": False})


class RistStatsTests(unittest.TestCase):
    def test_log_line_parsing(self):
        line = '1793418035.42|0.0|[INFO] {"receiver-stats":{"flowinstant":{"flow_id":5,"stats":{"received":3}}}}'
        self.assertEqual(parse_line(line)["flow_id"], 5)
        self.assertIsNone(parse_line('1793|0.0|[INFO] {"flow_cumulative_stats":{"received":3}}'))
        self.assertIsNone(parse_line("[ERROR] Lost 3 packets"))

    def test_interval_counts_verdicts_and_headroom(self):
        stats = RistStats()
        stats.feed(flow(missing=10, recovered=10, nacks=(9, 1, 0, 0, 0)))
        stats.feed(flow(missing=5, recovered=5, nacks=(5, 0, 0, 0, 0)))
        delta = stats.tick(time.time(), 1000)
        self.assertEqual((delta["packetsUnique"], delta["packetsLost"], delta["packetsRetransmitted"]), (2000, 15, 15))
        report = stats.report(0)
        self.assertEqual((report["verdict"], report["buffer"]["effective_ms"], report["buffer"]["recovery_rounds"]),
                         ("good", 1000, 20))
        self.assertTrue(stats.tick(time.time(), 1000) and stats.latest_point()["stale"])
        stats.feed(flow(lost=3, late=2, rtt=300, nacks=(0, 0, 0, 1, 0)))
        self.assertEqual(stats.tick(time.time(), 1000)["packetsDropped"], 3)
        report = stats.report(1000)
        self.assertEqual(report["verdict"], "bad")
        self.assertEqual(report["buffer"]["recovery_rounds"], 3)
        texts = " ".join(reason["text"] for reason in report["reasons"])
        self.assertIn("not recovered", texts)
        self.assertIn("after their output time", texts)
        self.assertIn("NACK round", texts)
        self.assertEqual(report["since_start"]["packetsDropped"], 3)
        stats.feed(flow(flow_id=8))
        stats.tick(time.time(), 1000)
        self.assertEqual(stats.report(0)["reconnects_15m"], 1)
        stats.disconnected()
        self.assertFalse(stats.report(0)["connected"])


FAKE_RIST = """#!/usr/bin/env python3
import json, os, socket, sys, time
open(os.environ["FAKE_ARGS"], "w").write(json.dumps(sys.argv[1:]))
port = int(sys.argv[sys.argv.index("-o") + 1].rsplit(":", 1)[1])
out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for i in range(300):
    out.sendto(b"".join(bytes([0x47, 0x01, 0x00, 0x10 | ((i * 7 + k) & 15)]) + bytes(184) for k in range(7)),
               ("127.0.0.1", port))
    if i % 20 == 0:
        stats = {"flow_id": 9, "dead": 0, "stats": {"received": 20, "missing": 2, "recovered_total": 2,
                 "lost": 1 if i == 200 else 0, "dropped_late": 0, "quality": 90.9, "avg_buffer_time": 990,
                 "bitrate": 1000000, "recovered_one_nack": 2},
                 "peers": [{"id": 1, "dead": 0, "stats": {"rtt": 12, "avg_rtt": 12}}]}
        print("1.0|0.0|[INFO] " + json.dumps({"receiver-stats": {"flowinstant": stats}}), file=sys.stderr, flush=True)
    time.sleep(0.01)
print("1.0|0.0|[ERROR] Peer timed out", file=sys.stderr, flush=True)
"""


class RistReceiverTests(unittest.TestCase):
    def test_fake_ristreceiver_feeds_analyzer_statistics_and_alarms(self):
        directory = tempfile.mkdtemp()
        tool = Path(directory) / "ristreceiver"
        tool.write_text(FAKE_RIST)
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        old_path, old_backoff = os.environ["PATH"], monitor.SRT_BACKOFF_S
        os.environ.update(PATH=f"{directory}:{old_path}", FAKE_ARGS=str(Path(directory) / "args"))
        monitor.SRT_BACKOFF_S = (30,)
        store = Store(Path(directory) / "t.db")
        worker = StreamWorker(StreamConfig(id="r", name="r", url="rist://127.0.0.1:8000", passphrase="abc",
                                           encryption_bits=128, rist_buffer_ms=800), store, Path(directory))
        try:
            worker.start()
            wait_until(lambda: any(r["code"] == "INPUT_RECONNECT" for r in store.rows("alarms")))
            args = json.loads((Path(directory) / "args").read_text())
            self.assertEqual(args[:2], ["-p", "1"])
            self.assertIn("rist://127.0.0.1:8000?buffer=800", args)
            self.assertEqual(args[-4:], ["-s", "abc", "-e", "128"])
            self.assertEqual(worker.analyzer.packets, 2100)
            self.assertEqual(sum(worker.analyzer.cc_errors.values()), 0)
            codes = {row["code"] for row in store.rows("alarms")}
            self.assertIn("RIST_LOST", codes)
            reconnect = next(r for r in store.rows("alarms") if r["code"] == "INPUT_RECONNECT")
            self.assertIn("RIST input lost", reconnect["message"])
            report = worker.srt_report()
            self.assertEqual((report["protocol"], report["tool"]), ("RIST", "ristreceiver"))
            self.assertEqual(report["since_start"]["packetsDropped"], 1)
            self.assertEqual(report["since_start"]["packetsUnique"], 300)
            self.assertNotIn("passphrase", worker.state())
            self.assertGreater(len(store.srt_history("r", 0, time.time() + 60, 60)), 0)
        finally:
            worker.stop()
            worker.join(5)
            os.environ["PATH"] = old_path
            monitor.SRT_BACKOFF_S = old_backoff
            store.db.close()
            shutil.rmtree(directory)


class RealLinkTests(unittest.TestCase):
    """Real librist / libsrt peers over loopback (run where rist-tools and srt are installed)."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        config = root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(root / "c"), "database": str(root / "t.db"), "streams": []}))
        self.manager = MonitorManager(config)
        self.stop = threading.Event()
        self.processes = []
        self.udp_port = free_port()
        threading.Thread(target=self.source, daemon=True).start()

    def tearDown(self):
        self.stop.set()
        for process in self.processes:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
        self.manager.stop()
        self.manager.store.db.close()
        self.directory.cleanup()

    def source(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
            sequence = 0
            while not self.stop.is_set():
                out.sendto(b"".join(bytes([0x47, 0x01, 0x00, 0x10 | ((sequence * 7 + k) & 15)]) + bytes(184)
                                    for k in range(7)), ("127.0.0.1", self.udp_port))
                sequence += 1
                self.stop.wait(0.002)

    def peer(self, *command):
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.processes.append(process)
        return process

    def receive(self, data, packets=2000):
        self.manager.save_stream({"name": data["id"], "capture_seconds": 10, **data})
        worker = self.manager.workers[data["id"]]
        try:
            wait_until(lambda: worker.state()["metrics"].get("packets", 0) > packets, timeout=25)
        except AssertionError:
            self.fail(f"no data: {worker.state().get('status')} {worker.state().get('error')}")
        return worker

    @unittest.skipUnless(shutil.which("ristsender") and shutil.which("ristreceiver"), "rist-tools not installed")
    def test_rist_caller_and_listener_with_aes(self):
        port = free_port() & ~1
        self.peer("ristsender", "-p", "1", "-v", "3", "-s", "Secret_1", "-e", "256",
                  "-i", f"udp://127.0.0.1:{self.udp_port}", "-o", f"rist://@127.0.0.1:{port}")
        worker = self.receive({"id": "rist-caller", "url": f"rist://127.0.0.1:{port}", "passphrase": "Secret_1",
                               "encryption_bits": 256})
        wait_until(lambda: worker.srt_report()["since_start"]["packetsUnique"] > 0)
        report = worker.srt_report()
        self.assertTrue(report["connected"])
        self.assertEqual(report["since_start"]["packetsDropped"], 0)
        self.assertEqual(worker.state()["metrics"]["cc_errors"], 0)

        wrong = self.manager.save_stream({"id": "rist-wrong", "name": "w", "url": f"rist://127.0.0.1:{port}",
                                          "passphrase": "WrongOne", "encryption_bits": 256, "capture_seconds": 10})
        self.assertNotIn("passphrase", wrong)
        listen = free_port() & ~1
        self.manager.save_stream({"id": "rist-listener", "name": "l", "url": f"rist://:{listen}",
                                  "link_mode": "listener", "passphrase": "Secret_2", "encryption_bits": 128,
                                  "capture_seconds": 10})
        time.sleep(1)
        self.peer("ristsender", "-p", "1", "-v", "3", "-s", "Secret_2", "-e", "128",
                  "-i", f"udp://127.0.0.1:{self.udp_port}", "-o", f"rist://127.0.0.1:{listen}")
        worker = self.manager.workers["rist-listener"]
        wait_until(lambda: worker.state()["metrics"].get("packets", 0) > 2000, timeout=25)
        self.assertEqual(worker.state()["metrics"]["cc_errors"], 0)
        bad = self.manager.workers["rist-wrong"]
        wait_until(lambda: "decrypt" in (bad.state().get("error") or ""), timeout=30)
        self.assertEqual(bad.state()["metrics"].get("packets", 0), 0)

    @unittest.skipUnless(shutil.which("srt-live-transmit"), "srt-live-transmit not installed")
    def test_srt_listener_with_aes(self):
        port = free_port()
        self.manager.save_stream({"id": "srt-listener", "name": "s", "url": f"srt://:{port}", "link_mode": "listener",
                                  "passphrase": "Secret_12345", "encryption_bits": 256, "capture_seconds": 10})
        worker = self.manager.workers["srt-listener"]
        time.sleep(12)  # longer than the stall timeout: a waiting listener must not be restarted
        self.assertEqual(worker.state().get("reconnects", 0), 0)
        self.peer("srt-live-transmit", "-q", f"udp://127.0.0.1:{self.udp_port}",
                  f"srt://127.0.0.1:{port}?passphrase=Secret_12345&pbkeylen=32")
        wait_until(lambda: worker.state()["metrics"].get("packets", 0) > 2000, timeout=25)
        report = worker.srt_report()
        self.assertTrue(report["connected"])
        self.assertEqual(worker.state()["metrics"]["cc_errors"], 0)


if __name__ == "__main__":
    unittest.main()
