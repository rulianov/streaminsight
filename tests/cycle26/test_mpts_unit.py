"""Cycle 26 unit tests (docs/design/cycle26-pq-mpts.md): discovery, selection resolution, decoder arguments, bitrate and
labels on canned ffprobe JSON. No FFmpeg needed.

Run: PYTHONPATH=src python -m pytest tests/cycle26
"""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from streamscope import mpts, pq_jobs


def stream(index, pid, kind, width=None, height=None, codec=None, **extra):
    item = {"index": index, "id": f"0x{pid:x}", "codec_type": kind, "codec_name": codec or ("h264" if kind == "video" else "aac"),
            "disposition": {"attached_pic": 0}, "avg_frame_rate": "25/1", "r_frame_rate": "25/1"}
    if kind == "video":
        item.update(width=width, height=height, pix_fmt="yuv420p", field_order="progressive")
    else:
        item.update(channels=2, tags={"language": "eng"})
    return {**item, **extra}


STREAMS = [stream(0, 257, "video", 1280, 720), stream(1, 258, "audio"), stream(2, 513, "video", 960, 540),
           stream(3, 514, "audio"), stream(4, 769, "audio", codec="mp2")]


def program(service, name, pmt, pcr, indexes):
    return {"program_id": service, "pmt_pid": pmt, "pcr_pid": pcr, "tags": {"service_name": name, "service_provider": "FF"},
            "streams": [{"index": i} for i in indexes]}


PROGRAMS = [program(101, "Ref", 4096, 257, [0, 1]), program(202, "Enc", 4097, 513, [2, 3]),
            program(303, "Radio", 4098, 769, [4])]


def raw(streams=STREAMS, programs=PROGRAMS, fmt="mpegts"):
    return copy.deepcopy({"format": {"format_name": fmt, "duration": "12.0"}, "streams": streams, "programs": programs})


def info_of(data, name="mux.ts"):
    with mock.patch.object(mpts, "ffprobe_programs", return_value=data):
        return pq_jobs.probe(Path("/data") / name)


class Discovery(unittest.TestCase):
    def test_programs_streams_and_audio(self):
        info = info_of(raw())
        self.assertTrue(info["mpts"])
        self.assertEqual(info["probe"], "default")
        self.assertEqual([p["service_id"] for p in info["programs"]], [101, 202, 303])
        self.assertEqual([(s["pid"], s["program"]) for s in info["streams"]], [(257, 101), (513, 202)])
        enc = info["programs"][1]
        self.assertEqual((enc["name"], enc["pmt_pid"], enc["pcr_pid"], enc["video"][0]["pid"], enc["audio"][0]["pid"]),
                         ("Enc", 4097, 513, 513, 514))
        self.assertEqual(info["programs"][2]["video"], [])
        self.assertEqual([(a["pid"], a["program"]) for a in info["audio"]], [(258, 101), (514, 202), (769, 303)])

    def test_single_program_ts_and_non_ts(self):
        spts = info_of(raw(STREAMS[:2], PROGRAMS[:1]))
        self.assertFalse(spts["mpts"])
        mp4 = info_of(raw([stream(0, 1, "video", 640, 360)], [], "mov,mp4,m4a,3gp,3g2,mj2"), "a.mp4")
        self.assertEqual((mp4["mpts"], mp4["programs"], mp4["audio"]), (False, [], []))
        self.assertIsNone(mp4["streams"][0]["pid"])

    def test_deep_probe_only_when_a_ts_video_has_no_size(self):
        calls = []
        blank = raw([stream(0, 256, "video", None, None), stream(1, 257, "video", None, None)],
                    [program(1, "A", 4096, 256, [0]), program(2, "B", 4097, 257, [1])])

        def fake(path, deep=False):
            calls.append(deep)
            return raw([stream(0, 256, "video", 1920, 1080), stream(1, 257, "video", 1920, 1080)], blank["programs"]) if deep else blank

        with mock.patch.object(mpts, "ffprobe_programs", side_effect=fake):
            info = pq_jobs.probe(Path("/data/cut.ts"))
        self.assertEqual(calls, [False, True])
        self.assertEqual((info["probe"], len(info["streams"])), ("deep", 2))
        calls.clear()
        with mock.patch.object(mpts, "ffprobe_programs", side_effect=fake):
            mpts.probe_raw(Path("/data/x.ts"))
        self.assertEqual(calls, [False, True])
        calls.clear()
        with mock.patch.object(mpts, "ffprobe_programs", side_effect=lambda p, deep=False: calls.append(deep) or raw()):
            self.assertEqual(pq_jobs.probe(Path("/data/ok.ts"))["probe"], "default")
        self.assertEqual(calls, [False])

    def test_service_names_are_cleaned(self):
        data = raw()
        data["programs"][0]["tags"]["service_name"] = "A\x07B\n" + "x" * 200
        name = info_of(data)["programs"][0]["name"]
        self.assertTrue(name.startswith("AB") and len(name) <= 120 and name.isprintable())

    def test_parse_pid(self):
        self.assertEqual([mpts.parse_pid(v) for v in ("0x101", 257, "257", "bad", None)], [257, 257, 257, None, None])


class Resolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.info = info_of(raw())

    def resolve(self, data, label="reference"):
        return mpts.resolve(self.info, data, label)

    def test_program_sets_stream_and_selection(self):
        index, sel = self.resolve({"program": 202}, "output")
        self.assertEqual(index, 2)
        self.assertEqual({k: sel[k] for k in ("mode", "service_id", "service_name", "pmt_pid", "pcr_pid", "video_pid", "programs")},
                         {"mode": "program", "service_id": 202, "service_name": "Enc", "pmt_pid": 4097, "pcr_pid": 513,
                          "video_pid": 513, "programs": 3})

    def test_video_pid_audio_and_stream(self):
        index, sel = self.resolve({"video_pid": 257, "audio_pid": 258})
        self.assertEqual((index, sel["mode"], sel["service_id"], sel["audio_pid"]), (0, "pid", 101, 258))
        self.assertEqual(self.resolve({"stream": 2})[1]["mode"], "stream")
        self.assertEqual(self.resolve({"stream": 2})[1]["video_pid"], 513)
        self.assertEqual(self.resolve({"program": 101, "video_pid": 257, "stream": 0})[0], 0)

    def test_echoed_selection_used_only_when_nothing_else_is_given(self):
        sel = {"video_pid": 513, "audio_pid": 514}
        index, got = self.resolve({"selection": sel})
        self.assertEqual((index, got["video_pid"], got["audio_pid"]), (2, 513, 514))
        self.assertEqual(self.resolve({"selection": sel, "program": 101})[0], 0)

    def test_errors(self):
        cases = [({}, 'mux.ts carries 2 services with video: 101 "Ref" (h264 1280x720), 202 "Enc" (h264 960x540); '
                      "choose the reference service or video PID"),
                 ({"program": 505}, "mux.ts has no service 505"),
                 ({"program": 303}, 'service 303 "Radio" in mux.ts has no video stream'),
                 ({"video_pid": 258}, "PID 258 (0x0102) in mux.ts is not a video stream"),
                 ({"video_pid": 999}, "mux.ts has no PID 999 (0x03E7)"),
                 ({"program": 101, "video_pid": 513}, "PID 513 (0x0201) is not in service 101 of mux.ts"),
                 ({"program": 101, "audio_pid": 513}, "audio PID 513 (0x0201) in mux.ts is not an audio stream"),
                 ({"program": 101, "audio_pid": 514}, "audio PID 514 (0x0202) is not in service 101 of mux.ts"),
                 ({"video_pid": 257, "stream": 2}, "stream #2 is not video PID 257 (0x0101) of mux.ts"),
                 ({"program": 0}, "program must be a whole number from 1 to 65535"),
                 ({"program": "101"}, "program must be a whole number from 1 to 65535"),
                 ({"video_pid": 5}, "video_pid must be a whole number from 16 to 8190"),
                 ({"video_pid": True}, "video_pid must be a whole number from 16 to 8190"),
                 ({"audio_pid": 9000}, "audio_pid must be a whole number from 16 to 8190"),
                 ({"stream": 9}, "mux.ts has no video stream #9")]
        for data, message in cases:
            with self.subTest(data=data), self.assertRaises(ValueError) as caught:
                self.resolve(data)
            self.assertEqual(str(caught.exception), message)
        with self.assertRaisesRegex(ValueError, "choose the output service or video PID"):
            self.resolve({}, "output")

    def test_refusal_lists_at_most_twelve_services(self):
        streams = [stream(i, 256 + i, "video", 640, 360) for i in range(15)]
        info = info_of(raw(streams, [program(i + 1, None, 4096 + i, 256 + i, [i]) for i in range(15)]))
        with self.assertRaises(ValueError) as caught:
            mpts.resolve(info, {}, "reference")
        self.assertIn("carries 15 services with video", str(caught.exception))
        self.assertTrue(str(caught.exception).count("h264 640x360") == 12 and ", and 3 more;" in str(caught.exception))

    def test_tv_plus_radio_picks_the_only_video_service(self):
        info = info_of(raw(STREAMS[:2] + STREAMS[4:], [PROGRAMS[0], PROGRAMS[2]]))
        index, sel = mpts.resolve(info, {}, "reference")
        self.assertEqual((index, sel["mode"], sel["service_id"]), (0, "auto", 101))

    def test_spts_and_non_ts_keep_first_stream_and_no_selection(self):
        spts = info_of(raw(STREAMS[:2], PROGRAMS[:1]))
        self.assertEqual(mpts.resolve(spts, {}, "reference"), (0, None))
        self.assertEqual(mpts.resolve(spts, {"stream": 0}, "reference"), (0, None))
        mp4 = info_of(raw([stream(0, 1, "video", 640, 360)], [], "mov,mp4,m4a,3gp,3g2,mj2"), "mux.mp4")
        self.assertEqual(mpts.resolve(mp4, {}, "reference"), (0, None))
        for key in ("program", "video_pid", "audio_pid"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "mux.mp4 is not an MPEG transport stream: choose a stream instead"):
                mpts.resolve(mp4, {key: 100}, "reference")

    def test_several_video_streams_in_one_service(self):
        streams = [stream(0, 257, "video", 1280, 720), stream(1, 258, "video", 640, 360)]
        info = info_of(raw(streams, [program(1, "A", 4096, 257, [0, 1]), program(2, "B", 4097, 300, [])]))
        index, sel = mpts.resolve(info, {"program": 1}, "output")
        self.assertEqual((index, sel["video_choice"]), (0, "first of 2"))
        self.assertEqual(mpts.resolve(info, {"program": 1, "stream": 1}, "output")[0], 1)


class Arguments(unittest.TestCase):
    def test_map_and_select_specs(self):
        ts_stream = {"index": 3, "pid": 513}
        self.assertEqual(mpts.map_spec(ts_stream, True), "0:3")  # whole-file SPTS command lines stay as before
        self.assertEqual(mpts.map_spec({**ts_stream, "selection": {"video_pid": 513}}, True), "0:i:513")
        self.assertEqual(mpts.map_spec(ts_stream, True, always=True), "0:i:513")
        self.assertEqual(mpts.map_spec(ts_stream, False, always=True), "0:3")
        self.assertEqual(mpts.select_spec(ts_stream, True), "i:513")
        self.assertEqual(mpts.select_spec(ts_stream, False), "3")
        self.assertEqual(mpts.select_spec({"index": 3, "pid": None}, True), "3")
        self.assertEqual(mpts.filter_pad(1, ts_stream, True), "1:i:513")
        self.assertEqual(mpts.filter_pad(1, ts_stream, False), "1:3")

    def test_label(self):
        self.assertEqual(mpts.label({"service_id": 202, "service_name": "Enc"}), 'service 202 "Enc"')
        self.assertEqual(mpts.label({"service_id": 7, "service_name": None}), "service 7")
        self.assertEqual(mpts.label({"service_id": None, "video_pid": 513}), "video PID 0x0201")
        self.assertEqual(mpts.label(None), "")


class PidBytes(unittest.TestCase):
    def packets(self, pids, size=188, lead=0):
        out = bytearray()
        for pid in pids:
            packet = bytearray(size)
            packet[lead] = 0x47
            packet[lead + 1], packet[lead + 2] = (pid >> 8) & 0x1F, pid & 0xFF
            out += packet
        return bytes(out)

    def test_counts_per_pid_for_188_192_and_204_byte_packets(self):
        for size, lead in ((188, 0), (192, 4), (204, 0)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "a.ts"
                path.write_bytes(self.packets([257] * 5 + [513] * 3 + [4096] * 2 + [8191] * 4, size, lead))
                self.assertEqual(mpts.pid_bytes(path, {257, 513, 4096, 999}), {257: 5 * size, 513: 3 * size, 4096: 2 * size, 999: 0})

    def test_not_a_transport_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.bin"
            path.write_bytes(b"hello" * 1000)
            self.assertEqual(mpts.pid_bytes(path, {257}), {257: 0})


if __name__ == "__main__":
    unittest.main()
