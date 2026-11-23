import json
import os
import random
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from streamscope.analyzer import TsAligner, TsAnalyzer
from streamscope.monitor import (
    MonitorManager,
    StreamConfig,
    StreamWorker,
    _rate_interval,
    condense_pids,
)
from streamscope.store import Store


def ts_packets(count: int, pids=(0x100, 0x101)) -> bytes:
    out, cc = bytearray(), {}
    for i in range(count):
        pid = pids[i % len(pids)]
        cc[pid] = (cc.get(pid, -1) + 1) & 15
        out += (
            bytes([0x47, pid >> 8, pid & 0xFF, 0x10 | cc[pid]])
            + bytes([0x47]) * 2
            + bytes(182)
        )  # 0x47 in payload too
    return bytes(out)


class AlignerTests(unittest.TestCase):
    def test_arbitrary_read_sizes_keep_every_packet(self) -> None:
        data = ts_packets(3000)
        rng = random.Random(7)
        aligner, out, pos = TsAligner(), bytearray(), 0
        while pos < len(data):
            size = rng.randint(1, 5000)
            out += aligner.feed(data[pos : pos + size])
            pos += size
        self.assertEqual(bytes(out), data[: len(out)])
        self.assertGreaterEqual(len(out), len(data) - 2 * 188)
        self.assertEqual((aligner.resyncs, aligner.skipped_bytes), (0, 0))

    def test_old_chunk_handling_inflated_errors_aligner_does_not(self) -> None:
        data = ts_packets(4000)
        chunks = [
            data[i : i + 1000] for i in range(0, len(data), 1000)
        ]  # pipe reads are not multiples of 188
        naive, fixed, aligner = TsAnalyzer(), TsAnalyzer(), TsAligner()
        for chunk in chunks:
            naive.feed_datagram(chunk)
            fixed.feed_datagram(aligner.feed(chunk))
        self.assertGreater(
            naive.cc_errors[0x100] + naive.sync_errors + len(naive.pid_packets), 3
        )
        self.assertEqual((sum(fixed.cc_errors.values()), fixed.sync_errors), (0, 0))
        self.assertEqual(set(fixed.pid_packets), {0x100, 0x101})

    def test_linux_multicast_socket_is_scoped_to_its_group(self) -> None:
        import streamscope.monitor as monitor

        class SocketStub:
            def __init__(self):
                self.calls = []

            def setsockopt(self, level, option, value):
                self.calls.append((level, option, value))

        original = monitor.IP_MULTICAST_ALL
        try:
            monitor.IP_MULTICAST_ALL = 49
            sock = SocketStub()
            monitor.join_multicast_group(sock, "239.1.2.3", "10.0.0.2")
            self.assertEqual(sock.calls[0], (monitor.socket.IPPROTO_IP, 49, 0))
            self.assertEqual(
                sock.calls[1][:2],
                (monitor.socket.IPPROTO_IP, monitor.socket.IP_ADD_MEMBERSHIP),
            )
            self.assertEqual(
                sock.calls[1][2],
                monitor.socket.inet_aton("239.1.2.3")
                + monitor.socket.inet_aton("10.0.0.2"),
            )
        finally:
            monitor.IP_MULTICAST_ALL = original

    def test_resync_after_garbage(self) -> None:
        good = ts_packets(50)
        aligner = TsAligner()
        out = aligner.feed(good[: 188 * 20] + b"\x01\x02\x03garbage" + good[188 * 20 :])
        self.assertEqual(aligner.resyncs, 1)
        self.assertEqual(out, good[: len(out)])  # garbage removed, no packet lost
        self.assertGreaterEqual(len(out), len(good) - 2 * 188)


class SrtDeframerTests(unittest.TestCase):
    """Hallmark's SRT source sends RTP/TS: 12-byte RTP header (0x80 0x21) + 7 TS packets per message."""

    @staticmethod
    def rtp_stream(
        datagrams: int, skip: set[int] = frozenset()
    ) -> tuple[bytes, list[bytes]]:
        ts = ts_packets(datagrams * 7)
        units = []
        for n in range(datagrams):
            header = (
                bytes([0x80, 0x21])
                + (0x3B6C + n & 0xFFFF).to_bytes(2, "big")
                + (n * 3003).to_bytes(4, "big")
                + bytes.fromhex("66a20abb")
            )
            units.append(header + ts[n * 7 * 188 : (n + 1) * 7 * 188])
        return b"".join(u for n, u in enumerate(units) if n not in skip), [
            u for n, u in enumerate(units) if n not in skip
        ]

    def feed_chunked(self, data: bytes, deframer, seed: int = 3) -> list[bytes]:
        rng, out, pos = random.Random(seed), [], 0
        while pos < len(data):
            size = rng.randint(1, 6000)
            out += deframer.feed(data[pos : pos + size])
            pos += size
        return out

    def test_rtp_framing_is_detected_and_stripped_exactly(self) -> None:
        from streamscope.analyzer import SrtDeframer

        data, units = self.rtp_stream(600)
        deframer = SrtDeframer()
        out = self.feed_chunked(data, deframer)
        self.assertEqual(deframer.mode, "rtp")
        self.assertEqual(out, units[: len(out)])
        self.assertGreaterEqual(len(out), len(units) - 1)
        self.assertEqual(deframer.resyncs, 0)

    def test_rtp_over_srt_has_no_false_errors_and_counts_real_loss(self) -> None:
        from streamscope.analyzer import SrtDeframer

        data, _ = self.rtp_stream(600, skip={300})
        plain, rtp = TsAnalyzer(), TsAnalyzer()
        aligner, deframer = TsAligner(), SrtDeframer()
        for i in range(0, len(data), 4000):
            plain.feed_datagram(aligner.feed(data[i : i + 4000]))
            for unit in deframer.feed(data[i : i + 4000]):
                rtp.feed_datagram(unit)
        self.assertGreater(
            aligner.resyncs, 500
        )  # what the previous build reported as TS_sync_loss
        self.assertEqual((deframer.resyncs, rtp.sync_errors, rtp.rtp_loss), (0, 0, 1))
        self.assertEqual(set(rtp.pid_packets), {0x100, 0x101})

    def test_plain_ts_over_srt_still_works(self) -> None:
        from streamscope.analyzer import SrtDeframer

        data = ts_packets(5000)
        deframer = SrtDeframer()
        out = b"".join(self.feed_chunked(data, deframer))
        self.assertEqual(deframer.mode, "ts")
        self.assertEqual(out, data[: len(out)])
        self.assertGreaterEqual(len(out), len(data) - 2 * 188)

    def test_rtp_resync_after_garbage(self) -> None:
        from streamscope.analyzer import SrtDeframer

        data, units = self.rtp_stream(100)
        cut = sum(len(u) for u in units[:50])
        deframer = SrtDeframer()
        out = self.feed_chunked(
            data[:cut] + b"\x00garbage\x47\x47" + data[cut:], deframer
        )
        self.assertEqual(deframer.mode, "rtp")
        self.assertEqual(deframer.resyncs, 1)
        self.assertEqual(out, units[: len(out)])


FAKE_FFMPEG = """#!/usr/bin/env python3
import os, sys, time
state = os.environ["FAKE_STATE"]
runs = int(open(state).read()) if os.path.exists(state) else 0
open(state, "w").write(str(runs + 1))
mode = os.environ.get("FAKE_MODE", "exit")
sys.stderr.write("x" * 70000 + "\\n")  # more than a pipe buffer: blocks forever unless the parent drains stderr
sys.stderr.flush()
packet = bytes([0x47, 0x01, 0x00, 0x10]) + bytes(184)
for i in range(400):
    sys.stdout.buffer.write(bytes([0x47, 0x01, 0x00, 0x10 | (i & 15)]) + bytes(184)); sys.stdout.flush()
    time.sleep(0.002)
if mode == "stall":
    time.sleep(3600)
sys.stderr.write("Connection to source lost\\n")
sys.exit(1)
"""


class SrtReconnectTests(unittest.TestCase):
    def run_worker(self, mode: str, seconds: float):
        import streamscope.monitor as monitor

        directory = tempfile.mkdtemp()
        tool = Path(directory) / "ffmpeg"
        tool.write_text(FAKE_FFMPEG)
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        old_path, old_stall, old_backoff = (
            os.environ["PATH"],
            monitor.SRT_STALL_S,
            monitor.SRT_BACKOFF_S,
        )
        old_tool = monitor.SRT_TOOL
        os.environ.update(
            PATH=f"{directory}:{old_path}",
            FAKE_STATE=str(Path(directory) / "runs"),
            FAKE_MODE=mode,
        )
        monitor.SRT_STALL_S, monitor.SRT_BACKOFF_S, monitor.SRT_TOOL = (
            1.5,
            (0.2,),
            "ffmpeg",
        )
        store = Store(Path(directory) / "t.db")
        worker = StreamWorker(
            StreamConfig(id="s", name="s", url="srt://127.0.0.1:1"),
            store,
            Path(directory),
        )
        try:
            worker.start()
            time.sleep(seconds)
            worker.stop()
            worker.join(5)
            runs = int((Path(directory) / "runs").read_text())
            return worker, runs, store.rows("alarms")
        finally:
            os.environ["PATH"] = old_path
            monitor.SRT_STALL_S, monitor.SRT_BACKOFF_S, monitor.SRT_TOOL = (
                old_stall,
                old_backoff,
                old_tool,
            )
            store.db.close()
            shutil.rmtree(directory)

    def test_exit_is_reconnected_and_stderr_drained(self) -> None:
        worker, runs, alarms = self.run_worker("exit", 4)
        self.assertGreaterEqual(
            runs, 2
        )  # the fake writes >64 KiB to stderr first: it only gets this far if drained
        self.assertGreaterEqual(worker.reconnects, 1)
        self.assertGreater(worker.analyzer.packets, 400)
        reconnect = [a for a in alarms if a["code"] == "INPUT_RECONNECT"]
        self.assertTrue(reconnect)
        self.assertTrue(
            any("Connection to source lost" in row["message"] for row in reconnect)
            or any("no data for" in row["message"] for row in reconnect)
        )
        self.assertFalse(worker.is_alive())

    def test_stalled_input_is_restarted(self) -> None:
        worker, runs, alarms = self.run_worker("stall", 5)
        self.assertGreaterEqual(runs, 2)
        self.assertTrue(
            any(
                "no data for" in a["message"]
                for a in alarms
                if a["code"] == "INPUT_RECONNECT"
            )
        )


class PidAlarmTests(unittest.TestCase):
    def test_errors_are_raised_per_pid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            worker = StreamWorker(
                StreamConfig(id="w", name="w", url="udp://127.0.0.1:1"),
                store,
                Path(directory),
            )
            worker.last_packet_at = time.time()
            previous = worker.analyzer.snapshot()
            for cc in (0, 1, 5):
                worker.analyzer.feed_packet(
                    bytes([0x47, 0x01, 0x00, 0x10 | cc]) + bytes(184)
                )
            for cc in (0, 3):
                worker.analyzer.feed_packet(
                    bytes([0x47, 0x01, 0x01, 0x10 | cc]) + bytes(184)
                )
            current = {
                **worker.analyzer.snapshot(),
                "bitrate_bps": 0,
                "loss_ts_packets": 0,
            }
            worker._check_alarms(previous, current)
            rows = {(r["code"], r["pid"]): r for r in store.rows("alarms")}
            self.assertIn(("CC_ERROR", 0x100), rows)
            self.assertIn(("CC_ERROR", 0x101), rows)
            self.assertIn("PID 256 (0x0100)", rows[("CC_ERROR", 0x100)]["message"])
            facets = store.alarm_facets()
            self.assertEqual({p["pid"] for p in facets["pids"]}, {0x100, 0x101})
            now = time.time()
            base = {"since": now - 60, "until": now + 60}
            self.assertEqual(len(store.alarm_list({**base, "pid": 0x101})), 1)
            self.assertEqual(
                {(r["code"], r["pid"]) for r in store.alarm_summary(base)},
                {("CC_ERROR", 0x100), ("CC_ERROR", 0x101)},
            )
            store.db.close()

    def test_alarm_filters_compare_selected_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            for stream, code in (("main", "CC_ERROR"), ("main", "PCR_ERROR"), ("backup", "CC_ERROR"), ("other", "CC_ERROR")):
                store.alarm(stream, 2, code, "x", timestamp=1000.0)
            base = {"since": 990.0, "until": 1010.0, "stream_ids": ["main", "backup"]}
            self.assertEqual({r["stream_id"] for r in store.alarm_list(base)}, {"main", "backup"})
            self.assertEqual(len(store.alarm_summary(base)), 3)
            timeline = store.alarm_timeline(base, 10)
            self.assertEqual(
                sorted((r["stream_id"], r["code"], r["count"]) for r in timeline),
                [("backup", "CC_ERROR", 1), ("main", "CC_ERROR", 1), ("main", "PCR_ERROR", 1)],
            )
            self.assertEqual(len(store.alarm_list({**base, "stream_ids": [], "stream_id": "other"})), 1)
            store.db.close()


class OptionalBitrateTests(unittest.TestCase):
    def test_zero_expected_bitrate_disables_only_bitrate_alarm(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            worker = StreamWorker(
                StreamConfig(
                    id="test",
                    name="Test",
                    url="udp://127.0.0.1:1234",
                    expected_bitrate_bps=0,
                ),
                store,
                Path(directory),
            )
            worker.last_packet_at = time.time()
            previous = worker.analyzer.snapshot()
            current = {**previous, "bitrate_bps": 20_000_000, "loss_ts_packets": 0}
            worker._check_alarms(previous, current)
            self.assertNotIn("BITRATE", {row["code"] for row in store.rows("alarms")})
            self.assertEqual(worker.config.expected_bitrate_bps, 0)
            store.db.close()

    def test_multi_type_filter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            for priority, code in (
                (1, "CC_ERROR"),
                (1, "NO_SIGNAL"),
                (2, "PTS_ERROR"),
                (3, "BITRATE"),
                (3, "PCR_JITTER"),
            ):
                store.alarm("a", priority, code, code)
            now = time.time()
            codes = lambda **f: sorted(
                r["code"]
                for r in store.alarm_list({"since": now - 60, "until": now + 60, **f})
            )
            self.assertEqual(codes(priorities=[1]), ["CC_ERROR", "NO_SIGNAL"])
            self.assertEqual(
                codes(codes=["PTS_ERROR", "BITRATE"]), ["BITRATE", "PTS_ERROR"]
            )
            self.assertEqual(
                codes(priorities=[1], codes=["BITRATE"]),
                ["BITRATE", "CC_ERROR", "NO_SIGNAL"],
            )
            self.assertEqual(len(codes()), 5)
            store.db.close()


class HistoryWindowTests(unittest.TestCase):
    def test_explicit_bounds_and_legacy_seconds(self) -> None:
        from streamscope.app import history_window

        self.assertEqual(history_window({"since": "120", "until": "180"}), (120, 180))
        self.assertEqual(history_window({"until": "3600", "seconds": "60"}), (3540, 3600))
        for values in ({"since": "nan"}, {"since": "1", "until": "1"},
                       {"since": "1", "until": "9999999"}):
            with self.assertRaises(ValueError):
                history_window(values)

    def test_long_range_aggregation_and_persistent_srt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "history.db")
            for stamp, rtt in ((120, 5), (121, 15), (180, 20)):
                store.pid_metrics("a", stamp, {256: rtt * 1000})
                store.srt_metric("a", {"t": stamp, "connected": True, "rtt_ms": rtt,
                                      "packetsUnique": 100, "packetsLost": 2})
            pids = store.pid_rows("a", 120, 180, 300)
            self.assertEqual(len(pids), 1)
            self.assertAlmostEqual(pids[0]["bitrate"], 40000 / 3)
            rows = store.srt_history("a", 120, 179, 60)
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["rtt_ms"], rows[0]["rtt_min_ms"], rows[0]["rtt_max_ms"], rows[0]["packetsLost"]), (10, 5, 15, 4))
            store.db.close()
            store = Store(Path(directory) / "history.db")
            self.assertEqual(len(store.srt_history("a", 120, 180, 60)), 2)
            self.assertEqual(store.delete_stream_history("a")["deleted"]["srt_metrics"], 2)
            store.db.close()


class BitrateGraphTests(unittest.TestCase):
    def test_packet_backlog_uses_arrival_time_not_drain_time(self) -> None:
        self.assertEqual(_rate_interval(100.0, 104.0, 0.2), 4.0)
        self.assertAlmostEqual(8_000_000 / _rate_interval(100.0, 104.0, 0.2), 2_000_000)
        self.assertEqual(_rate_interval(0.0, 100.0, 0.5), 0.5)
        self.assertEqual(_rate_interval(10.0, 10.0, 0.5), 0.5)

    def test_application_read_time_does_not_inflate_bitrate(self) -> None:
        self.assertEqual(
            _rate_interval(100.0, 100.02, 1.0, use_arrival_time=False), 1.0
        )
        self.assertEqual(_rate_interval(100.0, 104.0, 1.0, use_arrival_time=True), 4.0)

    def test_sporadic_unreferenced_pids_are_merged(self) -> None:
        names = {0: "PAT", 256: "H.264/AVC video"}
        samples = [
            {"t": i, "ts": 1, "pids": {256: 5e6, 0: 15040, 777: 1e6}} for i in range(10)
        ]
        samples[3]["pids"].update({1234: 1504, 4321: 1504})
        result = condense_pids(samples, names, 1)
        self.assertEqual(
            set().union(*(s["pids"] for s in result["samples"])), {0, 256, -1}
        )
        self.assertEqual(result["samples"][3]["pids"][-1], 1_003_008)
        self.assertEqual(result["other_pids"], [777, 1234, 4321])
        self.assertIn("3 unlisted", result["names"][-1])


class SpreadsheetTests(unittest.TestCase):
    def test_excel_formats_round_trip_all_settings_as_values(self) -> None:
        from dataclasses import asdict
        from streamscope.spreadsheets import read_inputs, write_inputs

        expected = asdict(
            StreamConfig(
                id="one",
                name="=not a formula",
                url="srt://127.0.0.1:9000?streamid=a%26b",
                enabled=False,
                srt_latency_ms=250,
                expected_bitrate_bps=20_000_000,
            )
        )
        for format in ("xls", "xlsx"):
            with self.subTest(format=format):
                rows = read_inputs(write_inputs([expected], format))
                self.assertEqual(asdict(StreamConfig(**rows[0])), expected)

    def test_spreadsheet_rejects_bad_headers_values_and_formulas(self) -> None:
        import io
        import openpyxl
        from streamscope.spreadsheets import read_inputs

        def workbook(rows):
            output = io.BytesIO()
            book = openpyxl.Workbook()
            for row in rows:
                book.active.append(row)
            book.save(output)
            book.close()
            return output.getvalue()

        for rows, message in (
            ([["id", "name"], ["a", "A"]], "required columns"),
            (
                [
                    ["id", "name", "url", "enabled"],
                    ["a", "A", "udp://239.1.1.1:5000", "maybe"],
                ],
                "TRUE or FALSE",
            ),
            (
                [["id", "name", "url"], ["a", "=1+1", "udp://239.1.1.1:5000"]],
                "formulas",
            ),
            (
                [
                    ["id", "name", "url", "srt_latency_ms"],
                    ["a", "A", "srt://127.0.0.1:9000", 20.5],
                ],
                "whole number",
            ),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(
                ValueError, message
            ):
                read_inputs(workbook(rows))
        for bad in (b"", b"not an Excel file", b"x" * ((2 << 20) + 1)):
            with self.assertRaises(ValueError):
                read_inputs(bad)

    def test_health_collects_real_resources_and_stops(self) -> None:
        from streamscope.health import HealthSampler

        with tempfile.TemporaryDirectory() as directory:
            sampler = HealthSampler({"Captures": Path(directory) / "not-created"})
            sample = sampler.collect()
            self.assertGreater(sample["cpu"]["cores"], 0)
            self.assertGreater(sample["memory"]["total_bytes"], 0)
            self.assertGreater(sample["disks"][0]["free_bytes"], 0)
            sampler.start()
            sampler.stop()
            self.assertFalse(sampler.thread.is_alive())

    def test_health_events_history_and_crash_detection(self) -> None:
        from streamscope.health import HealthSampler
        from streamscope.store import Store

        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            paths = {"Captures": Path(directory)}
            first = HealthSampler(paths, store)
            first._service_start()  # never stopped: simulates a crash or SIGKILL
            second = HealthSampler(paths, store)
            second._service_start()
            codes = [e["code"] for e in store.health_events(0)]
            self.assertIn("SERVICE_CRASH", codes)
            self.assertEqual(codes.count("SERVICE_START"), 2)
            # Threshold hysteresis: enters after the streak, logs once, recovers below the lower limit.
            for value in (95, 95, 95, 95, 85, 70):
                second._threshold(
                    "HIGH_CPU", value, 90, 80, 3, "warning", "host", "cpu {value:.0f}%"
                )
            codes = [e["code"] for e in store.health_events(0)]
            self.assertEqual(codes.count("HIGH_CPU"), 1)
            self.assertEqual(codes.count("HIGH_CPU_OK"), 1)
            # Counter events aggregate within the interval instead of flooding the log.
            second._counter(
                "KERNEL_UDP_DROPS", 5, "critical", "kernel", "{count} drops"
            )
            second._counter(
                "KERNEL_UDP_DROPS", 7, "critical", "kernel", "{count} drops"
            )
            drops = [
                e for e in store.health_events(0) if e["code"] == "KERNEL_UDP_DROPS"
            ]
            self.assertEqual([e["message"] for e in drops], ["5 drops"])
            self.assertEqual(second.pending["KERNEL_UDP_DROPS"], 7)
            # Receiver alarms join the event list with a health severity.
            store.alarm("tsn", 1, "RECEIVER_RESTART", "receiver exited")
            store.alarm("tsn", 2, "PACKET_LOSS", "content issue, not host health")
            merged = store.health_events(0)
            self.assertEqual(merged[0]["code"], "RECEIVER_RESTART")
            self.assertEqual(merged[0]["severity"], "critical")
            self.assertNotIn("PACKET_LOSS", [e["code"] for e in merged])
            store.host_metric(
                {
                    "t": time.time(),
                    "cpu": 10,
                    "app_cpu": 2,
                    "memory": 40,
                    "app_memory": 3,
                    "swap": 0,
                    "load1": 1.5,
                }
            )
            series = store.host_series(0, 60)
            self.assertEqual(series[0]["cpu"], 10)
            self.assertEqual(series[0]["app_cpu"], 2)
            second.stop()
            self.assertEqual(
                store.last_event(("SERVICE_START", "SERVICE_STOP"))["code"],
                "SERVICE_STOP",
            )
            store.retention_days = 0
            store.prune()
            self.assertEqual(store.health_events(0), [])


class InputEditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.config = root / "config.json"
        self.config.write_text(
            json.dumps(
                {
                    "capture_dir": str(root / "c"),
                    "database": str(root / "t.db"),
                    "streams": [
                        {
                            "id": "a",
                            "name": "A",
                            "url": "udp://127.0.0.1:47001",
                            "enabled": False,
                        },
                        {
                            "id": "b",
                            "name": "B",
                            "url": "udp://127.0.0.1:47002",
                            "enabled": False,
                        },
                    ],
                }
            )
        )
        self.manager = MonitorManager(self.config)

    def tearDown(self) -> None:
        self.manager.stop()
        self.manager.store.db.close()
        self.directory.cleanup()

    def test_edit_keeps_unspecified_fields_and_order(self) -> None:
        self.manager.save_stream(
            {
                "id": "a",
                "name": "A",
                "url": "udp://127.0.0.1:47001",
                "enabled": False,
                "df_limit_ms": 80,
            }
        )
        self.manager.save_stream(
            {
                "id": "a",
                "name": "Renamed",
                "url": "udp://127.0.0.1:47003",
                "enabled": False,
            }
        )
        saved = json.loads(self.config.read_text())["streams"]
        self.assertEqual([s["id"] for s in saved], ["a", "b"])
        self.assertEqual(
            (saved[0]["name"], saved[0]["url"], saved[0]["df_limit_ms"]),
            ("Renamed", "udp://127.0.0.1:47003", 80),
        )

    def test_import_preview_apply_and_revision(self) -> None:
        rows = [
            {"id": "a", "name": "Updated", "url": "udp://127.0.0.1:47001"},
            {
                "id": "c",
                "name": "Added",
                "url": "srt://127.0.0.1:9000",
                "enabled": False,
                "srt_latency_ms": 250,
            },
        ]
        before = self.config.read_text()
        preview = self.manager.import_streams(rows)
        self.assertEqual(preview["errors"], [])
        self.assertEqual(
            [item["action"] for item in preview["changes"]], ["update", "add"]
        )
        self.assertEqual(self.config.read_text(), before)
        self.assertTrue(
            self.manager.import_streams(rows, True, preview["revision"])["applied"]
        )
        saved = json.loads(self.config.read_text())["streams"]
        self.assertEqual([item["id"] for item in saved], ["a", "b", "c"])
        self.assertEqual(saved[0]["name"], "Updated")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.manager.import_streams(rows, True, preview["revision"])

    def test_import_bad_row_duplicate_and_limit_make_no_changes(self) -> None:
        before = self.config.read_text()
        rows = [
            {"id": "a", "name": "Changed", "url": "udp://127.0.0.1:47001"},
            {"id": "c", "name": "Invalid", "url": "udp://127.0.0.1"},
        ]
        preview = self.manager.import_streams(rows)
        self.assertTrue(preview["errors"])
        self.assertFalse(
            self.manager.import_streams(rows, True, preview["revision"])["applied"]
        )
        self.assertEqual(self.config.read_text(), before)
        self.assertTrue(self.manager.import_streams([rows[0], rows[0]])["errors"])
        many = [
            {
                "id": f"new-{number}",
                "name": "New",
                "url": "udp://127.0.0.1:47001",
                "enabled": False,
            }
            for number in range(9)
        ]
        self.assertEqual(self.manager.import_streams(many)["errors"], [])
        self.assertEqual(self.config.read_text(), before)

    def test_import_unchanged_legacy_value_does_not_restart_input(self) -> None:
        from streamscope.spreadsheets import read_inputs, write_inputs

        self.manager.settings["streams"][0]["expected_bitrate_bps"] = 20
        rows = read_inputs(write_inputs(self.manager.settings["streams"]))
        preview = self.manager.import_streams(rows)
        self.assertEqual(preview["errors"], [])
        self.assertEqual(
            [item["action"] for item in preview["changes"]], ["unchanged", "unchanged"]
        )

    def test_import_and_health_http_endpoints(self) -> None:
        import threading
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        from streamscope.app import ApiHandler
        from streamscope.spreadsheets import read_inputs

        class Handler(ApiHandler):
            pass

        Handler.manager = self.manager
        self.manager.start()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def request(method, path, body=None):
            connection.request(method, path, body)
            response = connection.getresponse()
            return response.status, response.read()

        try:
            status, body = request("GET", "/")
            self.assertEqual(status, 200)
            self.assertIn(b"<title>StreamInsight</title>", body)
            self.assertIn(b"<h1 class=\"brand-name\">StreamInsight</h1", body)
            self.assertNotIn(b"StreamScope", body)
            status, body = request("GET", "/app.js")
            self.assertEqual(status, 200)
            self.assertIn(b"streamscope.alarmFilters", body)
            self.assertIn(b"streaminsight-inputs.", body)
            status, body = request("GET", "/styles.css")
            self.assertEqual(status, 200)
            self.assertIn(b"--brand: #ffdb1c", body)
            status, workbook = request("GET", "/api/inputs/export")
            self.assertEqual(status, 200)
            self.assertEqual(len(read_inputs(workbook)), 2)
            status, body = request("POST", "/api/inputs/import", workbook)
            self.assertEqual(status, 200)
            preview = json.loads(body)
            self.assertEqual(preview["errors"], [])
            payload = {"rows": preview["rows"], "revision": preview["revision"]}
            self.assertEqual(
                request("POST", "/api/inputs/apply", json.dumps(payload))[0], 400
            )
            payload["confirmation"] = "IMPORT"
            status, body = request("POST", "/api/inputs/apply", json.dumps(payload))
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["applied"])
            self.assertEqual(request("POST", "/api/inputs/import", b"invalid")[0], 400)
            self.assertEqual(request("GET", "/api/inputs/export?format=csv")[0], 400)
            self.manager.health_sampler.latest = self.manager.health_sampler.collect()
            status, body = request("GET", "/api/health")
            self.assertEqual(status, 200)
            report = json.loads(body)
            self.assertEqual(report["inputs"]["configured"], 2)
            self.assertGreater(report["memory"]["available_bytes"], 0)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join()

    def test_import_blocks_busy_inputs_and_rolls_back_failed_save(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        rows = [{"id": "a", "name": "Changed", "url": "udp://127.0.0.1:47001"}]
        self.manager.workers["a"] = SimpleNamespace(
            recording={"name": "active.ts"}, trigger=None
        )
        try:
            self.assertTrue(self.manager.import_streams(rows)["errors"])
        finally:
            self.manager.workers.pop("a")
        preview = self.manager.import_streams(rows)
        before = self.config.read_text()
        with patch.object(
            self.manager, "_write_config", side_effect=OSError("disk full")
        ):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.manager.import_streams(rows, True, preview["revision"])
        self.assertEqual(self.config.read_text(), before)
        self.assertEqual(self.manager.settings["streams"][0]["name"], "A")

    def test_enable_disable(self) -> None:
        self.assertEqual(
            self.manager.set_enabled("a", True)["status"] in ("starting", "running"),
            True,
        )
        self.assertIn("a", self.manager.workers)
        self.assertEqual(self.manager.set_enabled("a", False)["status"], "disabled")
        self.assertNotIn("a", self.manager.workers)
        self.assertFalse(json.loads(self.config.read_text())["streams"][0]["enabled"])
        with self.assertRaises(ValueError):
            self.manager.set_enabled("missing", True)

    def test_capture_download_originals_ranges_and_path_safety(self) -> None:
        import threading
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        from urllib.parse import urlencode
        from streamscope.app import ApiHandler

        root = self.manager.capture_dir
        root.mkdir()
        source = root / "sample.ts"
        source.write_bytes(b"\x47" + bytes(187))
        with self.assertRaisesRegex(ValueError, "No original PCAP"):
            self.manager.capture_download(str(source), "pcap")
        pcap = source.with_suffix(".pcap")
        pcap.write_bytes(b"original-pcap-data")
        self.assertEqual(
            self.manager.capture_download(str(source), "pcap"), pcap.resolve()
        )
        outside = Path(self.directory.name) / "outside.ts"
        outside.write_bytes(b"private")
        with self.assertRaisesRegex(ValueError, "outside"):
            self.manager.capture_download(str(outside), "ts")
        self.assertTrue(self.manager.list_media()[0]["pcap_available"])

        class Handler(ApiHandler):
            pass

        Handler.manager = self.manager
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            for format, expected in (
                ("ts", source.read_bytes()),
                ("pcap", pcap.read_bytes()),
            ):
                path = "/api/capture/download?" + urlencode(
                    {"path": str(source), "format": format}
                )
                connection.request("GET", path, headers={"Range": "bytes=0-7"})
                response = connection.getresponse()
                self.assertEqual(response.status, 206)
                self.assertIn("attachment", response.getheader("Content-Disposition"))
                self.assertEqual(response.read(), expected[:8])
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join()

    def test_capture_details_upload_edit_and_delete(self) -> None:
        import threading
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        from urllib.parse import quote
        from streamscope.app import ApiHandler
        from streamscope.monitor import clean_capture_meta

        self.assertEqual(
            clean_capture_meta({"title": " A\x00B ", "description": "x\r\ny\x07"}),
            {"title": "AB", "reference": "", "description": "x\ny"},
        )
        with self.assertRaisesRegex(ValueError, "title is longer"):
            clean_capture_meta({"title": "x" * 121})

        class Handler(ApiHandler):
            pass

        Handler.manager = self.manager
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def request(method, path, body=b"", headers=None):
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")

        try:
            data = b"\x47" + bytes(187)
            status, body = request(
                "POST",
                "/api/upload",
                data,
                {
                    "X-Filename": "probe.ts",
                    "X-Capture-Title": quote("Encoder B \u2013 caf\u00e9"),
                    "X-Capture-Reference": quote("INC-42"),
                    "X-Capture-Description": quote("line 1\nline 2"),
                },
            )
            self.assertEqual(status, 201)
            path = body["path"]
            meta = next(f for f in self.manager.list_media() if f["path"] == path)["meta"]
            self.assertEqual(
                (meta["title"], meta["reference"], meta["description"], meta["source"]),
                ("Encoder B \u2013 caf\u00e9", "INC-42", "line 1\nline 2", "Uploaded file"),
            )
            analysis = self.manager.store.rows("analyses")[0]
            self.assertEqual(analysis["capture"]["title"], "Encoder B \u2013 caf\u00e9")
            status, body = request(
                "POST", "/api/capture/meta",
                json.dumps({"path": path, "title": "Renamed", "description": ""}),
            )
            self.assertEqual((status, body["title"], body["reference"]), (200, "Renamed", ""))
            self.assertEqual(body["source"], "Uploaded file")  # editing keeps the origin
            status, body = request(
                "POST", "/api/capture/meta", json.dumps({"path": path, "reference": "x" * 65})
            )
            self.assertEqual(status, 400)
            outside = Path(self.directory.name) / "outside.ts"
            outside.write_bytes(data)
            status, _ = request(
                "POST", "/api/capture/meta", json.dumps({"path": str(outside), "title": "x"})
            )
            self.assertEqual(status, 400)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join()
        capture = self.manager.capture_dir / "rec.ts"
        capture.write_bytes(data)
        self.manager.set_capture_meta(capture, {"title": "Recording"})
        self.manager.delete_capture(capture)
        self.assertNotIn(str(capture.resolve()), self.manager.store.capture_meta())

    def test_validation(self) -> None:
        for bad, message in (
            ({"expected_bitrate_bps": 20}, "unit mistake"),
            ({"url": "http://x"}, "scheme"),
            ({"capture_seconds": 5}, "rolling capture"),
            ({"bogus": 1}, "unknown input setting"),
        ):
            with self.assertRaisesRegex(ValueError, message):
                self.manager.save_stream({"id": "a", **bad})
        self.manager.save_stream({"id": "a", "expected_bitrate_bps": 20_000_000})

    def test_legacy_bad_value_does_not_block_toggling(self) -> None:
        self.manager.settings["streams"][1][
            "expected_bitrate_bps"
        ] = 20  # saved by an older version
        self.assertEqual(self.manager.set_enabled("b", False)["status"], "disabled")
        with self.assertRaisesRegex(ValueError, "unit mistake"):
            self.manager.save_stream({"id": "b", "expected_bitrate_bps": 20})

    def test_srt_latency_validation(self) -> None:
        for bad in (5, 70000, "200", 1.5):
            with self.assertRaisesRegex(ValueError, "SRT latency"):
                self.manager.save_stream({"id": "a", "srt_latency_ms": bad})
        for good in (0, 20, 1500):
            self.manager.save_stream({"id": "a", "srt_latency_ms": good})
        self.assertEqual(
            json.loads(self.config.read_text())["streams"][0]["srt_latency_ms"], 1500
        )

    def test_delete_history_of_one_input_only(self) -> None:
        store, row = self.manager.store, dict.fromkeys(
            (
                "bitrate_bps",
                "packets",
                "cc_errors",
                "tei_errors",
                "sync_errors",
                "rtp_loss",
                "pcr_interval_max_ms",
            ),
            0,
        )
        for stream_id in ("a", "b"):
            for _ in range(7):
                store.metric(stream_id, row)
                store.alarm(stream_id, 1, "CC_ERROR", "x")
            store.pid_metrics(stream_id, time.time(), {256: 1e6, 257: 1e5})
            store.scte35(stream_id, {"command": "splice_null"})
        result = store.delete_stream_history("a", batch=3)
        self.assertEqual(
            result["deleted"],
            {"metrics": 7, "pid_metrics": 2, "alarms": 7, "scte35": 1, "srt_metrics": 0},
        )
        self.assertEqual(
            len(store.rows("metrics", "a"))
            + len(store.rows("alarms", "a"))
            + len(store.rows("scte35", "a")),
            0,
        )
        self.assertEqual(
            (
                len(store.rows("metrics", "b")),
                len(store.rows("alarms", "b")),
                len(store.rows("scte35", "b")),
            ),
            (7, 7, 1),
        )
        self.assertEqual(
            self.manager.delete_stream_history("b")["deleted"]["alarms"], 7
        )
        with self.assertRaisesRegex(ValueError, "unknown input"):
            self.manager.delete_stream_history("missing")


class PidStatsTests(unittest.TestCase):
    def test_min_avg_max_counts_missing_seconds_as_zero(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            worker = StreamWorker(
                StreamConfig(id="p", name="p", url="udp://127.0.0.1:1"),
                store,
                Path(directory),
            )
            now = time.time()
            for i, (ts, video, scte) in enumerate(
                ((10e6, 9e6, 0), (12e6, 11e6, 1504), (8e6, 7e6, 0))
            ):
                pids = {256: video} | ({500: scte} if scte else {})
                worker.history.append({"t": now - 3 + i, "ts": ts, "pids": pids})
            stats = worker.pid_stats(60)
            self.assertEqual(stats["samples"], 3)
            self.assertEqual(
                (
                    stats["ts"]["min"],
                    stats["ts"]["avg"],
                    stats["ts"]["max"],
                    stats["ts"]["now"],
                ),
                (8e6, 10e6, 12e6, 8e6),
            )
            rows = {row["pid"]: row for row in stats["pids"]}
            self.assertEqual([row["pid"] for row in stats["pids"]], [256, 500])
            self.assertEqual(
                (rows[500]["min"], rows[500]["max"], rows[500]["now"]), (0, 1504, 0)
            )
            self.assertAlmostEqual(rows[500]["avg"], 1504 / 3)
            store.db.close()


FAKE_SLT = """#!/usr/bin/env python3
import json, os, sys, time
open(os.environ["FAKE_ARGS"], "w").write(json.dumps(sys.argv[1:]))
stats = open(next(a.split(":", 1)[1] for a in sys.argv if a.startswith("-statsout:")), "w")
unique = lost = dropped = 0
for i in range(250):
    sys.stdout.buffer.write(bytes([0x47, 0x01, 0x00, 0x10 | (i & 15)]) + bytes(184)); sys.stdout.flush()
    unique += 10; lost += 1 if i % 5 == 0 else 0; dropped += 1 if i == 200 else 0
    if i % 10 == 0 or i == 249:
        stats.write(json.dumps({"sid": 7, "link": {"rtt": 40.0, "bandwidth": 100.0},
            "recv": {"packets": unique, "packetsUnique": unique, "packetsLost": lost, "packetsDropped": dropped,
                     "packetsRetransmitted": lost, "packetsBelated": 0, "bytes": unique * 1316, "mbitRate": 20.0,
                     "msBuf": 180, "msTsbPdDelay": 200}}) + "\\n"); stats.flush()
    time.sleep(0.01)
time.sleep(1.5)
"""


class SrtLinkStatsTests(unittest.TestCase):
    def test_latency_is_written_in_the_receiver_units(self) -> None:
        from urllib.parse import parse_qs, urlparse
        from streamscope.monitor import srt_url

        url = "srt://10.0.0.1:9000?latency=5&streamid=a%26b&mode=caller"
        self.assertEqual(srt_url(url, 0, False), url)
        for microseconds, expected in ((False, "300"), (True, "300000")):
            query = parse_qs(urlparse(srt_url(url, 300, microseconds)).query)
            self.assertEqual(
                (query["latency"], query["streamid"], query["mode"]),
                ([expected], ["a&b"], ["caller"]),
            )
        legacy = "srt://10.0.0.1:9000?latency=200000"  # FFmpeg microseconds
        self.assertEqual(srt_url(legacy, 0, False), "srt://10.0.0.1:9000?latency=200")
        self.assertEqual(srt_url(legacy, 0, True), legacy)

    def test_cumulative_counters_become_interval_deltas_and_verdicts(self) -> None:
        from streamscope.srtstats import SrtStats

        stats = SrtStats()
        report = lambda sid, unique, lost, dropped: {
            "sid": sid,
            "link": {"rtt": 30.0},
            "recv": {
                "packetsUnique": unique,
                "packets": unique,
                "packetsLost": lost,
                "packetsDropped": dropped,
                "msTsbPdDelay": 200,
            },
        }
        stats.feed(report(1, 1000, 0, 0))
        stats.tick(time.time())
        stats.feed(report(1, 3000, 5, 0))
        self.assertEqual(stats.tick(time.time())["packetsLost"], 5)
        self.assertEqual(stats.report(0)["verdict"], "good")
        stats.feed(report(1, 4000, 5, 3))
        self.assertEqual(stats.tick(time.time())["packetsDropped"], 3)
        result = stats.report(0)
        self.assertEqual(
            (
                result["verdict"],
                result["last_60s"]["packetsDropped"],
                result["latency"]["recommended_ms"],
            ),
            ("bad", 3, 120),
        )
        stats.feed(report(2, 100, 0, 0))  # new connection: counters restart
        self.assertEqual(stats.tick(time.time())["packetsUnique"], 100)
        self.assertEqual(
            (
                stats.report(0)["connection"]["packetsUnique"],
                stats.report(0)["since_start"]["packetsUnique"],
            ),
            (100, 4100),
        )

    def test_latency_recommendation_follows_rtt_and_loss(self) -> None:
        from streamscope.srtstats import SrtStats, rtt_multiplier

        self.assertEqual(
            [rtt_multiplier(p) for p in (0, 1, 2, 5, 9, 20)], [3, 3, 4, 6, 8, 10]
        )
        stats = SrtStats()
        stats.feed(
            {
                "sid": 1,
                "link": {"rtt": 100.0},
                "recv": {"packetsUnique": 1000, "packetsLost": 20, "msTsbPdDelay": 120},
            }
        )
        stats.tick(time.time())
        result = stats.report(120)
        self.assertEqual(
            result["latency"]["recommended_ms"], 400
        )  # 1.96% loss -> 4x RTT
        self.assertTrue(
            any("below the recommended" in r["text"] for r in result["reasons"])
        )

    def test_srt_live_transmit_receiver_reports_link_statistics(self) -> None:
        import streamscope.monitor as monitor

        directory = tempfile.mkdtemp()
        tool = Path(directory) / "srt-live-transmit"
        tool.write_text(FAKE_SLT)
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        old_path, old_backoff, old_tool = (
            os.environ["PATH"],
            monitor.SRT_BACKOFF_S,
            monitor.SRT_TOOL,
        )
        os.environ.update(
            PATH=f"{directory}:{old_path}", FAKE_ARGS=str(Path(directory) / "args")
        )
        monitor.SRT_BACKOFF_S, monitor.SRT_TOOL = (30,), "auto"
        store = Store(Path(directory) / "t.db")
        worker = StreamWorker(
            StreamConfig(
                id="s",
                name="s",
                url="srt://127.0.0.1:9000?latency=1",
                srt_latency_ms=250,
            ),
            store,
            Path(directory),
        )
        try:
            worker.start()
            deadline = (
                time.time() + 20
            )  # first launch of a new executable can be slow (e.g. macOS Gatekeeper)
            while time.time() < deadline and not any(
                row["code"] == "INPUT_RECONNECT" for row in store.rows("alarms")
            ):
                time.sleep(0.2)
            args = json.loads((Path(directory) / "args").read_text())
            self.assertEqual(args[-2], "srt://127.0.0.1:9000?latency=250")
            self.assertIn("-f", args)
            self.assertEqual(worker.srt_tool, "srt-live-transmit")
            self.assertGreater(worker.analyzer.packets, 200)
            alarms = store.rows("alarms")
            self.assertIn("SRT_DROPPED", {row["code"] for row in alarms})
            self.assertTrue(
                any(
                    "closed by the peer" in row["message"]
                    for row in alarms
                    if row["code"] == "INPUT_RECONNECT"
                )
            )
            totals = worker.srt_stats.totals
            self.assertEqual(
                (
                    totals["packetsUnique"],
                    totals["packetsLost"],
                    totals["packetsDropped"],
                ),
                (2500, 50, 1),
            )
            self.assertTrue(worker.srt_report()["available"])
        finally:
            worker.stop()
            worker.join(5)
            os.environ["PATH"] = old_path
            monitor.SRT_BACKOFF_S, monitor.SRT_TOOL = old_backoff, old_tool
            store.db.close()
            shutil.rmtree(directory)


class ThumbnailTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed")
    def test_truncated_last_keyframe_uses_previous_complete_picture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "complete.ts"
            binary = shutil.which("ffmpeg")
            subprocess.run([binary, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=352x288:rate=25", "-t", "3", "-c:v", "libx264",
                            "-g", "25", "-keyint_min", "25", "-sc_threshold", "0",
                            "-f", "mpegts", str(path)], check=True, capture_output=True)
            raw = path.read_bytes()
            probe = subprocess.run([shutil.which("ffprobe"), "-v", "quiet", "-select_streams", "v:0",
                                    "-show_packets", "-show_entries", "packet=pos,flags", "-of", "json", str(path)],
                                   check=True, capture_output=True)
            packets = json.loads(probe.stdout)["packets"]
            key = [i for i, packet in enumerate(packets[:-1]) if "K" in packet.get("flags", "")][-1]
            end = ((int(packets[key]["pos"]) + int(packets[key + 1]["pos"])) // 2 // 188) * 188
            reference = subprocess.run([binary, "-hide_banner", "-loglevel", "error", "-threads", "2",
                                        "-i", str(path), "-map", "0:v:0", "-an", "-vf",
                                        "select=eq(key\\,1),scale=480:-2:flags=fast_bilinear", "-fps_mode", "passthrough",
                                        "-q:v", "7", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
                                       check=True, capture_output=True).stdout
            first = reference.find(b"\xff\xd8")
            second = reference.find(b"\xff\xd8", first + 2)
            expected_end = reference.find(b"\xff\xd9", second + 2)
            expected = reference[second:expected_end + 2]
            store = Store(Path(directory) / "test.db")
            worker = StreamWorker(StreamConfig(id="thumb", name="Thumb", url="udp://127.0.0.1:1"), store, Path(directory))
            worker.ring.append((time.time(), raw[:end]))
            worker._make_thumbnail()
            self.assertIsNotNone(worker.thumbnail(), worker.thumbnail_error)
            self.assertEqual(worker.thumbnail(), expected)
            store.db.close()

    def test_final_partial_keyframe_is_not_published(self) -> None:
        from streamscope.monitor import _complete_thumbnail

        first, last = b"\xff\xd8complete\xff\xd9", b"\xff\xd8partial\xff\xd9"
        line = lambda pts, key: f"[showinfo@out] pts: {pts} iskey:{key} type:I checksum:ABCDEF12"
        log = "\n".join((line(0, 1), line(1, 0), line(2, 1)))
        self.assertEqual(_complete_thumbnail(first + last, log), first)
        self.assertEqual(_complete_thumbnail(first + last, log + "\n" + line(3, 0)), last)
        with self.assertRaisesRegex(ValueError, "followed by another picture"):
            _complete_thumbnail(first, line(0, 1))
        with self.assertRaisesRegex(ValueError, "metadata"):
            _complete_thumbnail(first, log)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg not installed")
    def test_interlaced_thumbnail_matches_full_reference_decode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "interlaced.ts"
            binary = shutil.which("ffmpeg")
            subprocess.run([binary, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=352x288:rate=25", "-t", "5", "-c:v", "libx264",
                            "-flags", "+ilme+ildct", "-x264-params", "tff=1:open-gop=1:keyint=50",
                            "-f", "mpegts", str(path)], check=True, capture_output=True)
            store = Store(Path(directory) / "test.db")
            worker = StreamWorker(StreamConfig(id="thumb", name="Thumb", url="udp://127.0.0.1:1"), store, Path(directory))
            raw = path.read_bytes()
            for name, payload in (("complete", raw), ("mid-gop", raw[(len(raw) // 6 // 188) * 188:])):
                with self.subTest(buffer=name):
                    path.write_bytes(payload)
                    worker.ring.clear()
                    worker.ring.append((time.time(), payload))
                    worker.thumbnail_jpeg = None
                    worker._make_thumbnail()
                    reference = subprocess.run([binary, "-hide_banner", "-loglevel", "error", "-threads", "2",
                                                "-i", str(path), "-map", "0:v:0", "-an", "-sn", "-vf",
                                                "select=eq(key\\,1),scale=480:-2:flags=fast_bilinear", "-fps_mode", "passthrough",
                                                "-q:v", "7", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
                                               check=True, capture_output=True).stdout
                    start, end = reference.rfind(b"\xff\xd8"), reference.rfind(b"\xff\xd9")
                    self.assertIsNotNone(worker.thumbnail(), worker.thumbnail_error)
                    self.assertEqual(worker.thumbnail(), reference[start:end + 2])
            store.db.close()

    def test_thumbnail_decodes_references_and_keeps_previous_on_failure(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            worker = StreamWorker(StreamConfig(id="thumb", name="Thumb", url="udp://127.0.0.1:1"), store, Path(directory))
            worker.ring.append((time.time(), b"\x47" + bytes(187)))
            worker.thumbnail_jpeg = b"previous-clean-frame"
            failure = subprocess.CompletedProcess([], 1, b"", b"damaged frame")
            with patch("streamscope.monitor.shutil.which", side_effect=lambda name: "/bin/ffmpeg" if name == "ffmpeg" else None), patch("streamscope.monitor.subprocess.run", return_value=failure) as decode:
                worker._make_thumbnail()
            command = decode.call_args.args[0]
            self.assertNotIn("-skip_frame", command)
            self.assertIn("showinfo@out,select=eq(key\\,1),scale=480:-2:flags=fast_bilinear", command)
            self.assertEqual(command[command.index("-err_detect") + 1], "careful")
            self.assertEqual(worker.thumbnail(), b"previous-clean-frame")
            store.db.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg not installed")
    def test_spts_thumbnail_generates_and_mpts_is_rejected(self) -> None:
        from streamscope.analyzer import iter_ts_packets
        from streamscope.monitor import StreamConfig, StreamWorker

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spts.ts"
            subprocess.run(
                [
                    shutil.which("ffmpeg"),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=352x288:rate=25",
                    "-t",
                    "3",
                    "-c:v",
                    "libx264",
                    "-g",
                    "25",
                    "-f",
                    "mpegts",
                    str(path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            raw = path.read_bytes()
            worker = StreamWorker(
                StreamConfig(
                    id="t", name="T", url="udp://127.0.0.1:1", capture_seconds=10
                ),
                Store(Path(directory) / "t.db"),
                Path(directory),
            )
            worker.status = "running"
            for packet in iter_ts_packets(path):
                worker.analyzer.feed_packet(packet)
            now = time.time()
            worker.ring.append((now, raw))
            profile = worker.thumbnail_profile()
            self.assertTrue(profile["eligible"], profile)
            state = worker.request_thumbnail()
            deadline = time.time() + 20
            while worker.thumbnail() is None and time.time() < deadline:
                time.sleep(0.1)
            image = worker.thumbnail()
            self.assertIsNotNone(image, worker.thumbnail_error or state)
            self.assertTrue(image.startswith(b"\xff\xd8"))
            worker.analyzer.pat["programs"].append({"program_number": 999})
            self.assertEqual(
                worker.thumbnail_profile(),
                {"eligible": False, "reason": "MPTS: 2 programs"},
            )
            worker.store.db.close()

    def test_thumbnail_profile_requires_one_program_and_one_video(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            worker = StreamWorker(
                StreamConfig(id="x", name="X", url="udp://127.0.0.1:1234"),
                store,
                Path(directory),
            )
            self.assertEqual(
                worker.thumbnail_profile(),
                {"eligible": False, "reason": "Waiting for PAT"},
            )
            worker.analyzer.pat = {
                "programs": [{"program_number": 1}, {"program_number": 2}]
            }
            self.assertEqual(
                worker.thumbnail_profile(),
                {"eligible": False, "reason": "MPTS: 2 programs"},
            )
            worker.analyzer.pat = {"programs": [{"program_number": 1}]}
            self.assertEqual(
                worker.thumbnail_profile(),
                {"eligible": False, "reason": "Waiting for PMT"},
            )
            worker.analyzer.pmts[1] = {
                "streams": [
                    {
                        "pid": 256,
                        "kind": "video",
                        "stream_type_name": "H.264/AVC video",
                    },
                    {"pid": 257, "kind": "audio", "stream_type_name": "AC-3 audio"},
                ]
            }
            self.assertEqual(
                worker.thumbnail_profile(),
                {"eligible": True, "program": 1, "pid": 256, "name": "H.264/AVC video"},
            )
            worker.analyzer.pmts[1]["streams"].append(
                {"pid": 258, "kind": "video", "stream_type_name": "HEVC video"}
            )
            self.assertEqual(
                worker.thumbnail_profile(),
                {"eligible": False, "reason": "Expected one video PID; found 2"},
            )
            store.db.close()


if __name__ == "__main__":
    unittest.main()
