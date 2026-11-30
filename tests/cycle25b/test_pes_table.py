"""Cycle 25: PES timing table and checks on synthetic transport streams (see docs/design/cycle25-pts-dts-analysis.md)."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import pestable, pesbuild
from streamscope.analyzer import (H264Scanner, HevcScanner, Mpeg2Scanner, TsAnalyzer, VvcScanner, analyze_file,
                                  join_access_units, parse_sps)
from streamscope.app import ApiHandler
from streamscope.bitstreams import Ac3Scanner, PesAssembler, ac3_frame_info, audio_frames
from streamscope.store import Store

from .synth_pes import (AUDIO, VIDEO, BitWriter, Mux, adts_frame, ac3_frame, eac3_frame, escape, h264_au, h264_sps,
                        mp2_frame, mpeg2_picture, mpeg2_seq, pes)

FRAME = 3600


def analyze(mux: Mux, tail_s: float = 1.0) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "synth.ts"
        mux.build(path, tail_s=tail_s)
        return analyze_file(path)


def codes(result: dict, pid: int | None = None) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in result["timing_issues"]:
        if pid is None or row["pid"] == pid:
            out[row["code"]] = out.get(row["code"], 0) + row["count"]
    return out


def item(result: dict, code: str, pid: int | None = None) -> dict:
    return next(r for r in result["timing_issues"] if r["code"] == code and (pid is None or r["pid"] == pid))


def video_ibbp(mux: Mux, n: int = 40, *, t0: float = 0.05, lead: float = 0.45, sps_reorder: int | None = 2, shift_from: int | None = None,
               shift_ticks: int = 0, shift_after_s: float | None = None, edit=None) -> list[dict]:
    """H.264 IBBP at 25 fps in decode order. DTS = STC at arrival + lead; PTS - DTS is at most 3 frames (reorder depth 2).
    edit(k, entry) may change an entry {typ, arrive, pts, dts, payload, kw}."""
    sps = h264_sps(reorder=sps_reorder)
    seq = [("IDR", 0)]
    d = 0
    while len(seq) < n:
        seq += [("P", d + 3), ("B", d + 1), ("B", d + 2)]
        d += 3
    seq = seq[:n]
    entries = []
    for k, (typ, di) in enumerate(seq):
        arrive = t0 + k * 0.04
        base = mux.stc90(t0) + round(lead * 90000)
        dts, pts = base + k * FRAME, base + (di + 1) * FRAME
        if shift_after_s is not None and arrive >= shift_after_s:
            dts, pts = dts + shift_ticks, pts + shift_ticks
        if shift_from is not None and k >= shift_from:
            dts, pts = dts + shift_ticks, pts + shift_ticks
        entry = {"typ": typ, "arrive": arrive, "pts": pts, "dts": None if typ == "B" else dts,
                 "payload": h264_au(typ, sps=sps if typ == "IDR" else b""), "kw": {}, "af": 0x40 if typ == "IDR" else None}
        if edit:
            edit(k, entry)
        entries.append(entry)
        mux.add(VIDEO, entry["arrive"], pes(0xE0, entry["payload"], entry["pts"], entry["dts"], **entry["kw"]), af_flags=entry["af"])
    return entries


def audio_pes(mux: Mux, frame_fn, *, n: int = 40, ticks: float = 1920.0, frames: int = 1, t0: float = 0.05, lead: float = 0.2,
              rate_ppm: float = 0.0, shifts: dict[int, float] | None = None) -> None:
    """One audio PES every `ticks` * frames with `frames` frames each. shifts: PES number -> persistent PTS shift from there on."""
    shift = 0.0
    for k in range(n):
        shift += (shifts or {}).get(k, 0.0)
        arrive = t0 + k * ticks * frames / 90000
        pts = round(mux.stc90(t0) + lead * 90000 + k * ticks * frames * (1 + rate_ppm * 1e-6) + shift)
        mux.add(AUDIO, arrive, pes(0xC0, frame_fn() * frames, pts, length=None))


def table(result: dict, pid: int) -> dict:
    return pestable.table(result, pid)


class CleanStream(unittest.TestCase):
    def test_clean_ibbp_has_no_codes_and_correct_columns(self):
        mux = Mux()
        video_ibbp(mux)
        audio_pes(mux, adts_frame, n=60)
        result = analyze(mux)
        self.assertGreaterEqual(result["analyzer_version"], 6)
        self.assertEqual(codes(result), {})
        t = table(result, VIDEO)
        c = t["columns"]
        self.assertEqual(t["meta"]["rows_total"], 40)
        self.assertEqual(c["type"][:7], ["IDR", "P", "B", "B", "P", "B", "B"])
        self.assertEqual(c["dec"], list(range(40)))
        # display number = rank of the PTS
        ranks = {pts: r for r, pts in enumerate(sorted(c["pts"]))}
        self.assertEqual(c["disp"], [ranks[p] for p in c["pts"]])
        # DTS coded on I/P only, implied (null) on B
        self.assertEqual([d is None for d in c["dts"][:4]], [False, False, True, True])
        self.assertEqual(c["f"][0] & 1, 1)           # random_access_indicator on the IDR
        self.assertEqual(c["f"][0] & 16, 16)         # PES_packet_length = 0
        self.assertEqual(t["meta"]["reorder_declared"], 2)
        self.assertEqual(t["meta"]["reorder_max_frames"], 3.0)
        self.assertEqual(t["meta"]["frame_rate"], 25.0)
        self.assertEqual(t["meta"]["types"], {"IDR": 1, "P": 13, "B": 26})

    def test_dts_minus_stc_matches_the_buffer_delay_graph(self):
        mux = Mux()
        video_ibbp(mux)
        result = analyze(mux, tail_s=1.5)
        meta = table(result, VIDEO)["meta"]
        graph = next(b for b in result["graphs"]["buffers"] if b["pid"] == VIDEO)["delay_ms"]
        self.assertEqual(graph["min"], graph["max"])        # fewer than 1200 samples: no decimation
        self.assertAlmostEqual(meta["dts_stc_ms"]["min"], min(graph["min"]), delta=0.01)
        self.assertAlmostEqual(meta["dts_stc_ms"]["max"], max(graph["max"]), delta=0.01)
        c = table(result, VIDEO)["columns"]
        for dts, pts, stc, expected in zip(c["dts"], c["pts"], c["stc"], graph["min"]):
            self.assertAlmostEqual(((dts if dts is not None else pts) - stc) / 90, expected, delta=0.02)

    def test_33_bit_wrap_in_pts_dts_and_pcr_is_not_an_error(self):
        mux = Mux(pcr_start_s=(1 << 33) / 90000 - 1.0)          # PCR, PTS and DTS all wrap about 0.5 s into the stream
        video_ibbp(mux)
        audio_pes(mux, adts_frame, n=60)
        result = analyze(mux)
        self.assertEqual(codes(result), {})
        c = table(result, VIDEO)["columns"]
        self.assertTrue(any(p < 1 << 20 for p in c["pts"]) and any(p > (1 << 33) - (1 << 20) for p in c["pts"]))
        self.assertEqual(sorted(c["disp"]), list(range(40)))                       # continuous display numbers across the wrap
        self.assertEqual(c["disp"][:4], [0, 3, 1, 2])
        self.assertEqual(c["disp"][-1] > c["disp"][0], True)

    def test_flagged_pcr_discontinuity_with_matching_timestamp_jump(self):
        mux = Mux(jump=(0.80, 10.0, True))
        video_ibbp(mux, shift_after_s=0.805, shift_ticks=10 * 90000)
        result = analyze(mux)
        self.assertEqual(codes(result), {"TIMESTAMP_DISCONTINUITY": 1})
        self.assertEqual(item(result, "TIMESTAMP_DISCONTINUITY")["priority"], 3)
        t = table(result, VIDEO)
        c = t["columns"]
        row = c["packet"].index(item(result, "TIMESTAMP_DISCONTINUITY")["locations"][0]["packet"])
        self.assertEqual(c["f"][row] & 8, 8)                    # PCR segment boundary right before this row
        self.assertEqual(sum(1 for f in c["f"] if f & 8), 1)
        self.assertEqual(t["codes"][str(row)], ["TIMESTAMP_DISCONTINUITY"])
        self.assertEqual(t["meta"]["dts_stc_ms"]["max"] < 600, True)       # the STC of the new segment is used

    def test_timestamp_jump_without_pcr_jump_overflows_the_buffer_model(self):
        mux = Mux()
        video_ibbp(mux, shift_from=19, shift_ticks=3 * 90000)
        result = analyze(mux)
        found = codes(result)
        self.assertEqual(found["TIMESTAMP_DISCONTINUITY"], 1)
        self.assertGreaterEqual(found["BUFFER_DELAY_HIGH"], 20)              # 3.45 s ahead of the STC on every row after the jump
        self.assertNotIn("PTS_PCR_TIMEBASE", found)

    def test_pts_far_from_the_pcr_is_a_timebase_error_offline_and_live(self):
        mux = Mux()
        video_ibbp(mux, lead=20.0)
        result = analyze(mux)
        self.assertEqual(codes(result)["PTS_PCR_TIMEBASE"], 40)
        self.assertEqual(item(result, "PTS_PCR_TIMEBASE")["priority"], 1)
        self.assertNotIn("BUFFER_OVERFLOW_RISK", codes(result))
        live = TsAnalyzer()                                                    # keep_history=False: the cheap O(1) check
        data = mux.build(tail_s=1.0)
        for pos in range(0, len(data), 188):
            live.feed_packet(data[pos:pos + 188])
        self.assertGreater(live.timing.items[("PTS_PCR_TIMEBASE", VIDEO)]["count"], 30)


class HeaderChecks(unittest.TestCase):
    def test_pes_header_errors_and_the_timestamp_is_ignored(self):
        def edit(k, e):
            if k == 8:
                e["kw"] = {"flags": 1}
            elif k == 12:
                e["kw"] = {"bad_marker": True}
            elif k == 16:
                e["kw"] = {"header_len": 3}
        mux = Mux()
        video_ibbp(mux, edit=edit)
        result = analyze(mux)
        self.assertEqual(codes(result)["PES_HEADER_ERROR"], 3)
        self.assertNotIn("PES_NO_PTS", codes(result))                     # the unusable PTS is reported once, as a header error
        self.assertEqual(item(result, "PES_HEADER_ERROR")["priority"], 2)
        c = table(result, VIDEO)["columns"]
        self.assertEqual([c["pts"][i] for i in (8, 12, 16)], [None, None, None])
        flagged = {int(k): v for k, v in table(result, VIDEO)["codes"].items()}
        self.assertEqual({i for i, v in flagged.items() if "PES_HEADER_ERROR" in v}, {8, 12, 16})

    def test_dts_missing_when_reordered_pictures_carry_only_a_pts(self):
        def edit(k, e):
            e["dts"] = None
        mux = Mux()
        video_ibbp(mux, edit=edit)
        result = analyze(mux)
        found = codes(result)
        self.assertGreaterEqual(found["DTS_MISSING"], 10)
        self.assertNotIn("DTS_NOT_MONOTONIC", found)
        first = item(result, "DTS_MISSING")["locations"][0]
        c = table(result, VIDEO)["columns"]
        row = c["packet"].index(first["packet"])
        self.assertEqual(c["type"][row], "P")                                    # reported at the picture without a DTS

    def test_non_monotonic_explicit_dts_is_still_dts_not_monotonic(self):
        def edit(k, e):
            if e["dts"] is None:
                e["dts"] = e["pts"]                              # every picture carries both timestamps
            if k == 10:
                e["dts"] -= 2 * FRAME
        mux = Mux()
        video_ibbp(mux, edit=edit)
        found = codes(analyze(mux))
        self.assertIn("DTS_NOT_MONOTONIC", found)
        self.assertNotIn("DTS_MISSING", found)


class LiveChecks(unittest.TestCase):
    """The three O(1) checks also run in the live analyzer (keep_history=False), which keeps no table."""

    def test_live_analyzer_reports_header_errors_missing_dts_and_timebase(self):
        def edit(k, e):
            e["dts"] = None                                   # every picture PTS-only: DTS_MISSING at the reordered ones
            if k == 9:
                e["kw"] = {"flags": 1}
        mux = Mux()
        video_ibbp(mux, edit=edit, lead=0.45)
        live = TsAnalyzer()
        data = mux.build(tail_s=1.0)
        for pos in range(0, len(data), 188):
            live.feed_packet(data[pos:pos + 188])
        counts = {code: item["count"] for (code, pid), item in live.timing.items.items()}
        self.assertEqual(counts["PES_HEADER_ERROR"], 1)
        self.assertGreaterEqual(counts["DTS_MISSING"], 10)
        self.assertNotIn("DTS_NOT_MONOTONIC", counts)
        self.assertFalse(live.row_codes)                       # no per-row bookkeeping live
        self.assertFalse(live.pes_records)


class AccessUnitChecks(unittest.TestCase):
    def p_frames(self, mux, n, edit):
        sps = h264_sps(reorder=0)
        for k in range(n):
            pts = mux.stc90(0.05) + 45000 + k * FRAME
            e = {"arrive": 0.05 + k * 0.04, "pts": pts, "dts": pts, "payloads": [h264_au("IDR" if k == 0 else "P", sps=sps if k == 0 else b"", size=300)]}
            edit(k, e)
            for part in e["payloads"]:
                mux.add(VIDEO, e["arrive"], pes(0xE0, part, e["pts"], e["dts"]) if e["pts"] is not None else pes(0xE0, part))

    def test_equal_pts_on_two_consecutive_pictures(self):
        def edit(k, e):
            if k == 10:
                e["pts"] = e["dts"] = e["pts"] - FRAME      # same PTS as picture 9, DTS still advancing
                e["dts"] = e["pts"] + FRAME
        mux = Mux()
        self.p_frames(mux, 30, edit)
        found = codes(analyze(mux))
        self.assertEqual(found["PTS_DUPLICATE"], 1)

    def test_slices_split_over_pes_that_repeat_the_pts(self):
        def edit(k, e):
            if k in (5, 6):
                whole = e["payloads"][0]
                e["payloads"] = [whole[:100], whole[100:200], whole[200:]]
        mux = Mux()
        self.p_frames(mux, 30, edit)
        found = codes(analyze(mux))
        self.assertEqual(found["PTS_WITHOUT_AU"], 4)                               # two extra PES for each of the two pictures
        self.assertNotIn("PTS_DUPLICATE", found)

    def test_picture_without_pts_and_two_frames_in_one_pes(self):
        def edit(k, e):
            if k == 7:
                e["pts"] = e["dts"] = None
            if k == 12:
                e["payloads"] = [e["payloads"][0] + h264_au("P", size=300)]
        mux = Mux()
        self.p_frames(mux, 30, edit)
        result = analyze(mux)
        found = codes(result)
        self.assertEqual(found["PES_NO_PTS"], 1)
        self.assertEqual(found["MULTIPLE_AU_PER_PES"], 1)
        self.assertEqual(item(result, "MULTIPLE_AU_PER_PES")["locations"][0]["value"], 2)
        self.assertEqual(item(result, "PES_NO_PTS")["priority"], 3)               # info only (ATSC one-frame-per-PES rules)
        self.assertEqual(item(result, "MULTIPLE_AU_PER_PES")["priority"], 3)

    def test_mpeg2_field_pair_in_one_pes_is_one_frame(self):
        mux = Mux(video_type=2)
        for k in range(20):
            pts = mux.stc90(0.05) + 45000 + k * FRAME
            head = (mpeg2_seq() if k == 0 else b"")
            pair = mpeg2_picture("I" if k == 0 else "P", structure=1, gop=k == 0) + mpeg2_picture("P", structure=2)
            mux.add(VIDEO, 0.05 + k * 0.04, pes(0xE0, head + pair, pts, pts))
        result = analyze(mux)
        found = codes(result)
        self.assertNotIn("MULTIPLE_AU_PER_PES", found)
        c = table(result, VIDEO)["columns"]
        self.assertEqual(c["aus"][:3], [2, 2, 2])
        self.assertEqual(c["st"][:2], ["T", "T"])
        self.assertEqual(c["type"][:2], ["I", "P"])

    def test_two_mpeg2_frames_in_one_pes_are_flagged(self):
        mux = Mux(video_type=2)
        for k in range(20):
            pts = mux.stc90(0.05) + 45000 + k * 2 * FRAME
            head = mpeg2_seq() if k == 0 else b""
            mux.add(VIDEO, 0.05 + k * 0.08, pes(0xE0, head + mpeg2_picture("P") + mpeg2_picture("P"), pts, pts))
        self.assertEqual(codes(analyze(mux))["MULTIPLE_AU_PER_PES"], 20)


class AudioChecks(unittest.TestCase):
    def run_audio(self, audio_type, frame_fn, ticks, shifts, n=40, **kw):
        mux = Mux(video_type=None, audio_type=audio_type, rate_bps=1_500_000)
        audio_pes(mux, frame_fn, n=n, ticks=ticks, shifts=shifts, **kw)
        return analyze(mux)

    def check_codec(self, audio_type, frame_fn, ticks):
        gap = self.run_audio(audio_type, frame_fn, ticks, {10: ticks / 2})
        self.assertEqual(codes(gap, AUDIO), {"AUDIO_PTS_GAP": 1}, gap["timing_issues"])
        overlap = self.run_audio(audio_type, frame_fn, ticks, {10: -ticks / 2})
        self.assertEqual(codes(overlap, AUDIO), {"AUDIO_PTS_OVERLAP": 1})
        jitter = self.run_audio(audio_type, frame_fn, ticks, {10: 5})
        self.assertEqual(codes(jitter, AUDIO), {"AUDIO_PTS_JITTER": 1})
        clean = self.run_audio(audio_type, frame_fn, ticks, None)
        self.assertEqual(codes(clean, AUDIO), {})
        meta = table(clean, AUDIO)["meta"]
        self.assertEqual((meta["sample_rate"], meta["frames_per_pes"]), (48000, {"1": 40}))
        return gap

    def test_aac_adts(self):
        gap = self.check_codec(0x0F, adts_frame, 1920)
        self.assertEqual(item(gap, "AUDIO_PTS_GAP")["priority"], 2)
        self.assertEqual(table(gap, AUDIO)["meta"]["samples_per_frame"], 1024)

    def test_mpeg_audio_layer_ii(self):
        self.check_codec(0x03, mp2_frame, 2160)

    def test_ac3(self):
        self.check_codec(0x81, ac3_frame, 2880)

    def test_eac3_counts_only_independent_substream_zero(self):
        def pair():
            return eac3_frame(0, 0) + eac3_frame(1, 0)             # independent frame followed by a dependent one
        self.check_codec(0x87, pair, 2880)
        mux = Mux(video_type=None, audio_type=0x87, rate_bps=1_500_000)
        audio_pes(mux, pair, n=10, ticks=2880)
        c = table(analyze(mux), AUDIO)["columns"]
        self.assertEqual(c["frames"], [1] * 10)
        self.assertEqual(c["samples"], [1536] * 10)

    def test_44100_rounding_is_not_jitter(self):
        mux = Mux(video_type=None, audio_type=0x0F, rate_bps=1_500_000)
        for k in range(60):
            pts = round(mux.stc90(0.05) + 18000 + k * 1024 * 90000 / 44100)
            mux.add(AUDIO, 0.05 + k * 1024 / 44100, pes(0xC0, adts_frame(44100), pts, length=None))
        result = analyze(mux)
        self.assertEqual(codes(result, AUDIO), {})
        self.assertEqual(table(result, AUDIO)["meta"]["sample_rate"], 44100)

    def test_audio_with_several_frames_per_pes(self):
        result = self.run_audio(0x0F, adts_frame, 1920, None, frames=4)
        self.assertEqual(codes(result, AUDIO), {})
        self.assertEqual(table(result, AUDIO)["meta"]["frames_per_pes"], {"4": 40})

    def test_stc_drift_needs_60_seconds_and_10_ppm(self):
        def long(ppm, n):
            mux = Mux(video_type=None, audio_type=0x0F, rate_bps=1_000_000, pcr_period_s=0.1)
            audio_pes(mux, adts_frame, n=n, rate_ppm=ppm)
            return analyze(mux)
        drift = long(50, 4300)                                                  # 91.7 s
        self.assertEqual(codes(drift, AUDIO), {"TIMESTAMP_STC_DRIFT": 1})
        self.assertAlmostEqual(item(drift, "TIMESTAMP_STC_DRIFT")["locations"][0]["value"], 50, delta=2.0)
        self.assertAlmostEqual(table(drift, AUDIO)["meta"]["drift_ppm"], 50, delta=2.0)
        self.assertEqual(codes(long(0, 4300), AUDIO), {})
        self.assertEqual(codes(long(50, 2500), AUDIO), {})                      # only 53 s: below the 60 s span


class VideoCadence(unittest.TestCase):
    def test_pulldown_cadence_is_not_irregular_or_a_rate_mismatch(self):
        mux = Mux(video_type=2)
        pts = mux.stc90(0.05) + 45000
        arrive = 0.05
        for k in range(60):
            rff = k % 2 == 1                                   # 24p content: alternately two and three field periods
            head = mpeg2_seq(rate_code=4) if k == 0 else b""
            mux.add(VIDEO, arrive, pes(0xE0, head + mpeg2_picture("I" if k == 0 else "P", rff=rff), round(pts)))
            step = 4504.5 if rff else 3003
            pts += step
            arrive += step / 90000
        result = analyze(mux)
        found = codes(result)
        self.assertNotIn("TIMESTAMP_IRREGULAR", found)
        self.assertNotIn("FRAME_RATE_MISMATCH", found)
        meta = table(result, VIDEO)["meta"]
        self.assertAlmostEqual(meta["frame_rate"], 30000 / 1001, places=2)
        self.assertEqual(table(result, VIDEO)["columns"]["st"][:2], ["F", "R"])

    def test_vui_rate_that_the_timestamps_do_not_follow(self):
        mux = Mux()
        sps = h264_sps(reorder=0, ticks=1, scale=100)             # declares 50 fps, progressive
        for k in range(30):
            pts = mux.stc90(0.05) + 45000 + k * FRAME             # but the pictures are 40 ms apart
            mux.add(VIDEO, 0.05 + k * 0.04, pes(0xE0, h264_au("IDR" if k == 0 else "P", sps=sps if k == 0 else b""), pts, pts))
        result = analyze(mux)
        found = codes(result)
        self.assertEqual(found["FRAME_RATE_MISMATCH"], 1)
        location = item(result, "FRAME_RATE_MISMATCH")["locations"][0]
        self.assertEqual((location["value"], location["expected"]), (40.0, 20.0))

    def test_reorder_deeper_than_declared(self):
        mux = Mux()
        video_ibbp(mux, sps_reorder=1)                            # PTS - DTS reaches 3 frames, the SPS says 1 reordered frame
        result = analyze(mux)
        self.assertEqual(codes(result), {"REORDER_DEPTH": 1})
        location = item(result, "REORDER_DEPTH")["locations"][0]
        self.assertEqual((location["value"], location["expected"]), (3.0, 1))


class SpsParsing(unittest.TestCase):
    def test_h264_vui_bitstream_restriction(self):
        info = parse_sps(h264_sps(reorder=2)[4:])
        self.assertEqual((info["max_num_reorder_frames"], info["frame_rate"]), (2, 25.0))
        self.assertNotIn("max_num_reorder_frames", parse_sps(h264_sps(reorder=None)[4:]))

    def test_hevc_sps_reorder_of_the_highest_sub_layer(self):
        w = BitWriter().u(4, 0).u(3, 1).u(1, 1)                               # vps id, max_sub_layers_minus1 = 1, nesting
        w.u(2, 0).u(1, 0).u(5, 1).u(32, 0x60000000).u(48, 0).u(8, 90)         # profile_tier_level (general)
        w.u(1, 0).u(1, 0)                                                       # sub-layer 0: no profile, no level present
        w.u(2 * 7, 0)                                                           # reserved_zero_2bits for i in sub_layers..7
        w.ue(0).ue(1).ue(320).ue(240).u(1, 0).ue(0).ue(0).ue(4)                 # sps id, 4:2:0, size, no conformance, depth, poc
        w.u(1, 1)                                                               # sub_layer_ordering_info_present_flag
        w.ue(4).ue(1).ue(0)                                                     # sub-layer 0: dec buffering, reorder 1, latency
        w.ue(5).ue(3).ue(0)                                                     # sub-layer 1 (highest): reorder 3
        scanner = HevcScanner()
        scanner._sps(w.rbsp())
        self.assertEqual(scanner.sps_info["max_num_reorder_pics"], 3)
        self.assertEqual(scanner.reorder_declared, 3)


class Acceptance(unittest.TestCase):
    def test_timing_issue_counts_equal_the_table_problem_counts(self):
        def edit(k, e):
            if k == 9:
                e["kw"] = {"flags": 1}
            if k == 20:
                e["dts"] = None
        mux = Mux()
        video_ibbp(mux, edit=edit, shift_from=25, shift_ticks=3 * 90000)          # a header error, a missing DTS and a timestamp jump
        audio_pes(mux, adts_frame, n=60, shifts={30: 960})
        result = analyze(mux)
        from streamscope.timing import PES_ROW_CODES
        self.assertGreaterEqual(len(codes(result)), 4)
        for pid in (VIDEO, AUDIO):
            expected = {c: n for c, n in codes(result, pid).items() if c in PES_ROW_CODES}
            self.assertEqual(table(result, pid)["meta"]["problems"], expected)
            rows = sum(len(v) for v in table(result, pid)["codes"].values())
            self.assertEqual(rows, sum(expected.values()))


class MissingPcr(unittest.TestCase):
    def test_program_pcr_pid_without_pcr(self):
        mux = Mux(with_pcr=False)
        video_ibbp(mux)
        result = analyze(mux)
        self.assertEqual(codes(result), {"PCR_MISSING": 1})
        t = table(result, VIDEO)
        self.assertEqual(t["meta"]["stc_source"], "none")
        self.assertEqual(set(t["columns"]["stc"]), {None})
        self.assertEqual(set(t["columns"]["t"]), {None})
        self.assertEqual(item(result, "PCR_MISSING")["pid"], 0x1FF)


class RowCap(unittest.TestCase):
    def test_rows_beyond_the_cap_are_kept_only_when_they_carry_a_code(self):
        old = pesbuild.PES_TABLE_MAX_ROWS
        pesbuild.PES_TABLE_MAX_ROWS = 1000
        try:
            mux = Mux(video_type=None, audio_type=0x0F, rate_bps=1_000_000, pcr_period_s=0.1)
            audio_pes(mux, adts_frame, n=1200, shifts={1100: 960, 1150: 960})
            result = analyze(mux)
        finally:
            pesbuild.PES_TABLE_MAX_ROWS = old
        t = table(result, AUDIO)
        meta = t["meta"]
        self.assertEqual((meta["rows_total"], meta["rows_stored"], meta["truncated"]), (1200, 1006, True))
        self.assertEqual(meta["problems"], {"AUDIO_PTS_GAP": 2})
        self.assertEqual(meta["pts_coded"], 1200)                                # statistics cover every row
        n = t["columns"]["n"]
        self.assertEqual(n[:1000], list(range(1000)))
        self.assertEqual(n[1000:], [1099, 1100, 1101, 1149, 1150, 1151])
        self.assertEqual(sorted(len(v) for v in t["codes"].values()), [1, 1])
        self.assertEqual({n[int(p)] for p in t["codes"]}, {1100, 1150})


class Endpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mux = Mux()
        video_ibbp(mux)
        audio_pes(mux, adts_frame, n=60)
        cls.result = analyze(mux)
        cls.directory = tempfile.TemporaryDirectory()
        cls.store = Store(Path(cls.directory.name) / "t.db")
        cls.id = cls.store.create_analysis("a.ts")
        cls.store.finish_analysis(cls.id, cls.result)
        cls.old = cls.store.create_analysis("old.ts")
        cls.store.finish_analysis(cls.old, {"analyzer_version": 5})

        class Handler(ApiHandler):
            manager = SimpleNamespace(store=cls.store, settings={})

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.directory.cleanup()

    def get(self, path):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read()), dict(response.getheaders())

    def test_public_result_strips_the_blobs_and_keeps_everything_else(self):
        public = pestable.public_result(self.result)
        self.assertNotIn("blob", json.dumps(public))
        self.assertIn("blob", json.dumps(self.result))
        for pid, meta in public["pes_table"]["pids"].items():
            self.assertEqual(set(meta["data"]), {"encoding", "raw_bytes"})
            self.assertEqual({k: v for k, v in meta.items() if k != "data"},
                             {k: v for k, v in self.result["pes_table"]["pids"][pid].items() if k != "data"})
        self.assertEqual({k: v for k, v in public.items() if k != "pes_table"}, {k: v for k, v in self.result.items() if k != "pes_table"})
        self.assertEqual(pestable.public_result({"a": 1}), {"a": 1})
        self.assertIsNone(pestable.public_result(None))
        self.assertIn("blob", json.dumps(self.result))                            # the input is not modified

    def test_table_round_trips_the_columns(self):
        t = table(self.result, VIDEO)
        rows = t["meta"]["rows_stored"]
        for column in ("n", "packet", "bytes", "pts", "dts", "stc", "t", "f", "pkts", "type", "st", "aus", "dec", "disp"):
            self.assertEqual(len(t["columns"][column]), rows, column)
        self.assertEqual(t["pid"], VIDEO)
        self.assertEqual(pestable.decode(self.result["pes_table"]["pids"][str(VIDEO)]["data"])["packet"], t["columns"]["packet"])
        with self.assertRaises(KeyError):
            pestable.table(self.result, 999)
        with self.assertRaises(KeyError):
            pestable.table({"analyzer_version": 5}, VIDEO)

    def test_analysis_endpoint_has_no_blob_and_pes_table_endpoint_decodes(self):
        status, body, _ = self.get(f"/api/analysis/{self.id}")
        self.assertEqual(status, 200)
        self.assertNotIn("blob", json.dumps(body))
        self.assertEqual(body["result"]["pes_table"]["pids"][str(VIDEO)]["rows_total"], 40)
        status, body, headers = self.get(f"/api/analysis/{self.id}/pes-table?pid={VIDEO}")
        self.assertEqual((status, body["pid"], body["kind"], headers["Cache-Control"]), (200, VIDEO, "video", "no-store"))
        self.assertEqual(len(body["columns"]["packet"]), 40)
        self.assertEqual(body["meta"]["codec"], "H.264/AVC video")
        status, body, _ = self.get(f"/api/analysis/{self.id}/pes-table?pid=0x101")
        self.assertEqual((status, body["kind"]), (200, "audio"))

    def test_endpoint_errors(self):
        self.assertEqual(self.get(f"/api/analysis/{self.id}/pes-table?pid=abc")[0], 400)
        self.assertEqual(self.get(f"/api/analysis/{self.id}/pes-table")[0], 400)
        status, body, _ = self.get(f"/api/analysis/{self.id}/pes-table?pid=999")
        self.assertEqual((status, body), (404, {"error": pestable.NO_TABLE}))
        self.assertEqual(self.get(f"/api/analysis/{self.old}/pes-table?pid=256")[0], 404)
        self.assertEqual(self.get("/api/analysis/9999/pes-table?pid=256")[0], 404)
        self.assertEqual(self.get(f"/api/analysis/{self.old}")[0], 200)           # an old analysis still loads


class ScannerOffsets(unittest.TestCase):
    def au_stream(self):
        sps = h264_sps(reorder=2)
        data = bytearray()
        kinds = []
        for k in range(300):
            kind = "IDR" if k % 60 == 0 else ("P" if k % 3 == 0 else "B")
            kinds.append(kind)
            data += h264_au(kind, sps=sps if kind == "IDR" else b"", size=3000 + (k % 7) * 111)
        return bytes(data), kinds

    def test_au_log_offsets_do_not_depend_on_the_chunking(self):
        import random
        data, kinds = self.au_stream()
        logs = []
        for seed in (1, 2, 3, None):
            scanner = H264Scanner()
            scanner.au_log = []
            if seed is None:
                scanner.feed(data)
            else:
                rng, pos = random.Random(seed), 0
                while pos < len(data):
                    step = rng.choice([1, 7, 100, 1000, 65536])
                    scanner.feed(data[pos:pos + step])
                    pos += step
            scanner.finish()
            logs.append(scanner.au_log)
        self.assertEqual(logs[0], logs[1])
        self.assertEqual(logs[0], logs[2])
        self.assertEqual(logs[0], logs[3])
        self.assertEqual([t for _, t, _ in logs[0]], kinds)
        starts = [o for o, _, _ in logs[0]]
        self.assertEqual(starts[0], 0)
        self.assertTrue(all(data[o:o + 4] == b"\x00\x00\x00\x01" for o in starts))
        self.assertEqual(starts, sorted(starts))

    def test_mpeg2_hevc_vvc_logs_exist(self):
        scanner = Mpeg2Scanner()
        scanner.au_log = []
        data = mpeg2_seq() + b"".join(mpeg2_picture(kind) for kind in "IPBBPBB")
        for pos in range(0, len(data), 37):
            scanner.feed(data[pos:pos + 37])
        scanner.feed(bytes(40))
        self.assertEqual([t for _, t, _ in scanner.au_log], list("IPBBPBB"))
        self.assertEqual(scanner.au_log[0][0], 0)                                # the sequence header opens the first AU
        self.assertEqual(scanner.reorder_declared, 1)
        for cls in (HevcScanner, VvcScanner):
            s = cls()
            s.au_log = []
            s.feed(b"\x00\x00\x01\x46\x01\x50" + bytes(8) + b"\x00\x00\x01\x46\x01\x50" + bytes(8))
            s.finish()
            self.assertIsInstance(s.au_log, list)

    def test_join_assigns_access_units_to_the_pes_that_contain_their_first_byte(self):
        rows = join_access_units([(10, "IDR", "T"), (50, "B", "B"), (140, "P", "F"), (260, "B", "F"), (270, "B", "F")],
                                 [(0, 100), (100, 200), (250, 300)])
        self.assertEqual(rows[100], ["IDR", "T", 2, 1, 0])            # a field pair is one frame
        self.assertEqual(rows[200], ["P", "F", 1, 1, 2])
        self.assertEqual(rows[300], ["B", "F", 2, 2, 3])


AC3_GOLDEN = {
    "codec": "E-AC-3",
    "extended_channels": "dependent substream present: more than 5.1 channels (for example 7.1) or additional programme components",
    "frames": {"AC-3": 3, "E-AC-3 dependent": 1, "E-AC-3 independent": 2, "E-AC-3 reserved": 1}, "parse_errors": 0,
    "substreams": {
        "ac3": {"bitrate_kbps": 192, "bsid": 8, "channels": "2/0", "sample_rate": 48000},
        "eac3_dependent_0": {"bitrate_kbps": 128, "blocks_per_frame": 6, "bsid": 16, "channels": "3/2", "sample_rate": 48000},
        "eac3_independent_0": {"bitrate_kbps": 128, "blocks_per_frame": 6, "bsid": 16, "channels": "3/2", "sample_rate": 48000},
        "eac3_independent_1": {"bitrate_kbps": 384, "blocks_per_frame": 2, "bsid": 16, "channels": "3/2", "sample_rate": 48000},
        "eac3_reserved_7": {"bitrate_kbps": 0, "blocks_per_frame": 6, "bsid": 31, "channels": "3/2 + LFE", "sample_rate": 0}}}


class Ac3Refactor(unittest.TestCase):
    def test_ac3_scanner_output_is_identical_to_the_pre_refactor_output(self):
        """AC3_GOLDEN was produced by the Ac3Scanner of baseline 063cff6 (before ac3_frame_info) on this input."""
        scanner = Ac3Scanner()
        scanner.pes(ac3_frame() * 3 + eac3_frame(0, 0) + eac3_frame(1, 0) + eac3_frame(0, 1, blocks_code=1) + b"\x0b\x77" + b"\xff" * 10)
        self.assertEqual(scanner.finish(), AC3_GOLDEN)
        self.assertEqual(ac3_frame_info(ac3_frame()), (768, 1536, 48000, "ac3", 0))
        self.assertEqual(ac3_frame_info(eac3_frame(1, 2)), (512, 1536, 48000, "dependent", 2))

    def test_audio_frames_walks_by_length_and_skips_a_continued_frame(self):
        frame = adts_frame(48000, 200)
        payload = frame[120:] + frame * 3                                       # tail of a frame from the previous PES first
        self.assertEqual(audio_frames("aac", payload), (3, 3072, 48000))
        self.assertEqual(audio_frames("mpeg-audio", mp2_frame() * 2), (2, 2304, 48000))
        self.assertEqual(audio_frames("ac3", ac3_frame() * 2), (2, 3072, 48000))
        self.assertIsNone(audio_frames("ac4", b"\x00" * 100))
        # a last frame that continues in the next PES still counts here
        self.assertEqual(audio_frames("aac", frame * 2 + frame[:50])[0], 3)


class Performance(unittest.TestCase):
    def test_post_pass_cost_per_row(self):
        """build_pes_table over about 430k fabricated PES rows (150k pictures and 281k audio PES) on a consistent clock."""
        analyzer = TsAnalyzer(keep_history=True)
        analyzer.streams = {VIDEO: {"pid": VIDEO, "kind": "video", "stream_type": 0x1B, "stream_type_name": "H.264/AVC video",
                                    "program_number": 1, "codec": "h264"},
                            AUDIO: {"pid": AUDIO, "kind": "audio", "stream_type": 0x0F, "stream_type_name": "AAC", "program_number": 1,
                                    "codec": "aac"}}
        analyzer.pmts = {1: {"pcr_pid": 0x1FF}}
        analyzer.pcr_pid = 0x1FF
        rows = 150_000                       # video pictures at 25 fps (270 packets each at 4000 PCR ticks per packet)
        audio_rows = rows * 3600 // 1920
        analyzer.pcr_samples = [(i, 27_000_000 * 100 + i * 4000) for i in range(0, rows * 270 + 90, 90)]
        for k in range(rows):
            first = k * 270
            analyzer.pes_records[VIDEO].append([first, first + 3, 560, 9_000_000 + k * 3600 + 45000 + 3600,
                                                9_000_000 + k * 3600 + 45000, 16, 19, 4])
        for j in range(audio_rows):
            analyzer.pes_records[AUDIO].append([j * 144 + 5, j * 144 + 6, 360, 9_000_000 + j * 1920 + 18000, None, 0, 14, 2])
        started = time.time()
        table_ = analyzer.build_pes_table({}, {AUDIO: {r[0]: (1, 1024, 48000) for r in analyzer.pes_records[AUDIO]}},
                                          {VIDEO: {"frame_rate": 25.0}}, {})
        total = rows + audio_rows
        elapsed = time.time() - started
        meta = table_["pids"][str(VIDEO)]
        self.assertEqual(meta["problems"], {})
        self.assertEqual(table_["pids"][str(AUDIO)]["problems"], {})
        self.assertEqual(meta["rows_total"], rows)
        self.assertEqual(meta["truncated"], rows > pesbuild.PES_TABLE_MAX_ROWS)
        self.assertLess(elapsed / total, 40e-6, f"{elapsed:.1f}s for {total} rows")           # measured: about 10 us per row
        print(f"\n[perf] build_pes_table: {elapsed:.2f}s for {total} PES rows ({elapsed / total * 1e6:.1f} us/row)")


if __name__ == "__main__":
    unittest.main()
