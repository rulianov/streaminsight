import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from streamscope.analyzer import analyze_file
from streamscope.bitstreams import Ac3Scanner, Ac4Scanner, Av1Scanner, JpegXsScanner, MpeghScanner
from streamscope.media import _picture_type
from streamscope.psi import codec_of, decode_descriptors, mpeg_crc32, parse_pmt

FFMPEG = shutil.which("ffmpeg")


def encoders() -> str:
    if not FFMPEG:
        return ""
    return subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout


def section(table_id: int, extension: int, body: bytes) -> bytes:
    data = bytes([table_id]) + struct.pack(">H", 0xB000 | (len(body) + 9)) + struct.pack(">H", extension) + b"\xc1\x00\x00" + body
    return data + struct.pack(">I", mpeg_crc32(data))


def ts(pid: int, payload: bytes, start: bool, cc: int) -> bytes:
    header = bytes([0x47, (0x40 if start else 0) | pid >> 8, pid & 0xFF])
    if len(payload) >= 184:
        return header + bytes([0x10 | cc]) + payload[:184]
    stuffing = 184 - len(payload) - 1
    adaptation = bytes([stuffing]) + (b"\x00" + b"\xff" * (stuffing - 1) if stuffing else b"")
    return header + bytes([0x30 | cc]) + adaptation + payload


def psi_packet(pid: int, data: bytes) -> bytes:
    return ts(pid, b"\x00" + data + b"\xff" * (183 - len(data)), True, 0)


def pes_packets(pid: int, es: bytes, pts: int, cc: list[int], stream_id: int = 0xE0) -> list[bytes]:
    pts_bytes = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE), (pts >> 7) & 0xFF, 0x01 | ((pts << 1) & 0xFE)])
    pes = b"\x00\x00\x01" + bytes([stream_id]) + b"\x00\x00\x80\x80\x05" + pts_bytes + es
    out = []
    for offset in range(0, len(pes), 184):
        out.append(ts(pid, pes[offset:offset + 184], offset == 0, cc[0]))
        cc[0] = (cc[0] + 1) & 15
    return out


def build_ts(path: Path, stream_type: int, descriptors: bytes, units: list[bytes], stream_id: int = 0xE0, step: int = 3600) -> None:
    pat = section(0x00, 1, struct.pack(">HH", 1, 0xE000 | 0x1000))
    es_info = bytes([stream_type]) + struct.pack(">HH", 0xE000 | 0x100, 0xF000 | len(descriptors)) + descriptors
    pmt = section(0x02, 1, struct.pack(">HH", 0xE000 | 0x100, 0xF000) + es_info)
    cc, packets = [0], []
    for index, unit in enumerate(units):
        if index % 10 == 0:
            packets += [psi_packet(0, pat), psi_packet(0x1000, pmt)]
        packets += pes_packets(0x100, unit, 90000 + index * step, cc, stream_id)
    path.write_bytes(b"".join(packets))


class Bitwriter:
    def __init__(self) -> None:
        self.bits = ""

    def put(self, value: int, count: int) -> "Bitwriter":
        self.bits += format(value, f"0{count}b") if count else ""
        return self

    def bytes(self) -> bytes:
        bits = self.bits + "0" * (-len(self.bits) % 8)
        return int(bits, 2).to_bytes(len(bits) // 8, "big") if bits else b""


class DescriptorTests(unittest.TestCase):
    def test_real_vvc_descriptor_and_new_codec_signalling(self):
        # Bytes from the SPORTS1 VVC capture PMT.
        vvc = decode_descriptors(bytes.fromhex("39080200006080000003"))[0]
        self.assertEqual((vvc["name"], vvc["profile"], vvc["tier"], vvc["level"]), ("VVC_video", "Main 10", "Main", "6.0"))
        self.assertEqual((vvc["temporal_id_min"], vvc["temporal_id_max"], vvc["hdr_wcg"]), (0, 3, "SDR"))
        ac4 = decode_descriptors(bytes.fromhex("7f031580a0"))
        self.assertEqual(ac4[0]["extension"], "AC-4")
        self.assertEqual(ac4[0]["channel_mode"], "stereo")
        self.assertEqual(codec_of(0x06, ac4), "ac4")
        mpegh = decode_descriptors(bytes.fromhex("3f03080d06"))[0]
        self.assertEqual((mpegh["profile_level"], mpegh["reference_layout"]), ("Low Complexity level 3", "5.1"))
        eac3 = decode_descriptors(bytes.fromhex("7a0280c5"))[0]
        self.assertEqual((eac3["channels"], eac3["enhanced"], eac3["full_service"]), ("multichannel > 5.1", True, True))
        self.assertEqual(codec_of(0x06, decode_descriptors(bytes.fromhex("7a0280c5"))), "eac3")
        atsc = decode_descriptors(bytes.fromhex("cc024045"))[0]
        self.assertEqual((atsc["channels"], atsc["full_service"]), ("> 5.1", True))
        self.assertEqual(codec_of(0x87, []), "eac3")

    def test_pmt_marks_av1_jpegxs_mpegh_and_ac4(self):
        av1 = bytes.fromhex("050441563031") + bytes.fromhex("800481080c00")
        body = struct.pack(">HH", 0xE100, 0xF000)
        for stream_type, pid, desc in ((0x06, 0x101, av1), (0x32, 0x102, b""), (0x2D, 0x103, b""),
                                       (0x06, 0x104, bytes.fromhex("7f021500"))):
            body += bytes([stream_type]) + struct.pack(">HH", 0xE000 | pid, 0xF000 | len(desc)) + desc
        streams = {s["pid"]: s for s in parse_pmt(section(0x02, 1, body))["streams"]}
        self.assertEqual((streams[0x101]["stream_type_name"], streams[0x101]["kind"], streams[0x101]["codec"]), ("AV1 video", "video", "av1"))
        av1_desc = next(d for d in streams[0x101]["descriptors"] if d["tag"] == 0x80)
        self.assertEqual((av1_desc["seq_profile"], av1_desc["seq_level_idx"], av1_desc["bit_depth"], av1_desc["chroma"]), (0, 8, 8, "4:2:0"))
        self.assertEqual((streams[0x102]["stream_type_name"], streams[0x102]["kind"]), ("JPEG XS video", "video"))
        self.assertEqual((streams[0x103]["codec"], streams[0x103]["kind"]), ("mpegh", "audio"))
        self.assertEqual((streams[0x104]["stream_type_name"], streams[0x104]["kind"]), ("AC-4 audio (DVB)", "audio"))

    def test_thumbnail_skips_undecodable_video(self):
        from types import SimpleNamespace
        from streamscope.monitor import StreamWorker
        analyzer = SimpleNamespace(pat={"programs": [{"program_number": 1}]},
                                   pmts={1: {"streams": [{"pid": 256, "kind": "video", "codec": "jpegxs", "stream_type_name": "JPEG XS video"}]}})
        profile = StreamWorker.thumbnail_profile(SimpleNamespace(analyzer=analyzer))
        self.assertFalse(profile["eligible"])
        self.assertIn("JPEG XS", profile["reason"])

    def test_vvc_picture_types_for_inspector(self):
        self.assertEqual(_picture_type(b"\x00\x00\x01\x00\x41\x80", "vvc"), "IDR")
        self.assertEqual(_picture_type(b"\x00\x00\x01\x00\x49\x80", "vvc"), "CRA")
        self.assertEqual(_picture_type(b"\x00\x00\x01\x00\x01\x80", "vvc"), "P/B")


class SyntheticBitstreamTests(unittest.TestCase):
    def test_jpeg_xs_picture_header(self):
        pih = struct.pack(">HIHHHHHHBBBBBBB", 26, 4000, 0x3540, 0x2000, 1920, 1080, 0, 16, 3, 1, 0, 10, 0x80, 0x00, 0x51) + b"\x00"
        frame = b"\xff\x10\xff\x50\x00\x02\xff\x12" + pih + b"\x00" * 64
        scanner = JpegXsScanner()
        for _ in range(3):
            scanner.pes(frame)
        out = scanner.finish()
        self.assertEqual((out["access_units"], out["resolution"]), (3, "1920x1080"))
        self.assertEqual((out["codestream"]["profile"], out["codestream"]["bit_depth"], out["codestream"]["components"]), ("0x3540", 10, 3))
        self.assertEqual(out["codestream"]["horizontal_levels"], 5)

    def test_ac4_sync_frames(self):
        scanner = Ac4Scanner()
        payload = b""
        for sequence in (5, 6, 8):
            toc = Bitwriter().put(2, 2).put(sequence, 10).put(0, 1).put(1, 1).put(2, 4).put(1, 1).put(1, 1).bytes()
            body = toc + b"\x00" * 20
            payload += b"\xac\x40" + struct.pack(">H", len(body)) + body
        scanner.pes(payload)
        out = scanner.finish()
        self.assertEqual((out["frames"], out["sample_rate"], out["frame_rate"], out["bitstream_version"]), (3, 48000, 25, 2))
        self.assertEqual((out["iframes"], out["sequence_gaps"], out["presentations"]), (3, 1, {1: 3}))

    def test_mpegh_mhas_packets(self):
        def packet(kind: int, body: bytes) -> bytes:
            return Bitwriter().put(kind, 3).put(0, 2).put(len(body), 11).bytes() + body
        config = Bitwriter().put(0x0D, 8).put(3, 5).put(1, 3).put(0, 1).put(0, 1).put(0, 2).put(6, 6).bytes()
        payload = packet(6, b"\xa5") + packet(1, config) + packet(2, b"\x00" * 10)
        scanner = MpeghScanner()
        scanner.pes(payload)
        scanner.pes(packet(2, b"\x00" * 12))
        out = scanner.finish()
        self.assertEqual((out["frames"], out["sample_rate"], out["reference_layout"]), (2, 48000, "5.1"))
        self.assertEqual(out["profile_level"], "Low Complexity level 3")
        self.assertEqual(out["mhas_packets"]["sync"], 1)
        self.assertEqual(out["frame_bytes"]["max"], 12)

    def test_eac3_independent_and_dependent_substreams(self):
        def frame(kind: int, mode: int, lfe: int, words: int) -> bytes:
            head = Bitwriter().put(0x0B77, 16).put(kind, 2).put(0, 3).put(words - 1, 11).put(0, 2).put(3, 2).put(mode, 3).put(lfe, 1).put(16, 5).bytes()
            return head + b"\x00" * (words * 2 - len(head))
        scanner = Ac3Scanner()
        scanner.pes(frame(0, 7, 1, 384) + frame(1, 6, 0, 128))
        out = scanner.finish()
        self.assertEqual(out["codec"], "E-AC-3")
        main = out["substreams"]["eac3_independent_0"]
        self.assertEqual((main["channels"], main["sample_rate"], main["bitrate_kbps"]), ("3/2 + LFE", 48000, 192))
        self.assertIn("eac3_dependent_0", out["substreams"])
        self.assertIn("extended_channels", out)


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class RealEncoderTests(unittest.TestCase):
    def test_vvc_ts_structure(self):
        if "libvvenc" not in encoders():
            self.skipTest("libvvenc not available")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "vvc.ts"
            subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25", "-t", "4",
                            "-c:v", "libvvenc", "-preset", "faster", "-g", "25", "-f", "mpegts", str(path)], check=True)
            r = analyze_file(path)
            pid, structure = next(iter(r["video_structure"].items()))
            self.assertEqual(structure["codec"], "VVC")
            self.assertEqual(structure["access_units"], 100)
            self.assertEqual(structure["resolution"], "640x360")
            self.assertEqual(structure["sps"][0]["profile"], "Main 10")
            self.assertEqual(structure["sps"][0]["bit_depth"], 10)
            self.assertGreaterEqual(structure["idr_pictures"] + structure["cra_pictures"], 2)
            self.assertNotIn("?", structure["picture_types"])
            self.assertEqual(r["video_scan"][pid]["scan_type"], "progressive")

    def test_av1_in_ts_both_framings(self):
        if "libsvtav1" not in encoders() and "libaom-av1" not in encoders():
            self.skipTest("no AV1 encoder")
        encoder = "libsvtav1" if "libsvtav1" in encoders() else "libaom-av1"
        with tempfile.TemporaryDirectory() as d:
            obu = Path(d) / "a.obu"
            subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25", "-t", "2",
                            "-c:v", encoder, "-g", "25", "-f", "obu", str(obu)], check=True)
            data = obu.read_bytes()
            units, pos = [], 0
            for start, end, kind in self._obus(data):
                if kind == 2 and start:
                    units.append(data[pos:start])
                    pos = start
            units.append(data[pos:])
            descriptor = bytes.fromhex("050441563031") + bytes.fromhex("800481080c00")
            for name, payloads in (("sized", units), ("startcode", [self._startcodes(u) for u in units])):
                path = Path(d) / f"{name}.ts"
                build_ts(path, 0x06, descriptor, payloads)
                r = analyze_file(path)
                structure = r["video_structure"][0x100]
                self.assertEqual(structure["codec"], "AV1", name)
                self.assertEqual(structure["resolution"], "320x240", name)
                self.assertEqual(structure["displayed_frames"], 50, name)
                self.assertEqual(structure["shown_frames"] + structure["show_existing_frames"], 50, name)
                self.assertEqual(structure["picture_types"].get("KEY", 0) >= 1, True, name)
                self.assertEqual(structure["parse_errors"], 0, name)

    @staticmethod
    def _obus(data: bytes):
        pos = 0
        while pos < len(data):
            header = data[pos]
            cursor = pos + 1 + (1 if header & 4 else 0)
            size, shift = 0, 0
            while True:
                byte = data[cursor]
                size |= (byte & 0x7F) << shift
                cursor += 1
                shift += 7
                if not byte & 0x80:
                    break
            yield pos, cursor + size, (header >> 3) & 15
            pos = cursor + size

    @classmethod
    def _startcodes(cls, unit: bytes) -> bytes:
        out = b""
        for start, end, _ in cls._obus(unit):
            escaped, zeros = bytearray(), 0
            for value in unit[start:end]:
                if zeros >= 2 and value <= 3:
                    escaped.append(3)
                    zeros = 0
                escaped.append(value)
                zeros = zeros + 1 if value == 0 else 0
            out += b"\x00\x00\x01" + bytes(escaped)
        return out

    def test_eac3_from_encoder(self):
        if "eac3" not in encoders():
            self.skipTest("eac3 encoder not available")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "eac3.ts"
            subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=2:sample_rate=48000",
                            "-ac", "6", "-c:a", "eac3", "-b:a", "384k", "-f", "mpegts", str(path)], check=True)
            r = analyze_file(path)
            audio = next(iter(r["audio_structure"].values()))
            self.assertEqual(audio["codec"], "E-AC-3")
            main = audio["substreams"]["eac3_independent_0"]
            self.assertEqual((main["sample_rate"], main["bitrate_kbps"]), (48000, 384))
            self.assertIn("LFE", main["channels"])


if __name__ == "__main__":
    unittest.main()
