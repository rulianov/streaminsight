"""2.10.0 acceptance checks B1 and B3 to B5: which group every code is in, and which alarms rules and recordings take."""
import tempfile
import unittest

from streamscope import alarm_catalog, notify, tr101290
from streamscope.monitor import _trigger_names

from test_notifications import Harness, settings  # tests/ is the top level of the discovery

# Every code is either a row of the TR 101 290 table or named here: a new code has to be put in one of the two.
OTHER = {"BITRATE", "BLACK_PICTURE", "CONTENT_CHANGED", "CONTENT_CHECK_UNAVAILABLE", "FROZEN_PICTURE", "INPUT_FAILED",
         "INPUT_RECONNECT", "MDI_DELAY_FACTOR", "NO_SIGNAL", "PACKET_LOSS", "PCR_INTERVAL_40MS", "PCR_JITTER",
         "RECEIVER_BACKLOG", "RECEIVER_DROPS", "RECEIVER_RESTART", "RIST_LOST", "SCTE35_BREAK_LONG", "SCTE35_MISSING",
         "SCTE35_NO_RETURN", "SILENT_AUDIO", "SRT_DROPPED", "TABLE_CRC_ERROR"}
NUMBERS = {"TS_SYNC_LOSS": "1.1", "SYNC_BYTE_ERROR": "1.2", "PAT_ERROR": "1.3", "CC_ERROR": "1.4", "PMT_ERROR": "1.5",
           "PID_ERROR": "1.6", "TRANSPORT_ERROR": "2.1", "CRC_ERROR": "2.2", "PCR_REPETITION_ERROR": "2.3a",
           "PCR_DISCONTINUITY_ERROR": "2.3b", "PCR_ACCURACY": "2.4", "PTS_ERROR": "2.5", "CAT_ERROR": "2.6",
           "NIT_ACTUAL_ERROR": "3.1a", "NIT_OTHER_ERROR": "3.1b", "SI_REPETITION_ERROR": "3.2", "BUFFER_ERROR": "3.3",
           "UNREFERENCED_PID": "3.4", "SDT_ERROR": "3.5a", "SDT_OTHER_ERROR": "3.5b", "EIT_ACTUAL_ERROR": "3.6a",
           "EIT_OTHER_ERROR": "3.6b", "EIT_PF_ERROR": "3.6c", "RST_ERROR": "3.7", "TDT_ERROR": "3.8",
           "DATA_DELAY_ERROR": "3.10"}


class GroupTest(unittest.TestCase):                  # B1
    def test_every_code_has_its_group(self):
        codes = set(alarm_catalog.load()["alarms"])
        self.assertEqual(codes, OTHER | set(NUMBERS))
        for code in codes:
            with self.subTest(code=code):
                number = NUMBERS.get(code)
                self.assertEqual(tr101290.number(code), number)
                self.assertEqual(tr101290.label(code), "Other" if number is None else "P" + number[0])


class RuleTest(unittest.TestCase):
    def sent(self, code, urgency, **rule):
        with tempfile.TemporaryDirectory() as d:
            h = Harness(d)
            h.notifier.save(settings(**rule))
            h.alarm(code=code, priority=urgency)
            h.tick()
            h.tick(1)
            return h.sent

    def test_p1_rule_sends_what_it_sent(self):       # B3: by urgency, as stored; only the meta line is new
        for code, (urgency, _label) in notify.ALARMS.items():
            rule = {"priorities": [1], "codes": []}
            if code in tr101290.QUIET_CODES:
                self.assertFalse(notify.rule_wants(rule, code, urgency), code)
            elif code not in ("NO_SIGNAL", "INPUT_FAILED") and "CONTENT" not in code:
                self.assertEqual(notify.rule_wants(rule, code, urgency), urgency == 1, code)
        self.assertIn("TR 101 290 P1 · 1.4 Continuity count error · CC_ERROR", str(self.sent("CC_ERROR", 1)))
        self.assertIn("Other alarm · PACKET_LOSS", str(self.sent("PACKET_LOSS", 1)))

    def test_new_checks_only_when_named(self):       # B4
        urgency = notify.ALARMS["NIT_ACTUAL_ERROR"][0]
        self.assertEqual(self.sent("NIT_ACTUAL_ERROR", urgency, priorities=[1, 2, 3]), [])
        self.assertEqual(len(self.sent("NIT_ACTUAL_ERROR", urgency, priorities=[2], codes=["NIT_ACTUAL_ERROR"])), 1)
        for code in tr101290.QUIET_CODES:
            self.assertFalse(_trigger_names(None, code), code)
            self.assertTrue(_trigger_names([code], code), code)

    def test_split_codes_follow_the_old_name(self):  # B5
        for new, old in tr101290.ALIASES.items():
            with self.subTest(new=new):
                self.assertEqual(len(self.sent(new, notify.ALARMS[new][0], priorities=[], codes=[old])), 1)
                self.assertTrue(_trigger_names([old], new))
                self.assertFalse(_trigger_names([new], old))
                self.assertEqual(notify.ALARMS[new][0], notify.ALARMS[old][0])


if __name__ == "__main__":
    unittest.main()
