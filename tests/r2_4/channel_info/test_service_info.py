"""2.4.0: `service_info` from the PMTs and the start of each picture."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from streamscope import expected_content, service_info
from streamscope.analyzer import TsAnalyzer, mpeg_crc32

PMT_PID, VIDEO, AUDIO, CUES = 0x1000, 0x100, 0x101, 0x1F4


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def section(table: int, extension: int, body: bytes) -> bytes:
    length = 5 + len(body) + 4
    data = bytes([table, 0xB0 | (length >> 8), length & 0xFF]) + extension.to_bytes(2, "big") + b"\xc1\x00\x00" + body
    return data + mpeg_crc32(data).to_bytes(4, "big")


def packets(pid: int, data: bytes, cc: int = 0, start: bool = True) -> list[bytes]:
    out = []
    while data:
        chunk, data = data[:184], data[184:]
        pad = 184 - len(chunk)
        af = b"" if not pad else bytes([pad - 1]) + (b"\x00" + b"\xff" * (pad - 2) if pad > 1 else b"")
        out.append(bytes([0x47, (0x40 if start else 0) | (pid >> 8), pid & 0xFF, (0x30 if pad else 0x10) | (cc & 15)]) + af + chunk)
        start, cc = False, cc + 1
    return out


def pat(*programs) -> list[bytes]:
    body = b"".join(number.to_bytes(2, "big") + (0xE000 | pid).to_bytes(2, "big") for number, pid in programs)
    return packets(0, b"\x00" + section(0, 1, body))


def pmt(number=1, pid=PMT_PID, video_type=0x02) -> list[bytes]:
    def es(kind, es_pid, info=b""):
        return bytes([kind]) + (0xE000 | es_pid).to_bytes(2, "big") + (0xF000 | len(info)).to_bytes(2, "big") + info

    body = ((0xE000 | VIDEO).to_bytes(2, "big") + b"\xf0\x00" + es(video_type, VIDEO) + es(0x81, AUDIO, b"\x0a\x04eng\x00")
            + es(0x86, CUES))
    return packets(pid, b"\x00" + section(2, number, body))


def pes(payload: bytes) -> list[bytes]:
    return packets(VIDEO, b"\x00\x00\x01\xe0\x00\x00\x80\x00\x00" + payload)


SEQUENCE_720 = b"\x00\x00\x01\xb3\x50\x02\xd0\x33\xff\xff\xe0\x00"       # MPEG-2 sequence header, 1280x720
CAPTIONS = b"\x00\x00\x01\xb2GA94\x03\x41\xff\xfc\x80\x80\xff"


def analyzer(clock=None) -> TsAnalyzer:
    out = TsAnalyzer()
    out.pictures = service_info.Pictures(clock or Clock())
    return out


def feed(target, items):
    for packet in items:
        target.feed_packet(packet)


class ServiceInfo(unittest.TestCase):
    def test_waits_for_every_listed_pmt(self):
        a = analyzer()
        self.assertIsNone(service_info.build(a))
        feed(a, pat((1, PMT_PID), (2, 0x1001)) + pmt())
        self.assertIsNone(service_info.build(a))
        feed(a, pmt(2, 0x1001))
        self.assertEqual([p["number"] for p in service_info.build(a)["programs"]], [1, 2])

    def test_unknown_values_are_null(self):
        a = analyzer()
        feed(a, pat((1, PMT_PID)) + pmt())
        self.assertEqual(service_info.build(a)["programs"], [{
            "number": 1, "video": [{"pid": VIDEO, "codec": "MPEG-2", "width": None, "height": None}],
            "audio": [{"pid": AUDIO, "codec": "AC-3", "language": "eng"}], "captions": None, "scte35": True}])

    def test_size_and_captions_of_a_picture(self):
        a = analyzer()
        feed(a, pat((1, PMT_PID)) + pmt() + pes(SEQUENCE_720 + CAPTIONS + b"\x55" * 300) + pes(b"\x00"))
        program = service_info.build(a)["programs"][0]
        self.assertEqual((program["video"][0]["width"], program["video"][0]["height"], program["captions"]), (1280, 720, True))

    def test_captions_missing_only_after_a_long_time_without(self):
        clock = Clock()
        a = analyzer(clock)
        feed(a, pat((1, PMT_PID)) + pmt())
        for second in range(33):
            clock.now = 1000.0 + second
            feed(a, pes(SEQUENCE_720))
            if second == 10:
                self.assertIsNone(service_info.build(a)["programs"][0]["captions"])
        self.assertIs(service_info.build(a)["programs"][0]["captions"], False)
        clock.now += 60                                   # no pictures any more: not known, not "missing"
        self.assertIsNone(service_info.build(a)["programs"][0]["captions"])

    def test_only_the_start_of_a_picture_is_kept(self):
        a = analyzer()
        feed(a, pat((1, PMT_PID)) + pmt() + pes(b"\x55" * 60_000))
        self.assertEqual(a.pictures.open, {})

    def test_without_a_watcher_the_analyzer_is_unchanged(self):
        a = TsAnalyzer()
        feed(a, pat((1, PMT_PID)) + pmt() + pes(SEQUENCE_720))
        self.assertIsNone(service_info.build(a)["programs"][0]["video"][0]["width"])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class Encoded(unittest.TestCase):
    def test_sizes_of_encoded_pictures(self):
        for encoder, codec, size in (("libx264", "H.264", (1920, 1080)), ("libx265", "HEVC", (640, 360)),
                                     ("mpeg2video", "MPEG-2", (720, 576))):
            with self.subTest(codec), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "a.ts"
                made = subprocess.run(
                    ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"color=s={size[0]}x{size[1]}:r=25:d=0.4",
                     "-f", "lavfi", "-i", "sine=d=0.4", "-c:v", encoder, "-c:a", "ac3", "-metadata:s:a:0", "language=fre",
                     "-f", "mpegts", str(path)], capture_output=True, check=False)
                if made.returncode:
                    self.skipTest(f"{encoder} is not available")
                a, data = analyzer(), path.read_bytes()
                feed(a, (data[i:i + 188] for i in range(0, len(data), 188)))
                program = service_info.build(a)["programs"][0]
                video, audio = program["video"][0], program["audio"][0]
                self.assertEqual((video["codec"], video["width"], video["height"]), (codec, *size))
                self.assertEqual((audio["codec"], audio["language"]), ("AC-3", "fre"))
                saved = expected_content.snapshot(service_info.build(a))
                self.assertEqual(expected_content.compare(saved, service_info.build(a)), [])
