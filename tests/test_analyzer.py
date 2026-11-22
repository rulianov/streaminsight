import base64
import tempfile
import unittest
from pathlib import Path

from streamscope import psi_export
from streamscope.analyzer import H264Scanner, TsAnalyzer, analyze_file, decode_scte35, mpeg_crc32, strip_rtp
from streamscope.media import _picture_type
from streamscope.netstats import NetworkStats
from streamscope.psi import parse_pmt
from streamscope.store import Store
from streamscope.timing import TimingDiagnostics


def section(body: bytes) -> bytes:
    return body + mpeg_crc32(body).to_bytes(4, "big")


def psi_packets(pid: int, data: bytes, cc: int = 0) -> list[bytes]:
    payload = b"\x00" + data
    packets = []
    first = True
    while payload:
        chunk, payload = payload[:184], payload[184:]
        header = bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x10 | (cc & 0x0F)])
        packets.append(header + chunk + b"\xff" * (184 - len(chunk)))
        first, cc = False, cc + 1
    return packets


def pmt_section() -> bytes:
    program_info = bytes([0x05, 4]) + b"CUEI"
    streams = (bytes([0x1B, 0xE0 | 0x01, 0x00, 0xF0, 0x00])
               + bytes([0x81, 0xE1, 0x01, 0xF0, 6, 0x0A, 4]) + b"eng" + b"\x00"
               + bytes([0x86, 0xE1, 0xF4, 0xF0, 3, 0x52, 1, 42]))
    body = bytes([0x02, 0xB0, 0x00, 0x00, 0x01, 0xC1, 0x00, 0x00, 0xE1, 0x00, 0xF0, len(program_info)]) + program_info + streams
    length = len(body) - 3 + 4
    body = body[:1] + bytes([0xB0 | (length >> 8), length & 0xFF]) + body[3:]
    return section(body)


REAL_SPLICE_INSERT = bytes.fromhex("fc302000000000000000fff00f05000000007ffffe014973d8000c000000004da818e9")
SPEC_TIME_SIGNAL = base64.b64decode("/DA0AAAAAAAA///wBQb+cr0AUAAeAhxDVUVJSAAAjn/PAAGlmbAICAAAAAAsoKGKNAIAmsnRfg==")


class Scte35Tests(unittest.TestCase):
    def test_splice_null(self) -> None:
        event = decode_scte35(section(bytes.fromhex("fc3011000000000000fff00000000000")))
        self.assertEqual(event["command"], "splice_null")
        self.assertTrue(event["crc_ok"])

    def test_splice_insert_immediate_from_capture(self) -> None:
        event = decode_scte35(REAL_SPLICE_INSERT)
        detail = event["detail"]
        self.assertTrue(event["crc_ok"])
        self.assertEqual(event["command"], "splice_insert")
        self.assertTrue(detail["out_of_network"])
        self.assertTrue(detail["splice_immediate"])
        self.assertNotIn("splice_time", detail)
        self.assertTrue(detail["break_duration"]["auto_return"])
        self.assertAlmostEqual(detail["break_duration"]["duration_s"], 239.9)
        self.assertEqual(detail["unique_program_id"], 12)

    def test_time_signal_segmentation_spec_example(self) -> None:
        event = decode_scte35(SPEC_TIME_SIGNAL)
        self.assertTrue(event["crc_ok"])
        self.assertEqual(event["command"], "time_signal")
        self.assertEqual(event["detail"]["splice_time"]["pts_time"], 0x072BD0050)
        seg = event["descriptors"][0]
        self.assertEqual(seg["segmentation_event_id"], 0x4800008E)
        self.assertEqual(seg["segmentation_duration"], 27630000)
        self.assertEqual(seg["upid_type"], 0x08)
        self.assertEqual(seg["upid_hex"], "000000002ca0a18a")
        self.assertEqual(seg["segmentation_type_id"], 0x34)
        self.assertEqual(seg["segmentation_type"], "Provider Placement Opportunity Start")
        self.assertEqual((seg["segment_num"], seg["segments_expected"]), (2, 0))
        # The 28-byte descriptor ends here; sub-segment fields are optional and absent.
        self.assertNotIn("sub_segment_num", seg)

    def test_bad_crc_is_reported(self) -> None:
        damaged = REAL_SPLICE_INSERT[:-1] + b"\x00"
        self.assertFalse(decode_scte35(damaged)["crc_ok"])


class PsiTests(unittest.TestCase):
    def test_silent_scte_pid_is_listed_without_missing_pid_alarm(self) -> None:
        analyzer = TsAnalyzer()
        analyzer.pmt_pids[0x30] = 1
        for packet in psi_packets(0x30, pmt_section()):
            analyzer.feed_packet(packet)
        analyzer.finish()
        row = next(item for item in analyzer.pid_table() if item["pid"] == 0x1F4)
        self.assertEqual(row["kind"], "scte35")
        self.assertEqual(row["packets"], 0)
        self.assertTrue(row["advertised"])
        self.assertFalse(row["observed"])
        self.assertIsNone(row["first_packet"])
        self.assertEqual(analyzer.errors["PID_error"], 2)
        self.assertEqual(analyzer.scte35, [])

    def test_scte_cues_after_idle_gaps(self) -> None:
        analyzer = TsAnalyzer(keep_history=True)
        analyzer.pmt_pids[0x30] = 1
        for packet in psi_packets(0x30, pmt_section()):
            analyzer.feed_packet(packet)
        for continuity in (0, 1):
            for _ in range(1000):
                analyzer.feed_packet(b"\x47\x1f\xff\x10" + b"\xff" * 184)
            for packet in psi_packets(0x1F4, SPEC_TIME_SIGNAL, continuity):
                analyzer.feed_packet(packet)
        analyzer.finish()
        self.assertEqual(len(analyzer.scte35), 2)
        self.assertTrue(all(event["crc_ok"] for event in analyzer.scte35))
        self.assertEqual([event["packet"] for event in analyzer.scte35], [1001, 2002])
        row = next(item for item in analyzer.pid_table() if item["pid"] == 0x1F4)
        self.assertTrue(row["observed"])
        self.assertEqual(row["packets"], 2)

    def test_pmt_descriptors(self) -> None:
        pmt = parse_pmt(pmt_section())
        self.assertTrue(pmt["crc_ok"])
        self.assertEqual(pmt["pcr_pid"], 0x100)
        self.assertEqual(pmt["program_descriptors"][0]["format_identifier"], "CUEI")
        kinds = {s["pid"]: s["kind"] for s in pmt["streams"]}
        self.assertEqual(kinds, {0x100: "video", 0x101: "audio", 0x1F4: "scte35"})
        audio = next(s for s in pmt["streams"] if s["pid"] == 0x101)
        self.assertEqual(audio["descriptors"][0]["languages"][0]["language"], "eng")
        scte = next(s for s in pmt["streams"] if s["pid"] == 0x1F4)
        self.assertEqual(scte["descriptors"][0]["component_tag"], 42)

    def test_analyzer_end_to_end(self) -> None:
        pat = section(bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE0, 0x30]))
        packets = psi_packets(0, pat) + psi_packets(0x30, pmt_section())
        packets += psi_packets(0x1F4, SPEC_TIME_SIGNAL + b"\x00" * 170)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.ts"
            path.write_bytes(b"".join(packets))
            result = analyze_file(path)
        self.assertEqual(result["pat"]["programs"][0]["pid"], 0x30)
        self.assertEqual(result["pmts"][0]["program_number"], 1)
        self.assertEqual(result["scte35_count"], 1)
        event = result["scte35"][0]
        self.assertEqual((event["pid"], event["command"], event["packet"]), (0x1F4, "time_signal", 2))
        self.assertEqual(event["summary"]["segmentation_types"], ["Provider Placement Opportunity Start"])
        errors = {e["code"]: e["count"] for e in result["tr101290"]}
        self.assertEqual(errors["PID_error"], 2)
        self.assertEqual(errors["CRC_error"], 0)


class TransportTests(unittest.TestCase):
    def test_feed_ts_packet(self) -> None:
        analyzer = TsAnalyzer()
        analyzer.feed_packet(b"\x47\x1f\xff\x10" + bytes(184))
        self.assertEqual(analyzer.snapshot()["packets"], 1)

    def test_cc_error(self) -> None:
        analyzer = TsAnalyzer()
        for cc in (0, 1, 3):
            analyzer.feed_packet(bytes([0x47, 0x01, 0x00, 0x10 | cc]) + bytes(184))
        self.assertEqual(analyzer.snapshot()["cc_errors"], 1)

    def test_h264_slice_and_gop_count(self) -> None:
        scanner = H264Scanner()
        scanner.feed(
            b"\x00\x00\x01\x09\xf0\x00\x00\x01\x65\x88\x80"
            b"\x00\x00\x01\x09\xf0\x00\x00\x01\x65\x88\x80"
            b"\x00\x00\x01\x09\xf0\x00\x00\x01\x41\x9a\x80\x00\x00\x01\x41\x9a\x80"
        )
        result = scanner.finish()
        self.assertEqual(result["access_units"], 3)
        self.assertEqual(result["idr_pictures"], 2)
        self.assertEqual(result["slices_per_picture"], {1: 2, 2: 1})
        self.assertEqual(result["gop_lengths"], {1: 1})

    def test_rtp_extension_payload_offset(self) -> None:
        payload = b"\x47" + bytes(187)
        datagram = bytes.fromhex("90210001000000000000000110000001") + b"EXT0" + payload * 2
        self.assertEqual(strip_rtp(datagram), payload * 2)

    def test_rtp_requires_mp2t_payload_and_aligned_ts_packets(self) -> None:
        header = bytes.fromhex("802100010000000000000001")
        packet = b"\x47" + bytes(187)
        self.assertIsNone(strip_rtp(header + packet))
        self.assertIsNone(strip_rtp(header + packet + b"\x46" + bytes(187)))
        self.assertIsNone(strip_rtp(bytes.fromhex("806000010000000000000001") + packet * 2))


class NetworkTests(unittest.TestCase):
    def test_perfect_cbr_source(self) -> None:
        net = NetworkStats()
        interval = 1316 * 8 / 10e6
        for i in range(800):
            t = i * interval
            net.on_datagram(t, 1316)
            if i % 38 == 0:
                net.on_pcr(t, int(t * 27e6), i * 7)
        out = net.close_window()
        # RFC 4445: an ideal CBR stream has DF equal to one packet's transmission time.
        self.assertAlmostEqual(out["df_ms"], interval * 1000, delta=0.01)
        self.assertLess(out["iat_jitter_ms"], 0.001)
        self.assertLess(out["pcr_ac_ns"], 50)

    def test_bursts_raise_delay_factor(self) -> None:
        net = NetworkStats()
        for burst in range(20):
            for k in range(50):
                net.on_datagram(burst * 0.05 + k * 1e-5, 1316)
        self.assertGreater(net.close_window()["df_ms"], 40)

    def test_rtp_loss_reorder_duplicate(self) -> None:
        analyzer = TsAnalyzer()
        payload = (b"\x47\x1f\xff\x10" + bytes(184)) * 2
        for seq in (1, 2, 4, 3, 4, 5):
            analyzer.feed_datagram(bytes([0x80, 33]) + seq.to_bytes(2, "big") + bytes(8) + payload)
        self.assertEqual((analyzer.rtp_loss, analyzer.rtp_reordered, analyzer.rtp_duplicates), (1, 1, 1))

    def test_rtp_sequence_is_tracked_per_ssrc(self) -> None:
        analyzer = TsAnalyzer()
        payload = (b"\x47\x1f\xff\x10" + bytes(184)) * 2
        def packet(seq: int, ssrc: int) -> bytes:
            return bytes([0x80, 33]) + seq.to_bytes(2, "big") + bytes(4) + ssrc.to_bytes(4, "big") + payload
        analyzer.feed_datagram(packet(100, 1))
        analyzer.feed_datagram(packet(101, 1))
        analyzer.feed_datagram(packet(5, 2))
        analyzer.feed_datagram(packet(6, 2))
        self.assertEqual((analyzer.rtp_loss, analyzer.rtp_source_changes), (0, 1))

    def test_rtcp_is_ignored(self) -> None:
        analyzer = TsAnalyzer()
        analyzer.feed_datagram(bytes([0x80, 200, 0, 6]) + bytes(24))
        self.assertEqual((analyzer.rtcp_packets, analyzer.sync_errors, analyzer.packets), (1, 0, 0))

    def test_timing_diagnostics_report_location(self) -> None:
        diag = TimingDiagnostics()
        diag.record("PCR_REPETITION", 49, 1000, 12.5, 140.0)
        diag.record("PCR_REPETITION", 49, 2000, 20.0, 180.0)
        row = diag.report()[0]
        self.assertEqual((row["count"], row["worst"]["packet"], row["worst"]["byte_offset"]), (2, 2000, 376000))
        self.assertEqual(row["limit"], 40)  # cycle 23: TR 101 290 2.3a default; 100 ms per input
        self.assertIn("TR 101 290", row["explanation"])


class ExportAndFrameTypeTests(unittest.TestCase):
    def test_h264_picture_types(self) -> None:
        self.assertEqual(_picture_type(b"\x00\x00\x01\x09\xf0\x00\x00\x01\x65\x88\x80", "h264"), "IDR")
        # first_mb=0 (1), slice_type ue: 2 -> I (011), 0 -> P (1), 1 -> B (010)
        self.assertEqual(_picture_type(b"\x00\x00\x01\x41\xb0", "h264"), "I")
        self.assertEqual(_picture_type(b"\x00\x00\x01\x41\xc0", "h264"), "P")
        self.assertEqual(_picture_type(b"\x00\x00\x01\x01\xa0", "h264"), "B")

    def test_mpeg2_picture_types(self) -> None:
        gop_closed = b"\x00\x00\x01\xb8\x00\x08\x00\x40"
        picture = lambda kind: b"\x00\x00\x01\x00\x00" + bytes([kind << 3]) + b"\x00\x00"
        self.assertEqual(_picture_type(gop_closed + picture(1), "mpeg2video"), "I(closed)")
        self.assertEqual(_picture_type(picture(2), "mpeg2video"), "P")
        self.assertEqual(_picture_type(picture(3), "mpeg2video"), "B")

    def test_psi_export_generic_xml_and_bin(self) -> None:
        pat = section(bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE0, 0x30]))
        rows = [{"pid": 0, "table_id": 0, "long": True, "length": len(pat), "table_id_ext": 1, "version": 0,
                 "current": True, "section_number": 0, "last_section_number": 0, "crc_ok": True, "first_packet": 0,
                 "last_packet": 0, "count": 1, "stream_time_s": None, "hex": pat.hex()},
                {"pid": 0x1F4, "table_id": 0xFC, "long": False, "length": len(SPEC_TIME_SIGNAL), "table_id_ext": None,
                 "version": None, "current": None, "section_number": None, "last_section_number": None, "crc_ok": True,
                 "first_packet": 2, "last_packet": 2, "count": 1, "stream_time_s": None, "hex": SPEC_TIME_SIGNAL.hex()}]
        self.assertEqual(psi_export.to_bin(rows), pat + SPEC_TIME_SIGNAL)
        xml = psi_export.to_generic_xml(rows)
        self.assertIn('<generic_long_table table_id="0x00" table_id_ext="0x0001" version="0" current="true" private="false">', xml)
        self.assertIn('<generic_short_table table_id="0xFC" private="false">', xml)
        self.assertEqual(psi_export.select(rows, table_id=0xFC), rows[1:])


class StoreTests(unittest.TestCase):
    def test_database_cleanup_api(self) -> None:
        import json
        import threading
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        from types import SimpleNamespace
        from streamscope.app import ApiHandler

        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "test.db")
            first = store.create_analysis("first.ts")
            store.finish_analysis(first, {"test": True})
            running = store.create_analysis("running.ts")

            class Handler(ApiHandler):
                manager = SimpleNamespace(store=store, settings={})

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

            def request(data):
                connection.request("DELETE", "/api/database", json.dumps(data), {"Content-Type": "application/json"})
                response = connection.getresponse()
                return response.status, json.loads(response.read())

            try:
                for data in ({"scope": "all"}, {"confirmation": "DELETE"},
                             {"scope": "analysis", "confirmation": "DELETE"},
                             {"scope": "analysis", "analysis_id": True, "confirmation": "DELETE"}):
                    self.assertEqual(request(data)[0], 400)
                self.assertIsNotNone(store.analysis(first))
                self.assertEqual(request({"scope": "all", "confirmation": "DELETE"})[0], 400)
                self.assertEqual(request({"scope": "analysis", "analysis_id": running, "confirmation": "DELETE"})[0], 400)
                code, result = request({"scope": "analysis", "analysis_id": first, "confirmation": "DELETE"})
                self.assertEqual(code, 200)
                self.assertEqual(result["deleted"], {"analyses": 1})
                self.assertIsNotNone(store.analysis(running))
                store.finish_analysis(running, {"test": True})
                code, result = request({"scope": "all", "confirmation": "DELETE"})
                self.assertEqual(code, 200)
                self.assertEqual(result["deleted"]["analyses"], 1)
                self.assertEqual(store.rows("analyses"), [])
            finally:
                connection.close()
                server.shutdown()
                server.server_close()
                thread.join()
                store.db.close()

    def test_database_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "test.db")
            source = Path(directory) / "capture.ts"
            source.write_bytes(b"capture")
            first = store.create_analysis(str(source))
            second = store.create_analysis(str(source))
            store.finish_analysis(first, {"details": "x" * 100000})
            store.alarm("one", 1, "NO_SIGNAL", "No packets")
            store.scte35("one", {})
            store.pid_metrics("one", 1.0, {100: 1000.0})
            store.metric("one", dict.fromkeys(("bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss", "pcr_interval_max_ms"), 0))
            with self.assertRaisesRegex(ValueError, "running analyses"):
                store.clean_database()
            with self.assertRaisesRegex(ValueError, "finish"):
                store.clean_database(second)
            self.assertEqual(store.clean_database(first)["deleted"], {"analyses": 1})
            self.assertIsNone(store.analysis(first))
            self.assertIsNotNone(store.analysis(second))
            self.assertEqual(len(store.rows("alarms")), 1)
            with self.assertRaisesRegex(ValueError, "does not exist"):
                store.clean_database(first)
            store.finish_analysis(second, None, "test failure")
            result = store.clean_database()
            self.assertNotIn("warning", result)
            self.assertEqual(result["deleted"], {**dict.fromkeys(("analyses", "alarms", "scte35", "metrics", "pid_metrics"), 1), "srt_metrics": 0})
            for table in result["deleted"]:
                self.assertEqual(store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(store.db.execute("PRAGMA freelist_count").fetchone()[0], 0)
            self.assertTrue(source.exists())
            store.alarm("one", 1, "NO_SIGNAL", "Monitoring continues")
            self.assertEqual(len(store.rows("alarms")), 1)
            store.db.close()

    def test_store_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "test.db")
            store.alarm("one", 1, "NO_SIGNAL", "No packets")
            rows = store.rows("alarms")
            self.assertEqual(rows[0]["stream_id"], "one")
            self.assertFalse(hasattr(store, "acknowledge"))
            store.db.close()

    def test_interrupted_analysis_is_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            store = Store(path)
            analysis_id = store.create_analysis("capture.ts")
            store.db.close()
            recovered = Store(path).analysis(analysis_id)
            self.assertEqual(recovered["status"], "failed")
            self.assertIn("restarted", recovered["error"])


if __name__ == "__main__":
    unittest.main()


class RecordingTests(unittest.TestCase):
    def test_delete_capture_and_protect_other_files(self):
        import json
        from streamscope.monitor import MonitorManager
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            captures = root / "captures"
            captures.mkdir()
            config = root / "config.json"
            config.write_text(json.dumps({"capture_dir": str(captures), "database": str(root / "test.db")}))
            manager = MonitorManager(config)
            capture = captures / "saved.ts"
            capture.write_bytes(b"\x47" + bytes(187))
            outside = root / "source.ts"
            outside.write_bytes(b"source")
            link = captures / "link.ts"
            link.symlink_to(outside)
            for protected in (outside, captures / "../source.ts", link, config):
                with self.assertRaises(ValueError):
                    manager.delete_capture(protected)
            worker = self._worker(directory)
            worker.recording = {"path": capture}
            manager.workers["t"] = worker
            with self.assertRaisesRegex(ValueError, "active recording"):
                manager.delete_capture(capture)
            worker.recording = None
            analysis_id = manager.store.create_analysis(str(capture))
            manager.progress[analysis_id] = 0.0
            with self.assertRaisesRegex(ValueError, "running analysis"):
                manager.delete_capture(capture)
            manager.progress.clear()
            self.assertTrue(next(item for item in manager.list_media() if item["name"] == "saved.ts")["deletable"])
            self.assertEqual(manager.delete_capture(capture)["bytes"], 188)
            self.assertFalse(capture.exists())
            self.assertTrue(outside.exists())
            with self.assertRaises(ValueError):
                manager.delete_capture(capture)
            worker.store.db.close()
            manager.store.db.close()

    def _worker(self, directory):
        from streamscope.monitor import StreamConfig, StreamWorker
        worker = StreamWorker(StreamConfig(id="t", name="t", url="udp://127.0.0.1:1"), Store(Path(directory) / "t.db"), Path(directory))
        worker.status = "running"
        return worker

    def test_duration_recording_stops_and_keeps_buffer(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = self._worker(directory)
            packet = b"\x47" + bytes(187)
            worker.ring.append((0.0, packet * 7))
            done = []
            worker.on_recording_done = lambda path: done.append(path) or 42
            worker.start_recording(2, include_buffer=True, analyze=True)
            worker._record(packet * 7)
            worker._check_recording()
            self.assertIsNotNone(worker.recording)
            worker.recording["started"] -= 3
            worker._check_recording()
            self.assertIsNone(worker.recording)
            self.assertTrue(worker.last_recorder.done.wait(5))  # the file is completed on the writer thread
            info = worker.last_recording
            self.assertEqual(info["reason"], "duration reached")
            self.assertEqual(info["analysis_id"], 42)
            self.assertEqual(Path(info["path"]).stat().st_size, 2 * 7 * 188)

    def test_manual_recording_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = self._worker(directory)
            with self.assertRaises(ValueError):
                worker.start_recording(0.5, False, False)
            worker.start_recording(None, include_buffer=False, analyze=False)
            with self.assertRaises(ValueError):
                worker.start_recording(None, False, False)
            worker.recording["started"] -= 10_000
            worker._check_recording()
            self.assertIsNotNone(worker.recording)  # no duration: runs until stopped
            worker.status = "stopped"
            info = worker.stop_recording()
            self.assertEqual(info["reason"], "stopped manually")
            self.assertEqual(info["bytes"], 0)
