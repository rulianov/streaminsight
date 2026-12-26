"""2.4.0: content checks in the channel status. A content fault is Degraded, never Down; "not checked" is never OK."""
import unittest

from streamscope import alarm_catalog, channel_status, notify
from streamscope import service_state as S

NOW = 1_798_000_000.0
derive = channel_status.derive


def service(flags=0, seconds=60):
    tracker = S.ServiceTracker()
    for i in range(seconds):
        tracker.update(NOW - seconds + 1 + i, flags)
    return tracker.snapshot()


def item(content=None, flags=0, status="running", alarms=()):
    out = {"status": status, "enabled": True, "service": service(flags), "active_alarms": list(alarms)}
    if content is not None:
        out["content"] = {"v": 1, "state": "ok", "black_since": None, "frozen_since": None, "silent_since": None, "reason": "",
                          **content}
    return out


class Status(unittest.TestCase):
    def test_no_content_or_switched_off_changes_nothing(self):
        plain = derive(item(), NOW)
        self.assertNotIn("content", plain)
        self.assertEqual(derive(item({"state": "off", "black_since": NOW - 60}), NOW), plain)

    def test_checked_and_fine(self):
        got = derive(item({}), NOW)
        self.assertEqual((got["state"], got["sentence"], got["content"]),
                         ("ok", "Picture and sound are arriving", {"state": "ok", "reason": ""}))

    def test_each_fault_is_degraded(self):
        for code, key, sentence in (("BLACK_PICTURE", "black_since", "The picture is black for 30 s"),
                                    ("FROZEN_PICTURE", "frozen_since", "The picture is frozen for 30 s"),
                                    ("SILENT_AUDIO", "silent_since", "The sound is silent for 30 s")):
            got = derive(item({"state": "fault", key: NOW - 30}), NOW)
            self.assertEqual((got["state"], got["cause"], got["code"], got["causes"], got["since"], got["sentence"]),
                             ("degraded", code, code, [code], NOW - 30, sentence))
            self.assertEqual(got["content"]["state"], "fault")

    def test_black_hides_frozen(self):
        got = derive(item({"state": "fault", "black_since": NOW - 30, "frozen_since": NOW - 30, "silent_since": NOW - 20}), NOW)
        self.assertEqual(got["causes"], ["BLACK_PICTURE", "SILENT_AUDIO"])

    def test_delivery_faults_come_first_and_packet_errors_after(self):
        content = {"state": "fault", "silent_since": NOW - 30}
        got = derive(item(content, flags=S.PARTIAL), NOW)
        self.assertEqual((got["cause"], got["causes"]), ("PARTIAL", ["PARTIAL", "SILENT_AUDIO"]))
        got = derive(item(content, flags=S.ERRORED), NOW)
        self.assertEqual((got["cause"], got["causes"]), ("SILENT_AUDIO", ["SILENT_AUDIO", "ERRORED"]))

    def test_down_stays_down_and_content_is_not_checked(self):
        got = derive(item({"state": "ok"}, flags=S.NO_AUDIO), NOW)
        self.assertEqual((got["state"], got["cause"], got["content"]["state"]), ("down", "NO_AUDIO", "not_checked"))

    def test_content_never_adds_a_severe_flag(self):
        self.assertEqual(S.second_flags(packets=10), 0)     # availability comes from these flags only
        self.assertFalse(set(channel_status.CONTENT_CODES) & set(S.BITS))

    def test_unavailable_is_said_and_never_ok_for_content(self):
        got = derive(item({"state": "unavailable", "reason": "the stream is encrypted."}), NOW)
        self.assertEqual(got["state"], "ok")
        self.assertEqual(got["content"], {"state": "not_checked", "reason": "the stream is encrypted"})
        self.assertEqual(got["sentence"], "Picture and sound are arriving. Content not checked: the stream is encrypted")
        for state in ("unavailable", "starting", None):
            self.assertEqual(derive(item({"state": state} if state else {"state": "x"}), NOW)["content"]["state"], "not_checked")

    def test_unavailable_alarm_is_a_problem_of_the_monitor(self):
        alarm = {"code": "CONTENT_CHECK_UNAVAILABLE", "priority": 3, "since": NOW - 30}
        got = derive(item({"state": "unavailable", "reason": "encrypted"}, alarms=[alarm]), NOW)
        self.assertEqual((got["state"], got["monitor_problem"]), ("ok", "Content not checked"))

    def test_partly_unavailable_still_reports_the_fault_it_found(self):
        got = derive(item({"state": "unavailable", "silent_since": NOW - 30, "reason": "picture cannot be decoded"}), NOW)
        self.assertEqual((got["state"], got["cause"], got["content"]["state"]), ("degraded", "SILENT_AUDIO", "fault"))

    def test_changed_content_from_differences_or_alarm_even_when_checks_are_off(self):
        got = derive(item({"state": "off", "differences": ["picture is 720x576, expected 1920x1080"]}), NOW)
        self.assertEqual((got["state"], got["cause"], got["sentence"]),
                         ("degraded", "CONTENT_CHANGED", "The channel differs from what is expected"))
        got = derive(item(alarms=[{"code": "CONTENT_CHANGED", "priority": 2, "since": NOW - 40}]), NOW)
        self.assertEqual((got["cause"], got["since"]), ("CONTENT_CHANGED", NOW - 40))

    def test_not_monitored_and_link_down(self):
        stale = {**item({"state": "fault", "black_since": NOW - 30}), "snapshot_age_s": 60}
        got = derive(stale, NOW)
        self.assertEqual((got["state"], got["content"]["state"]), ("not_monitored", "not_checked"))
        got = derive(item({"state": "ok"}, status="reconnecting"), NOW)
        self.assertEqual(got["content"]["state"], "not_checked")

    def test_maintenance_only_labels(self):
        got = derive(item({"state": "fault", "black_since": NOW - 30}), NOW, planned={"name": "w", "until": NOW + 60})
        self.assertEqual((got["state"], got["planned"]["name"]), ("degraded", "w"))


class Catalogue(unittest.TestCase):
    def test_new_codes_have_draft_texts(self):
        for code in channel_status.CONTENT_CODES:
            self.assertIn(code, notify.ALARMS)
            self.assertIs(alarm_catalog.entry(code)["reviewed"], False, code)
        self.assertEqual(alarm_catalog.alarm_class("CONTENT_CHECK_UNAVAILABLE"), "monitor")


if __name__ == "__main__":
    unittest.main()
