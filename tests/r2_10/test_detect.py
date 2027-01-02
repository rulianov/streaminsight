"""2.10.0 acceptance checks A1 to A6: one fault at a time in a generated stream, live (datagrams) and as a file."""
import unittest

from streamscope import tr101290
from streamscope.analyzer import mpeg_crc32

from .streams import (AUDIO, DVB_TABLES, EIT_OTHER, NIT, NIT_OTHER, PAT, SDT_OTHER, TDT, TOT, VIDEO, as_file, build, live,
                      raised)

BOTH = ("live", "file")


def between(start, end, what, **changes):
    """Change the items of one name (None: every item) in a time range; no changes: drop them."""
    def change(t, name, item):
        if (what is None or name == what) and start <= t < end:
            return {**item, **changes} if changes else None
        return item
    return change


def once(at, what, **changes):
    done = []

    def change(t, name, item):
        if t == 0:
            done.clear()
        if name == what and t >= at and not done:
            done.append(True)
            return {**item, **changes}
        return item
    return change


def moved(name, period):
    pid, section, _, offset = DVB_TABLES[name]
    return (pid, section, period, offset)


def pcr_step(at, ms):
    """The clock and the time stamps jump together."""
    def change(t, name, item):
        if t < at or name not in ("video", "audio"):
            return item
        return {**item, "lead": item["lead"] + ms / 1000, **({"pcr_shift": round(ms * 27_000)} if name == "video" else {})}
    return change


def cc_skip(at):
    return lambda t, name, item: {**item, "cc_shift": 1} if name == "video" and t >= at else item


def two_bad(at):
    done = []

    def change(t, name, item):
        if t == 0:
            done.clear()
        if t >= at and len(done) < 2:
            done.append(True)
            return {**item, "bad_sync": True}
        return item
    return change


# number -> (analyzer key, seconds, build arguments, where it is checked)
FAULTS = {
    "1.1": ("TS_sync_loss", 6, {"change": two_bad(3.0)}, BOTH),
    "1.2": ("Sync_byte_error", 6, {"change": once(3.0, "video", bad_sync=True)}, BOTH),
    "1.3": ("PAT_error", 8, {"change": between(3.0, 8.0, "pat")}, BOTH),
    "1.4": ("CC_error", 6, {"change": cc_skip(3.0)}, BOTH),
    "1.5": ("PMT_error", 8, {"change": between(3.0, 8.0, "pmt")}, BOTH),
    "1.6": ("PID_error", 14, {"change": between(3.0, 10.0, "audio")}, ("file",)),       # live: the receiver, tests of 2.4
    "2.1": ("Transport_error", 6, {"change": once(3.0, "video", tei=True)}, BOTH),
    "2.2": ("CRC_error", 6, {"change": once(3.0, "pmt", damage=True)}, BOTH),
    "2.3a": ("PCR_repetition_error", 8, {"change": lambda t, n, i: ({k: v for k, v in i.items() if k != "pcr"}
                                                                    if n == "video" and 3.0 <= t < 3.12 else i)}, BOTH),
    "2.3b": ("PCR_discontinuity_error", 8, {"change": pcr_step(3.0, 400)}, BOTH),
    "2.4": ("PCR_accuracy", 8, {"change": once(3.0, "video", pcr_shift=54)}, ("file",)),  # live: measured by the receiver
    "2.5": ("PTS_error", 8, {"change": between(3.0, 4.5, "video", pts=False)}, BOTH),
    "2.6": ("CAT_error", 14, {"change": between(1.0, 14.0, "audio", scrambled=True)}, BOTH),
    "3.1a": ("NIT_actual_error", 40, {"change": between(6.0, 40.0, "nit")}, BOTH),
    "3.1b": ("NIT_other_error", 40, {"tables": {"nit_o": (0x10, NIT_OTHER, 12.0, 0.5)}}, BOTH),
    "3.2": ("SI_repetition_error", 12, {"tables": {"sdt": moved("sdt", 3.0)}}, BOTH),
    "3.3": ("Buffer_error", 8, {"change": between(3.0, 4.0, "video", lead=-0.05)}, BOTH),
    "3.4": ("Unreferenced_PID", 6, {"tables": {"extra": (0x1FE, bytes(8), 0.5, 0.6)}}, ("file",)),
    "3.5a": ("SDT_error", 12, {"change": between(3.0, 12.0, "sdt")}, BOTH),
    "3.5b": ("SDT_other_error", 40, {"tables": {"sdt_o": (0x11, SDT_OTHER, 12.0, 0.5)}}, BOTH),
    "3.6a": ("EIT_actual_error", 12, {"change": lambda t, n, i: None if n in ("eit_p", "eit_f") and t >= 3.0 else i}, BOTH),
    "3.6b": ("EIT_other_error", 40, {"tables": {"eit_o": (0x12, EIT_OTHER, 12.0, 0.5)}}, BOTH),
    "3.6c": ("EIT_PF_error", 12, {"tables": {"eit_f": None}}, BOTH),
    "3.7": ("RST_error", 6, {"tables": {"bad": (0x13, TDT, 2.0, 3.0)}}, BOTH),
    "3.8": ("TDT_error", 75, {"change": between(5.0, 75.0, "tdt")}, BOTH),
    "3.10": ("Data_delay_error", 8, {"change": between(3.0, 4.0, "audio", lead=2.0)}, BOTH),
}
# what comes with a fault by the standard itself
# A packet that is skipped (bad sync, transport error) is also a continuity gap and, in a file, moves the bytes after it; a
# silent PID has no time stamps either; a PCR gap above 100 ms is both 2.3a and 2.3b; a table later than its own limit is
# also later than its repetition limit (3.2).
ALSO = {"1.1": {"CC_error", "PCR_accuracy"}, "1.2": {"CC_error", "PCR_accuracy"}, "1.6": {"PTS_error"},
        "2.1": {"CC_error"}, "2.3a": {"PCR_discontinuity_error"}, "2.3b": {"PCR_repetition_error", "PCR_accuracy"},
        "3.1b": {"SI_repetition_error"}, "3.2": {"SDT_error"}, "3.5a": {"SI_repetition_error"}, "3.5b": {"SI_repetition_error"},
        "3.6c": {"EIT_actual_error"},
        "3.6b": {"SI_repetition_error"}}
# A file is judged in the "atsc" profile, where a missing NIT or TDT is no error: another table on their PID is.
FILE_FAULTS = {"3.1a": (8, {"tables": {"bad": (0x10, TDT, 2.0, 3.0)}}), "3.6a": (8, {"tables": {"bad": (0x12, TDT, 2.0, 3.0)}}),
               "3.8": (8, {"tables": {"bad": (0x14, NIT, 2.0, 3.0)}})}


class EveryIndicatorTest(unittest.TestCase):
    def test_all_indicators_have_a_fault(self):
        self.assertEqual(set(FAULTS), {r["no"] for r in tr101290.indicators() if r["code"]})

    def test_clean_streams_raise_nothing_for_ten_minutes(self):
        for dvb, profile in ((True, "dvb"), (False, "atsc")):
            with self.subTest(profile=profile):
                self.assertEqual(raised(live(build(600, dvb=dvb), profile)), set())
        for dvb in (True, False):
            with self.subTest(file=dvb):
                self.assertEqual(as_file(build(60, dvb=dvb)), set())

    def test_each_fault(self):
        for number, (key, seconds, arguments, where) in FAULTS.items():
            for how in where:
                with self.subTest(no=number, how=how):
                    length, changes = FILE_FAULTS.get(number, (seconds, arguments)) if how == "file" else (seconds, arguments)
                    stream = build(length, **changes)
                    found = raised(live(stream)) if how == "live" else as_file(stream)
                    self.assertIn(key, found)
                    self.assertEqual(tr101290.number(key.upper()), number)
                    # nothing else, but for what the same fault is by definition
                    self.assertLessEqual(found - {key}, ALSO.get(number, set()), found)


class TablesWithoutCrcTest(unittest.TestCase):       # A2
    def test_tdt_tot_rst(self):
        stream = build(25)
        self.assertNotIn("CRC_error", raised(live(stream)))
        self.assertNotIn("CRC_error", as_file(stream))
        bad = TOT[:-1] + bytes([TOT[-1] ^ 1])
        stream = build(25, tables={"tot": (0x14, bad, 10.0, 0.4)})
        self.assertIn("CRC_error", raised(live(stream)))
        self.assertIn("CRC_error", as_file(stream))


class SyncTest(unittest.TestCase):                   # A3
    def test_one_wrong_byte_then_two(self):
        one = live(build(6, change=once(3.0, "video", bad_sync=True)))
        self.assertEqual((one.errors["Sync_byte_error"], one.errors["TS_sync_loss"], one.sync_errors), (1, 0, 1))
        two = live(build(6, change=two_bad(3.0)))
        self.assertEqual((two.errors["Sync_byte_error"], two.errors["TS_sync_loss"], two.sync_errors), (0, 1, 2))


class PcrIntervalTest(unittest.TestCase):            # A4
    @staticmethod
    def every(ms):
        def change(t, name, item):
            if name == "video" and (round(t * 1000) - 2) % ms:
                return {k: v for k, v in item.items() if k != "pcr"}
            return item
        return change

    def test_limits(self):
        sixty = build(8, change=self.every(60))
        self.assertEqual(raised(live(sixty, limit=40.0)), {"PCR_interval_40ms"})
        self.assertEqual(raised(live(sixty, limit=100.0)), set())
        self.assertEqual(raised(live(build(8, change=self.every(120)), limit=100.0)), {"PCR_repetition_error", "PCR_discontinuity_error"})     # 2.3b too


class DvbOnlyWhenSeenTest(unittest.TestCase):        # A5
    def test_sdt_alone_then_a_tdt(self):
        none = {"nit": None, "eit_p": None, "eit_f": None, "tdt": None, "tot": None, "rst": None}
        self.assertEqual(raised(live(build(60, tables=none), "dvb")), set())
        stream = build(60, tables={**none, "tdt": (0x14, TDT, 10.0, 0.2)})
        found = raised(live(stream, "dvb"))
        self.assertLessEqual({"NIT_actual_error", "EIT_actual_error"}, found)
        self.assertEqual(raised(live(stream, "atsc")), set())


class NoPcrNoPatTest(unittest.TestCase):             # A6
    def test_pat_error_within_two_seconds(self):
        def change(t, name, item):
            return None if name == "pat" else {k: v for k, v in item.items() if k != "pcr"}
        self.assertIn("PAT_error", raised(live(build(2.0, change=change))))


if __name__ == "__main__":
    unittest.main()
