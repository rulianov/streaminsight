"""Cycle 23 W1: TR 101 290 correctness (audit A1, A2, A3, A4, A7, A8, A9, A11) on synthetic TS."""
from __future__ import annotations

import unittest

from streamscope.analyzer import TR101290, TsAnalyzer
from streamscope.timing import CHECKS

from .synth import AUDIO, DATA_PIDS, SUBS, VIDEO, Mux, analyze, errors


class Clean(unittest.TestCase):
    def test_a_clean_stream_has_no_errors(self):
        self.assertEqual(errors(analyze(Mux(data_period=1.0))), {})


class PtsOnDataPids(unittest.TestCase):  # A1
    def test_sporadic_subtitle_teletext_private_pes_raise_no_pts_error(self):
        for period in (1.0, 2.5, 10.0):
            with self.subTest(period=period):
                a = analyze(Mux(seconds=12, data_period=period))
                self.assertEqual(errors(a), {})
                self.assertEqual({a.streams[p]["kind"] for p in DATA_PIDS}, {"data"})
                if period < 5:  # the gap is still measured, as information
                    self.assertGreater(a.pes[SUBS]["max_pts_gap_s"], 0.7)
                self.assertNotIn("PTS_REPETITION", {r["code"] for r in a.timing.report()})

    def test_video_and_audio_gaps_over_700_ms_still_raise_pts_error(self):
        a = analyze(Mux(seconds=6, stop_pids={AUDIO: (2.0, 3.0)}, data_period=1.0))
        self.assertEqual(dict(a.error_pids["PTS_error"]), {AUDIO: 1})
        self.assertEqual(errors(a), {"PTS_error": 1})
        b = analyze(Mux(seconds=6, stop_pids={VIDEO: (2.0, 2.5)}))  # 500 ms: below the limit (PCR also on VIDEO)
        self.assertNotIn("PTS_error", errors(b))


class PcrDiscontinuity(unittest.TestCase):  # A2, A3
    def test_flagged_jump_of_60_s_either_way_raises_nothing(self):
        for jump in (-60.0, 60.0):
            with self.subTest(jump=jump):
                a = analyze(Mux(seconds=8, jump_at=4.0, jump_s=jump, jump_flag=True, data_period=1.0))
                self.assertEqual(errors(a), {})

    def test_unflagged_jump_of_500_ms_is_exactly_one_pcr_discontinuity_error(self):
        a = analyze(Mux(seconds=8, jump_at=4.0, jump_s=0.5, jump_flag=False))
        self.assertEqual(errors(a), {"PCR_discontinuity_error": 1})
        self.assertEqual(dict(a.error_pids["PCR_discontinuity_error"]), {VIDEO: 1})

    def test_unflagged_backward_jump_is_a_discontinuity_and_psi_stays_quiet(self):
        a = analyze(Mux(seconds=8, jump_at=4.0, jump_s=-30.0, jump_flag=False))
        self.assertEqual(errors(a), {"PCR_discontinuity_error": 1})

    def test_unflagged_150_ms_jump_counts_as_discontinuity_not_repetition(self):
        a = analyze(Mux(seconds=6, jump_at=3.0, jump_s=0.15, jump_flag=False))
        self.assertEqual(errors(a), {"PCR_discontinuity_error": 1})

    def test_analysis_clock_bridges_the_jump(self):
        a = analyze(Mux(seconds=8, jump_at=4.0, jump_s=-60.0))
        self.assertAlmostEqual(a.analysis_time(), 8.0, delta=0.1)


class PcrRepetition(unittest.TestCase):  # A4
    def test_pcr_every_60_ms_errors_at_the_40_ms_limit_only(self):
        strict = analyze(Mux(seconds=3, pcr_period=0.06))
        self.assertGreater(errors(strict).get("PCR_interval_40ms", 0), 40)      # 2.10.0: outside TR 101 290
        self.assertEqual(set(errors(strict)), {"PCR_interval_40ms"})
        iso = analyze(Mux(seconds=3, pcr_period=0.06), pcr_repetition_limit_ms=100)
        self.assertEqual(errors(iso), {})
        self.assertIn("PCR_INTERVAL_40MS", {r["code"] for r in iso.timing.report()})
        self.assertGreater(iso.pcr_over_40ms, 40)

    def test_pcr_every_30_ms_is_clean_and_120_ms_errors_with_either_limit(self):
        self.assertEqual(errors(analyze(Mux(seconds=3, pcr_period=0.03))), {})
        for limit in (40, 100):
            a = analyze(Mux(seconds=3, pcr_period=0.12), pcr_repetition_limit_ms=limit)
            self.assertIn("PCR_repetition_error", errors(a))

    def test_report_wording_follows_the_limit(self):
        self.assertIn("100 ms", TR101290["PCR_repetition_error"][1])    # 2.10.0: always 100 ms
        self.assertIn("40 ms", TR101290["PCR_interval_40ms"][1])
        rows = {r["code"]: r for r in TsAnalyzer(pcr_repetition_limit_ms=100).tr101290()}
        self.assertIn("100 ms", rows["PCR_repetition_error"]["description"])
        self.assertEqual(CHECKS["PCR_REPETITION"][3], 100)
        iso = analyze(Mux(seconds=2, pcr_period=0.12), pcr_repetition_limit_ms=100)
        limit = {r["code"]: r["limit"] for r in iso.timing.report()}["PCR_REPETITION"]
        self.assertEqual(limit, 100)
        self.assertIn("TR 101 290 2.3a", CHECKS["PCR_REPETITION"][4])

    def test_invalid_settings_are_refused(self):
        with self.assertRaises(ValueError):
            TsAnalyzer(pcr_repetition_limit_ms=60)
        with self.assertRaises(ValueError):
            TsAnalyzer(psi_profile="isdb")


class PmtPerProgram(unittest.TestCase):  # A7
    def test_mpts_with_one_pmt_stopped_errors_for_that_program_only(self):
        a = analyze(Mux(seconds=5, programs=2, stop_pmt=(2, 2.0)))
        self.assertEqual(set(errors(a)), {"PMT_error"})
        self.assertEqual(set(a.error_pids["PMT_error"]), {0x1001})
        self.assertGreaterEqual(a.errors["PMT_error"], 4)

    def test_mpts_clean(self):
        self.assertEqual(errors(analyze(Mux(seconds=3, programs=3))), {})


class PatChecks(unittest.TestCase):  # A8
    def test_non_zero_table_id_on_pid_0_is_a_pat_error(self):
        a = analyze(Mux(seconds=1, pat_table_id=0x02))
        self.assertGreater(errors(a).get("PAT_error", 0), 5)
        self.assertEqual(set(a.error_pids["PAT_error"]), {0})

    def test_scrambled_pid_0_is_a_pat_error(self):
        mux = Mux(seconds=0.2)
        a = TsAnalyzer()
        for _, packet in mux.packets():
            a.feed_packet(packet)
        a.feed_packet(mux.pkt(0, b"\x00", scrambled=True))
        self.assertEqual(errors(a), {"PAT_error": 1})


class Continuity(unittest.TestCase):  # A9
    def test_one_duplicate_is_allowed_a_second_is_a_cc_error(self):
        mux, a = Mux(), TsAnalyzer()
        payload = b"\x00\x00\x01\xe0" + bytes(180)
        a.feed_packet(mux.pkt(0x200, payload, cc=4))
        a.feed_packet(mux.pkt(0x200, payload, cc=4))      # first duplicate: allowed
        self.assertEqual(errors(a), {})
        a.feed_packet(mux.pkt(0x200, payload, cc=4))      # third identical CC
        self.assertEqual(errors(a), {"CC_error": 1})
        self.assertEqual(a.cc_missing, 0)
        a.feed_packet(mux.pkt(0x200, payload, cc=5))
        a.feed_packet(mux.pkt(0x200, payload, cc=5))      # a new single duplicate is allowed again
        self.assertEqual(errors(a), {"CC_error": 1})

    def test_packets_with_tei_raise_transport_error_only(self):
        mux, a = Mux(), TsAnalyzer()
        a.feed_packet(mux.pkt(0x200, b"x", cc=0))
        a.feed_packet(mux.pkt(0x1555, b"x", cc=9, tei=True))   # corrupted header: random PID and CC
        a.feed_packet(mux.pkt(0x200, b"x", cc=7, tei=True))
        a.feed_packet(mux.pkt(0x200, b"x", cc=1))
        self.assertEqual(errors(a), {"Transport_error": 2})
        self.assertNotIn(0x1555, a.pid_packets)
        self.assertEqual(a.tei_errors, 2)


class SdtProfile(unittest.TestCase):  # A11
    def test_absent_sdt_is_an_error_in_dvb_only(self):
        self.assertEqual(errors(analyze(Mux(seconds=5, with_sdt=False))), {})
        dvb = analyze(Mux(seconds=5, with_sdt=False), psi_profile="dvb")
        self.assertEqual(set(errors(dvb)), {"SDT_error"})
        self.assertIn("DVB", {r["code"]: r for r in dvb.tr101290()}["SDT_error"]["description"])

    def test_sdt_that_stops_is_an_error_in_both_profiles(self):
        for profile in ("atsc", "dvb"):
            a = analyze(Mux(seconds=6, sdt_until=2.0), psi_profile=profile)
            with self.subTest(profile=profile):
                self.assertIn("SDT_error", errors(a))


if __name__ == "__main__":
    unittest.main()
