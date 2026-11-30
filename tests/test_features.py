import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from streamscope import media
from streamscope.analyzer import (
    H264Scanner,
    HevcScanner,
    Mpeg2Scanner,
    TsAnalyzer,
    analyze_file,
    parse_sps,
)
from streamscope.audio import _summarize, analyze_audio
from streamscope.monitor import StreamConfig, StreamWorker
from streamscope.store import Store
from streamscope.worker import run_job

PACKET = b"\x47" + bytes(187)


class Bits:
    def __init__(self) -> None:
        self.bits: list[int] = []

    def u(self, count: int, value: int) -> "Bits":
        self.bits += [(value >> (count - 1 - i)) & 1 for i in range(count)]
        return self

    def ue(self, value: int) -> "Bits":
        value += 1
        length = value.bit_length()
        self.bits += [0] * (length - 1) + [
            (value >> (length - 1 - i)) & 1 for i in range(length)
        ]
        return self

    def data(self) -> bytes:
        bits = self.bits + [1]
        bits += [0] * (-len(bits) % 8)
        return bytes(
            int("".join(map(str, bits[i : i + 8])), 2) for i in range(0, len(bits), 8)
        )


def sps(frame_mbs_only: bool, mbaff: bool = False, profile: int = 77) -> bytes:
    bits = Bits().u(8, profile).u(8, 0).u(8, 30).ue(0).ue(0).ue(2).ue(1).u(1, 0).ue(44)
    bits.ue(35 if frame_mbs_only else 17).u(1, int(frame_mbs_only))
    if not frame_mbs_only:
        bits.u(1, int(mbaff))
    return b"\x67" + bits.u(1, 1).u(1, 0).u(1, 0).data()


def slice_nal(field: bool | None) -> bytes:
    bits = Bits().ue(0).ue(7).ue(0).u(4, 0)
    if field is not None:
        bits.u(1, int(field))
        if field:
            bits.u(1, 0)
    return b"\x65" + bits.u(8, 0xFF).data()


def annexb(*nals: bytes) -> bytes:
    return b"".join(b"\x00\x00\x01" + nal for nal in nals)


def worker_for(directory: str) -> StreamWorker:
    worker = StreamWorker(
        StreamConfig(id="t", name="t", url="udp://127.0.0.1:1", capture_seconds=60),
        Store(Path(directory) / "t.db"),
        Path(directory),
    )
    worker.status = "running"
    return worker


class ScanTypeTests(unittest.TestCase):
    def test_sps_fields(self) -> None:
        progressive, interlaced = parse_sps(sps(True)), parse_sps(
            sps(False, mbaff=True)
        )
        self.assertEqual(
            (progressive["resolution"], progressive["frame_mbs_only"]),
            ("720x576", True),
        )
        self.assertEqual(
            (
                interlaced["resolution"],
                interlaced["frame_mbs_only"],
                interlaced["mbaff"],
            ),
            ("720x576", False, True),
        )
        self.assertEqual(progressive["log2_max_frame_num"], 4)

    def test_h264_progressive(self) -> None:
        scanner = H264Scanner()
        scanner.feed(
            annexb(
                sps(True),
                b"\x68\xce\x38\x80",
                b"\x09\xf0",
                slice_nal(None),
                b"\x09\xf0",
                slice_nal(None),
            )
        )
        scan = scanner.finish()["scan"]
        self.assertEqual(scan["scan_type"], "progressive")
        self.assertEqual(scan["frame_pictures"], 2)

    def test_h264_mbaff_paff_and_mixed(self) -> None:
        pps = b"\x68\xce\x38\x80"
        for structure, expected, fields, frames in (
            ((False, False), "MBAFF", 0, 2),
            ((True, True), "PAFF", 2, 0),
            ((True, False), "mixed", 1, 1),
        ):
            scanner = H264Scanner()
            scanner.feed(
                annexb(
                    sps(False, mbaff=structure == (False, False)),
                    pps,
                    *[
                        nal
                        for field in structure
                        for nal in (b"\x09\xf0", slice_nal(field))
                    ],
                )
            )
            scan = scanner.finish()["scan"]
            self.assertEqual(scan["scan_type"], "interlaced", structure)
            self.assertEqual(
                (scan["field_pictures"], scan["frame_pictures"]),
                (fields, frames),
                structure,
            )
            self.assertIn(
                {"MBAFF": "MBAFF", "PAFF": "field pictures", "mixed": "mixed"}[
                    expected
                ],
                scan["detail"],
            )

    def test_mpeg2_scan_types(self) -> None:
        def stream(
            progressive_sequence: bool,
            structure: int,
            tff: bool,
            progressive_frame: bool,
            count: int = 4,
        ) -> bytes:
            data = b"\x00\x00\x01\xb3\x2d\x02\x40\x23\x07\x53\x23\x80" + bytes(8)
            data += (
                b"\x00\x00\x01\xb5\x14"
                + bytes([0x08 if progressive_sequence else 0x00])
                + bytes(8)
            )
            for _ in range(count):
                data += b"\x00\x00\x01\x00\x00\x08" + bytes(8)
                data += (
                    b"\x00\x00\x01\xb5\x8f\xff"
                    + bytes([structure])
                    + bytes([0x80 if tff else 0])
                    + bytes([0x80 if progressive_frame else 0])
                    + bytes(8)
                )
            return data

        for args, kind, text in (
            ((True, 3, False, True), "progressive", "progressive_sequence=1"),
            ((False, 3, True, False), "interlaced", "top field first"),
            ((False, 3, False, False), "interlaced", "bottom field first"),
            ((False, 3, False, True), "progressive", "every frame is flagged"),
            ((False, 1, True, False), "interlaced", "field pictures"),
        ):
            scanner = Mpeg2Scanner()
            scanner.feed(stream(*args))
            scan = scanner.finish()["scan"]
            self.assertEqual(scan["scan_type"], kind, args)
            self.assertIn(text, scan["detail"], args)
        scanner = Mpeg2Scanner()
        scanner.feed(stream(True, 3, False, True))
        result = scanner.finish()
        self.assertEqual(
            (result["resolution"], result["vbv_buffer_bytes"], result["bit_rate_bps"]),
            ("720x576", 112 * 2048, 7500 * 400),
        )

    def test_hevc_scan_flags(self) -> None:
        for flags, kind in (
            (0x90, "progressive"),
            (0x40, "interlaced"),
            (0x00, "unknown"),
        ):
            scanner = HevcScanner()
            scanner.feed(
                b"\x00\x00\x01\x42\x01\x01\x01\x60\x00\x00\x00"
                + bytes([flags])
                + bytes(8)
            )
            self.assertEqual(scanner.finish()["scan"]["scan_type"], kind)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg not installed")
    def test_hevc_structure_from_real_stream(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hevc.ts"
            made = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "testsrc2=size=176x96:rate=25", "-t", "2", "-c:v", "libx265",
                 "-x265-params", "keyint=12:min-keyint=12:bframes=2:open-gop=0:scenecut=0:log-level=error",
                 "-pix_fmt", "yuv420p", "-f", "mpegts", str(path)],
                capture_output=True,
            )
            if made.returncode:
                self.skipTest("FFmpeg has no libx265")
            scanner = HevcScanner()
            scanner.feed(_pes_payload(path))
            result = scanner.finish()
        self.assertEqual(result["access_units"], 50)
        self.assertEqual(result["picture_types"]["IDR"], 5)
        self.assertGreater(result["picture_types"].get("P", 0) + result["picture_types"].get("B", 0), 30)
        self.assertNotIn("?", result["picture_types"])
        self.assertEqual(result["gop_lengths"], {12: 4})
        self.assertGreaterEqual(result["pps_nals"], 1)
        self.assertGreaterEqual(result["vps_nals"], 1)
        self.assertEqual(result["resolution"], "176x96")
        self.assertEqual(result["sps"][0]["chroma_format"], "4:2:0")
        self.assertEqual(result["sps"][0]["bit_depth"], 8)
        self.assertEqual(result["scan"]["scan_type"], "progressive")


def _pes_payload(path: Path) -> bytes:
    """Concatenated TS payloads of the first video PID (PES headers are harmless to the NAL scanner)."""
    data = path.read_bytes()
    out = bytearray()
    for offset in range(0, len(data) - 187, 188):
        packet = data[offset : offset + 188]
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        if pid != 0x100 or not (packet[3] >> 4) & 1:
            continue
        start = 4 + (packet[4] + 1 if (packet[3] >> 4) & 2 else 0)
        out += packet[start:]
    return bytes(out)


def pes_start(pid: int, cc: int, dts_ms: float, size: int = 184) -> bytes:
    def stamp(prefix: int, value: int) -> bytes:
        return bytes(
            [
                (prefix << 4) | (((value >> 30) & 7) << 1) | 1,
                (value >> 22) & 0xFF,
                (((value >> 15) & 0x7F) << 1) | 1,
                (value >> 7) & 0xFF,
                ((value & 0x7F) << 1) | 1,
            ]
        )

    value = int(dts_ms * 90)
    header = b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + stamp(3, value) + stamp(1, value)
    return (
        bytes([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10 | (cc & 15)])
        + header
        + bytes(size - len(header))
    )


def continuation(pid: int, cc: int) -> bytes:
    return bytes([0x47, pid >> 8, pid & 0xFF, 0x10 | (cc & 15)]) + bytes(184)


def pcr_only(pid: int, cc: int, ticks: int) -> bytes:
    base, extension = divmod(ticks, 300)
    pcr = bytes(
        [
            (base >> 25) & 0xFF,
            (base >> 17) & 0xFF,
            (base >> 9) & 0xFF,
            (base >> 1) & 0xFF,
            ((base & 1) << 7) | 0x7E | (extension >> 8),
            extension & 0xFF,
        ]
    )
    return (
        bytes([0x47, pid >> 8, pid & 0xFF, 0x20 | (cc & 15), 183, 0x10])
        + pcr
        + b"\xff" * 176
    )


class GraphTests(unittest.TestCase):
    @staticmethod
    def packets(
        delay_ms: float, frames: int = 50, with_pat: bool = False
    ) -> list[bytes]:
        """1 ms per packet; a 4-packet access unit every 40 ms, decoded `delay_ms` after it starts to arrive."""
        from test_analyzer import pmt_section, psi_packets, section

        out: list[bytes] = []
        if with_pat:
            out += psi_packets(
                0,
                section(
                    bytes(
                        [
                            0x00,
                            0xB0,
                            0x0D,
                            0x00,
                            0x01,
                            0xC1,
                            0x00,
                            0x00,
                            0x00,
                            0x01,
                            0xE0,
                            0x30,
                        ]
                    )
                ),
            )
        out += psi_packets(0x30, pmt_section())
        cc = 0
        for _ in range(frames):
            for slot in range(40):
                index = len(out)
                if slot == 0:
                    out.append(pes_start(0x100, cc, index + delay_ms))
                elif slot < 4:
                    out.append(continuation(0x100, cc))
                elif slot in (10, 20, 30):
                    out.append(pcr_only(0x100, 0, index * 27000))
                else:
                    out.append(b"\x47\x1f\xff\x10" + bytes(184))
                cc += slot < 4
        return out

    def mux(self, delay_ms: float, frames: int = 50) -> TsAnalyzer:
        analyzer = TsAnalyzer(keep_history=True)
        analyzer.pmt_pids[0x30] = 1
        for packet in self.packets(delay_ms, frames):
            analyzer.feed_packet(packet)
        analyzer.finish()
        return analyzer

    def test_buffer_occupancy_and_no_underflow(self) -> None:
        graphs = self.mux(delay_ms=100).graphs()
        video = next(b for b in graphs["buffers"] if b["pid"] == 0x100)
        # Access units 0..i+2 have fully arrived 100 ms after unit i starts: 3 x 736 bytes in the buffer before removal.
        self.assertEqual(
            (video["peak_bytes"], video["min_after_bytes"]), (3 * 736, 2 * 736)
        )
        self.assertEqual(
            (video["underflows"], video["median_delay_ms"], video["reliable"]),
            (0, 100.0, True),
        )
        self.assertEqual(video["occupancy"]["max"][0], 3 * 736)
        self.assertEqual(graphs["pcr_interval"]["max"][0], 10.0)
        self.assertTrue(graphs["pcr_accuracy"]["applicable"])
        self.assertLess(
            max(
                abs(v)
                for v in graphs["pcr_accuracy"]["max"] + graphs["pcr_accuracy"]["min"]
            ),
            1.0,
        )

    def test_buffer_underflow_is_flagged_and_located(self) -> None:
        analyzer = self.mux(delay_ms=1)
        video = next(b for b in analyzer.graphs()["buffers"] if b["pid"] == 0x100)
        self.assertGreaterEqual(video["underflows"], 40)
        self.assertGreater(video["first_underflows"][0]["deficit_bytes"], 400)
        issue = next(i for i in analyzer.timing.report() if i["code"] == "EB_UNDERFLOW")
        self.assertEqual(
            (issue["pid"], issue["priority"], issue["unit"]), (0x100, 1, "bytes")
        )
        self.assertGreater(issue["worst"]["byte_offset"], 0)

    def test_analyze_file_contains_graphs_and_scan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.ts"
            path.write_bytes(b"".join(self.packets(100, 50, with_pat=True)))
            result = analyze_file(path)
        self.assertGreaterEqual(result["analyzer_version"], 6)
        buffers = {b["pid"]: b for b in result["graphs"]["buffers"]}
        self.assertEqual(buffers[0x100]["peak_bytes"], 3 * 736)
        self.assertEqual(buffers[0x100]["name"], "H.264/AVC video")
        self.assertEqual(
            result["video_scan"][0x100]["scan_type"], "unknown"
        )  # no SPS in the synthetic payload
        self.assertTrue(result["pcr_accuracy"]["applicable"])
        self.assertEqual(result["pcr_accuracy"]["over_500ns"], 0)

    def test_pcr_accuracy_not_applicable_without_stuffing(self) -> None:
        analyzer = TsAnalyzer(keep_history=True)
        analyzer.pmt_pids[0x30] = 1
        from test_analyzer import pmt_section, psi_packets

        for packet in psi_packets(0x30, pmt_section()):
            analyzer.feed_packet(packet)
        for i in range(30):  # jittery PCR on a stream without null packets: VBR
            analyzer.feed_packet(pcr_only(0x100, 0, i * 270000 + (i % 3) * 2700))
        accuracy = analyzer.pcr_accuracy()
        self.assertFalse(accuracy["applicable"])
        self.assertEqual(accuracy["over_500ns"], 0)
        self.assertNotIn("PCR_ACCURACY", [i["code"] for i in analyzer.timing.report()])


class TriggerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.worker = worker_for(self.directory.name)
        now = time.time()
        self.worker.ring.extend(
            [(now - 20, PACKET * 2), (now - 5, PACKET * 3), (now - 1, PACKET * 4)]
        )

    def tearDown(self) -> None:
        self.worker.store.db.close()
        self.directory.cleanup()

    def finish(self) -> Path:
        self.worker.recording["started"] -= 10_000
        self.worker._check_recording()
        self.assertTrue(self.worker.last_recorder.done.wait(5))
        return Path(self.worker.last_recording["path"])

    def test_validation(self) -> None:
        for spec, message in (
            ({}, "at least one"),
            ({"scte35": True, "pre_s": 61}, "pre-roll"),
            ({"scte35": True, "post_s": 0}, "after the trigger"),
            ({"scte35": True, "scte35_commands": ["nonsense"]}, "unknown SCTE-35"),
            ({"alarm": True, "alarm_priority": 4}, "priority"),
        ):
            with self.assertRaisesRegex(ValueError, message):
                self.worker.arm_trigger(spec)
        self.assertIsNone(self.worker.trigger)

    def test_scte35_trigger_keeps_pre_roll_and_records_after(self) -> None:
        self.worker.arm_trigger(
            {"scte35": True, "pre_s": 10, "post_s": 5, "analyze": False}
        )
        self.worker._maybe_trigger("scte35", "splice_insert")
        state = self.worker.recording_state()
        self.assertEqual(
            (state["kind"], state["trigger_reason"], state["bytes"]),
            ("trigger", "SCTE-35 splice_insert", 7 * 188),
        )
        self.assertIsNone(self.worker.trigger)  # one-shot
        self.worker._record(PACKET)
        path = self.finish()
        self.assertEqual(
            path.stat().st_size, 8 * 188
        )  # 20 s old chunk excluded by the 10 s pre-roll
        self.assertIn("trigger-SCTE-35-splice-insert", path.name)
        self.assertEqual(self.worker.last_recording["pre_roll_bytes"], 7 * 188)
        self.assertEqual(self.worker.last_trigger["reason"], "SCTE-35 splice_insert")

    def test_scte35_command_filter(self) -> None:
        self.worker.arm_trigger({"scte35": True, "scte35_commands": ["splice_insert"]})
        self.worker._maybe_trigger("scte35", "time_signal")
        self.assertIsNone(self.worker.recording)
        self.worker._maybe_trigger("scte35", "splice_insert")
        self.assertIsNotNone(self.worker.recording)

    def test_alarm_priority_and_codes(self) -> None:
        self.worker.arm_trigger(
            {
                "alarm": True,
                "alarm_priority": 2,
                "alarm_codes": ["PCR_ACCURACY", "PTS_ERROR"],
            }
        )
        self.worker._maybe_trigger("alarm", "BITRATE", 3)
        self.worker._maybe_trigger(
            "alarm", "CC_ERROR", 1
        )  # high priority but not in the code list
        self.assertIsNone(self.worker.recording)
        self.worker._maybe_trigger("alarm", "PCR_ACCURACY", 2)
        self.assertEqual(
            self.worker.recording_state()["trigger_reason"], "alarm PCR_ACCURACY"
        )

    def test_packet_loss_trigger_fires_from_alarm_path(self) -> None:
        self.worker.arm_trigger({"packet_loss": True, "post_s": 2})
        self.worker._alarm(3, "BITRATE", "ignored")
        self.assertIsNone(self.worker.recording)
        self.worker._alarm(1, "PACKET_LOSS", "5 TS packets lost")
        self.assertEqual(self.worker.recording_state()["trigger_reason"], "packet loss")
        self.assertEqual(self.worker.recording_state()["duration_s"], 2)

    def test_rearm_cooldown_and_busy(self) -> None:
        self.worker.arm_trigger(
            {
                "packet_loss": True,
                "rearm": True,
                "cooldown_s": 30,
                "pre_s": 5,
                "analyze": False,
            }
        )
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)  # already recording
        self.assertEqual(self.worker.trigger["fired"], 1)
        self.finish()
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)  # inside the cooldown
        self.assertIsNone(self.worker.recording)
        self.worker.trigger["last_fire"] -= 31
        self.worker.trigger["last_end"] -= 31
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)
        self.assertIsNotNone(self.worker.recording)
        self.assertEqual(self.worker.trigger["fired"], 2)
        self.assertIsNotNone(self.worker.trigger)  # stays armed
        self.finish()
        self.assertIsNone(self.worker.disarm_trigger())

    def test_rearm_waits_after_the_end_of_a_long_capture(self) -> None:
        # a capture longer than the wait used to re-fire at once on a recurring alarm (the wait counted from its start)
        self.worker.arm_trigger({"packet_loss": True, "rearm": True, "cooldown_s": 60, "pre_s": 5, "post_s": 60,
                                 "analyze": False})
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)
        self.worker.trigger["last_fire"] -= 90  # the capture ran 90 s, longer than the 60 s wait
        self.finish()
        self.assertGreater(self.worker.trigger["last_end"], 0)
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)
        self.assertIsNone(self.worker.recording)  # waits 60 s after the end
        self.worker.trigger["last_end"] -= 61
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)
        self.assertIsNotNone(self.worker.recording)
        self.assertEqual(self.worker.trigger["fired"], 2)

    def test_stop_and_disarm_ends_a_rearming_trigger(self) -> None:
        # the card's "Stop & disarm": disarm while the triggered capture records, then stop; no further capture
        self.worker.arm_trigger({"packet_loss": True, "rearm": True, "cooldown_s": 0, "pre_s": 5, "analyze": False})
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)
        self.assertIsNotNone(self.worker.recording)
        self.assertIsNone(self.worker.disarm_trigger())
        self.finish()
        self.worker._maybe_trigger("alarm", "PACKET_LOSS", 1)
        self.assertIsNone(self.worker.recording)
        self.assertIsNone(self.worker.trigger)

    def test_loss_alarm_names_monitor_side_drops(self) -> None:
        previous = self.worker.analyzer.snapshot()
        current = {**previous, "loss_ts_packets": 7, "mlr_pps": 7.0, "socket_drops": 3}
        self.worker.rcvbuf_bytes = 425984
        self.worker._check_alarms(previous, current)
        message = next(
            r["message"]
            for r in self.worker.store.rows("alarms")
            if r["code"] == "PACKET_LOSS"
        )
        self.assertIn("MONITOR-SIDE", message)
        self.assertIn("3 datagram", message)
        self.assertIn("net.core.rmem_max", message)


def tone_event(command: str, pid: int, event_id: int, **detail: object) -> dict:
    return {
        "command": command,
        "pid": pid,
        "crc_ok": True,
        "timestamp": time.time(),
        "detail": detail,
        "descriptors": (
            [
                {
                    "tag": 2,
                    "segmentation_type_hex": "0x34",
                    "segmentation_type": "Provider Placement Opportunity Start",
                }
            ]
            if command == "time_signal"
            else []
        ),
        "summary": {"event_id": event_id},
    }


class ScteFilterTests(unittest.TestCase):
    def test_filters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "t.db")
            store.scte35(
                "live-a",
                tone_event(
                    "splice_insert", 740, 11, splice_immediate=True, out_of_network=True
                ),
            )
            store.scte35(
                "live-a",
                tone_event(
                    "splice_insert",
                    740,
                    12,
                    splice_immediate=False,
                    out_of_network=False,
                ),
            )
            store.scte35("live-b", tone_event("time_signal", 500, 0))
            bad = tone_event("splice_null", 740, 0)
            bad["crc_ok"] = False
            store.scte35("file:x.ts", bad)
            ids = lambda **f: sorted(
                (
                    r["data"]["summary"]["event_id"]
                    if r["command"] != "splice_null"
                    else -1
                )
                for r in store.scte35_list(f)
            )
            self.assertEqual(len(store.scte35_list({})), 4)
            self.assertEqual(ids(stream_id="live-b"), [0])
            self.assertEqual(ids(command="splice_insert"), [11, 12])
            self.assertEqual(ids(command="splice_insert", event_id=12), [12])
            self.assertEqual(len(store.scte35_list({"pid": "740"})), 3)
            self.assertEqual(ids(immediate="1"), [11])
            self.assertEqual(ids(immediate="0", command="splice_insert"), [12])
            # cycle 23 A12: a time_signal whose segmentation type is a start (0x34) is out of network too
            self.assertEqual(ids(out_of_network="1"), [0, 11])
            self.assertEqual(ids(segmentation="placement opportunity"), [0])
            self.assertEqual(ids(segmentation="0x34"), [0])
            self.assertEqual(ids(crc_bad=True), [-1])
            self.assertEqual(ids(q="time_signal"), [0])
            self.assertEqual(ids(q="50%_"), [])  # LIKE wildcards are escaped
            self.assertEqual(len(store.scte35_list({"since": time.time() + 100})), 0)
            self.assertEqual(len(store.scte35_list({}, limit=2)), 2)
            facets = store.scte35_facets()
            self.assertEqual(
                {s["stream_id"]: s["count"] for s in facets["streams"]},
                {"live-a": 2, "live-b": 1, "file:x.ts": 1},
            )
            self.assertEqual(
                {c["command"]: c["count"] for c in facets["commands"]}["splice_insert"],
                2,
            )
            self.assertEqual([p["pid"] for p in facets["pids"]], [500, 740])
            self.assertEqual(
                facets["segmentation_types"][0]["label"],
                "0x34 Provider Placement Opportunity Start",
            )
            store.db.close()


class AudioTests(unittest.TestCase):
    def test_summary_from_frames(self) -> None:
        frames = [
            {
                "t": i / 10,
                "peak": {1: -10.0, 2: -120.0},
                "rms": {1: -20.0, 2: -120.0},
                "M": "-22.0",
                "S": "-23.0",
                "I": "-23.0",
                "LRA": "5.0",
                "true_peak": "0.5",
                "true_peaks_ch0": "0.5",
                "true_peaks_ch1": "0",
            }
            for i in range(60)
        ]
        frames.append(
            {"t": 6.0, "peak": {}, "rms": {}}
        )  # trailing partial frame without R128 data
        stream = {
            "index": 1,
            "pid": 257,
            "codec": "ac3",
            "channels": 2,
            "layout": "stereo",
            "sample_rate": 48000,
            "duration_s": 6.0,
        }
        result = _summarize(stream, frames)
        left, right = result["channel_levels"]
        self.assertEqual((left["name"], right["name"]), ("L", "R"))
        self.assertEqual(
            (left["peak_dbfs"], left["rms_dbfs"], left["dead"]), (-10.0, -20.0, False)
        )
        self.assertTrue(right["dead"])
        self.assertAlmostEqual(right["silent_s"], 6.0, places=1)
        self.assertEqual(result["loudness"]["integrated_lufs"], -23.0)
        self.assertAlmostEqual(result["loudness"]["true_peak_dbtp"], -6.02, places=2)
        self.assertEqual(left["true_peak_dbtp"], -6.02)
        self.assertEqual(len(result["series"]["x"]), len(result["series"]["peak"]["L"]))
        odd = _summarize(
            {**stream, "layout": "unknown-layout", "channels": 2}, frames[:60]
        )
        self.assertEqual(odd["channel_names"], ["Ch1", "Ch2"])

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed"
    )
    def test_real_stereo_levels(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tone.ts"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=f=400:sample_rate=48000",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=48000:cl=mono",
                    "-t",
                    "4",
                    "-filter_complex",
                    "[0]volume=-6dB[l];[1]anull[r];[l][r]join=inputs=2:channel_layout=stereo[a]",
                    "-map",
                    "[a]",
                    "-c:a",
                    "mp2",
                    "-b:a",
                    "192k",
                    "-f",
                    "mpegts",
                    str(path),
                ],
                check=True,
            )
            stream = analyze_audio(path)["streams"][0]
        left, right = stream["channel_levels"]
        self.assertAlmostEqual(
            left["peak_dbfs"], -24.0, delta=0.5
        )  # sine is -18 dBFS, minus 6 dB
        self.assertTrue(right["dead"])
        self.assertEqual(stream["channel_names"], ["L", "R"])
        self.assertLess(stream["loudness"]["integrated_lufs"], -20)


class DeinterlaceTests(unittest.TestCase):
    INDEX = {"pts": [90000], "count": 1}

    def test_settings(self) -> None:
        self.assertEqual(media.deint_settings(True), ("auto", "auto"))
        self.assertEqual(media.deint_settings("0"), ("off", "auto"))
        self.assertEqual(media.deint_settings(None), ("off", "auto"))
        self.assertEqual(media.deint_settings("YADIF", "BFF"), ("yadif", "bff"))
        for bad in (("sharpen", None), ("bwdif", "left")):
            with self.assertRaises(ValueError):
                media.deint_settings(*bad)

    def test_filter_strings_and_order(self) -> None:
        self.assertEqual(media._deint_filter("off", "auto"), "")
        self.assertEqual(
            media._deint_filter("auto", "auto"),
            "bwdif=mode=send_frame:parity=auto:deint=interlaced",
        )
        self.assertEqual(
            media._deint_filter("bwdif", "tff"),
            "bwdif=mode=send_frame:parity=tff:deint=all",
        )
        self.assertEqual(
            media._deint_filter("yadif", "bff"),
            "yadif=mode=send_frame:parity=bff:deint=all",
        )
        self.assertEqual(
            media._deint_filter("w3fdif", "auto"),
            "w3fdif=filter=complex:mode=frame:parity=auto:deint=all",
        )
        # The deinterlacer must see neighbouring frames, so it runs before the frame is selected.
        chain = media._select(self.INDEX, 0, "yadif", "auto")
        self.assertLess(chain.index("yadif"), chain.index("select"))
        self.assertTrue(media._select(self.INDEX, 0).startswith("select"))

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed"
    )
    def test_extract_frame_with_every_deinterlacer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path, cache = Path(directory) / "interlaced.ts", Path(directory) / "cache"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=352x288:rate=50",
                    "-t",
                    "2",
                    "-vf",
                    "tinterlace=interleave_top,setfield=tff,format=yuv420p",
                    "-c:v",
                    "mpeg2video",
                    "-b:v",
                    "2M",
                    "-flags",
                    "+ildct+ilme",
                    "-f",
                    "mpegts",
                    str(path),
                ],
                check=True,
            )
            index = media.frame_index(path, 0, cache)
            frames = {}
            for mode in ("off", "auto", "bwdif", "yadif", "w3fdif"):
                data, info = media.extract_frame(path, index, 10, "png", mode, "tff")
                self.assertTrue(data.startswith(b"\x89PNG"), mode)
                self.assertTrue(info["exact"], mode)
                self.assertEqual(
                    info["interlace"], "top field first", mode
                )  # decoder flag, reported before deinterlacing
                frames[mode] = info["checksum"]
            self.assertNotEqual(frames["off"], frames["auto"])
            for mode in ("auto", "bwdif", "yadif", "w3fdif"):
                self.assertNotEqual(frames["off"], frames[mode], mode)
            self.assertGreaterEqual(
                len(set(frames.values())), 4
            )  # auto and bwdif match when every frame is flagged interlaced


class InspectorFrameTests(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed"
    )
    def test_decoded_ipb_frames_match_sequential_rgb_pixels(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "ipb.ts"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=160x96:rate=25",
                    "-t",
                    "2",
                    "-c:v",
                    "libx264",
                    "-g",
                    "12",
                    "-bf",
                    "2",
                    "-x264-params",
                    "open-gop=1:b-pyramid=normal",
                    "-f",
                    "mpegts",
                    str(path),
                ],
                check=True,
            )
            index = media.build_frame_index(path, 0, root / "cache")
            self.assertTrue(index["decoded_index"])
            self.assertEqual(
                media.probe(path, root / "cache")["streams"][0]["gop"],
                index["stream"]["gop"],
            )
            self.assertEqual(index["stream"]["chroma_sampling"], "4:2:0")
            self.assertEqual(index["stream"]["bit_depth"], 8)
            self.assertTrue({"I", "P", "B"}.issubset(index["types"]))
            baseline = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-threads",
                    "2",
                    "-copyts",
                    "-i",
                    str(path),
                    "-map",
                    "0:v:0",
                    "-an",
                    "-fps_mode",
                    "passthrough",
                    "-vf",
                    "scale=flags=accurate_rnd+full_chroma_int:in_color_matrix=auto:out_range=full,format=rgb24",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ],
                capture_output=True,
                check=True,
            ).stdout
            frame_size = 160 * 96 * 3
            self.assertEqual(len(baseline) // frame_size, index["count"])
            for kind in ("I", "P", "B"):
                n = next(
                    i
                    for i, value in enumerate(index["types"])
                    if value == kind and i >= 5
                )
                image, info = media.extract_frame(path, index, n)
                pixels = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        "pipe:0",
                        "-f",
                        "rawvideo",
                        "-pix_fmt",
                        "rgb24",
                        "pipe:1",
                    ],
                    input=image,
                    capture_output=True,
                    check=True,
                ).stdout
                expected = baseline[n * frame_size : (n + 1) * frame_size]
                self.assertEqual(
                    hashlib.sha256(pixels).digest(),
                    hashlib.sha256(expected).digest(),
                    kind,
                )
                self.assertEqual(info["pict_type"], kind)
                self.assertTrue(info["exact"])
            # Keyframe-window decode with the frame cache: forward, backward and cached frames stay exact.
            cache = root / "frame-cache"
            results = {}
            for n in (30, 31, 45, 29, 28, 5, 0, index["count"] - 1):
                image, info = media.extract_frame(
                    path, index, n, "png", cache_dir=cache
                )
                pixels = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        "pipe:0",
                        "-f",
                        "rawvideo",
                        "-pix_fmt",
                        "rgb24",
                        "pipe:1",
                    ],
                    input=image,
                    capture_output=True,
                    check=True,
                ).stdout
                self.assertEqual(
                    hashlib.sha256(pixels).digest(),
                    hashlib.sha256(
                        baseline[n * frame_size : (n + 1) * frame_size]
                    ).digest(),
                    n,
                )
                self.assertTrue(info["exact"], n)
                self.assertFalse(info["decode_from_start"], n)
                results[n] = info["cached"]
            self.assertEqual(
                results,
                {
                    30: False,
                    31: True,
                    45: True,   # cycle 21: the window decoded for 30/31 now caches through 45 (pixels still checked exact above)
                    29: False,
                    28: True,
                    5: False,
                    0: False,
                    index["count"] - 1: True,
                },
            )
            deadline = time.time() + 15  # background cache writers may still hold temp files (slow CI builders)
            while time.time() < deadline and any(p.name.startswith(".") for p in (cache / "frames").rglob("*")):
                time.sleep(0.1)
            media._cache_prune(cache / "frames", limit=0)
            self.assertEqual(list((cache / "frames").iterdir()), [])

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed"
    )
    def test_source_chroma_and_depth(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for pix_fmt, chroma, bits in (
                ("yuv420p10le", "4:2:0", 10),
                ("yuv422p", "4:2:2", 8),
            ):
                path = Path(directory) / (pix_fmt + ".ts")
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc2=size=160x96:rate=25",
                        "-t",
                        "0.5",
                        "-pix_fmt",
                        pix_fmt,
                        "-c:v",
                        "libx264",
                        "-f",
                        "mpegts",
                        str(path),
                    ],
                    check=True,
                )
                stream = media.probe(path)["streams"][0]
                self.assertEqual(
                    (stream["chroma_sampling"], stream["bit_depth"]), (chroma, bits)
                )


class WorkerTests(unittest.TestCase):
    def test_job_runs_in_child_process_with_progress(self) -> None:
        from test_analyzer import pmt_section, psi_packets

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.ts"
            data = b"".join(psi_packets(0x30, pmt_section())) + PACKET * 3
            path.write_bytes(data)
            seen: list[float] = []
            result = run_job("analyze", {"path": str(path)}, seen.append)
            self.assertEqual(result["packets"], len(data) // 188)
            self.assertEqual(seen[-1], 1.0)
            with self.assertRaisesRegex(ValueError, "No such file"):
                run_job("analyze", {"path": str(path) + ".missing"})
            with self.assertRaisesRegex(ValueError, "nonsense"):
                run_job("nonsense", {})

    def test_child_has_its_own_process_and_lower_priority(self) -> None:
        import os

        child = run_job("selftest", {})
        self.assertNotEqual(child["pid"], os.getpid())
        self.assertGreaterEqual(child["nice"], 15)


if __name__ == "__main__":
    unittest.main()
