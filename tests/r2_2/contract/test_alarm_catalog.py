import json
import re
import unittest

from streamscope import alarm_catalog, channel_status, notify

FIELDS = ("name", "class", "plain", "viewers", "cause", "first_step", "tell")


class Catalogue(unittest.TestCase):
    def setUp(self):
        self.catalog = alarm_catalog.load()

    def test_every_alarm_code_has_an_entry(self):
        self.assertEqual(set(self.catalog["alarms"]), set(notify.ALARMS))
        self.assertEqual((self.catalog["v"], self.catalog["reviewed"]), (1, False))
        for code, entry in self.catalog["alarms"].items():
            for field in FIELDS:
                self.assertTrue(entry.get(field, "").strip(), (code, field))
            self.assertIn(entry["class"], alarm_catalog.CLASSES, code)
            self.assertIn(entry["tell"], self.catalog["roles"], code)
            self.assertRegex(entry["cause"], r"^Likely: \S", code)

    def test_classes_of_the_plan(self):
        by_class = {}
        for code, entry in self.catalog["alarms"].items():
            by_class.setdefault(entry["class"], set()).add(code)
        self.assertEqual(by_class["monitor"], {"RECEIVER_DROPS", "RECEIVER_BACKLOG", "RECEIVER_RESTART",
                                              "CONTENT_CHECK_UNAVAILABLE"})   # 2.4.0
        self.assertEqual(by_class["technical"], {
            "MDI_DELAY_FACTOR", "PCR_ACCURACY", "PCR_REPETITION_ERROR", "PCR_DISCONTINUITY_ERROR", "PCR_JITTER",
            "PTS_ERROR", "CRC_ERROR", "BITRATE", "SDT_ERROR", "UNREFERENCED_PID",
            "SCTE35_MISSING", "SCTE35_NO_RETURN", "SCTE35_BREAK_LONG",       # 2.7.0
            "CAT_ERROR", "NIT_ACTUAL_ERROR", "NIT_OTHER_ERROR", "SI_REPETITION_ERROR", "BUFFER_ERROR", "SDT_OTHER_ERROR",
            "EIT_ACTUAL_ERROR", "EIT_OTHER_ERROR", "EIT_PF_ERROR", "RST_ERROR", "TDT_ERROR", "DATA_DELAY_ERROR",
            "PCR_INTERVAL_40MS", "TABLE_CRC_ERROR"})                        # 2.10.0
        self.assertEqual(len(by_class["viewer"]), 17)                          # SYNC_BYTE_ERROR

    def test_never_claims_certainty(self):
        self.assertIsNone(re.search(r"\b(certain|certainly|definitely)\b", json.dumps(self.catalog), re.IGNORECASE))

    def test_lookups(self):
        self.assertEqual(alarm_catalog.name("PID_ERROR", "audio"), "Sound missing")
        self.assertEqual(alarm_catalog.name("PID_ERROR"), "Picture or sound missing")
        self.assertNotIn("variants", alarm_catalog.entry("PID_ERROR"))
        self.assertEqual(alarm_catalog.name("SOMETHING_NEW"), "SOMETHING_NEW")
        self.assertEqual(alarm_catalog.alarm_class("SOMETHING_NEW"), "viewer")
        self.assertEqual(alarm_catalog.role_name("encoder"), "Encoder team")
        for code in [*channel_status.CAUSE_CODES.values(), *channel_status.ALARM_CAUSES, *channel_status.ERRORED_CODES]:
            self.assertIn(code, notify.ALARMS)


if __name__ == "__main__":
    unittest.main()
