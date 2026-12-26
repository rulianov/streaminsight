import importlib.util
import json
import unittest
from pathlib import Path

from streamscope import channel_status as C
from streamscope import service_state as S

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
spec = importlib.util.spec_from_file_location("make_fixtures", FIXTURES / "make_fixtures.py")
make = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make)
T0 = make.T0
KEYS = {"v", "state", "since", "recovering", "cause", "causes", "code", "sentence", "monitor_problem", "technical", "basis"}


def live(*parts, alarms=(), status="running", **extra):
    service, now = make.tracked(*[(p[0], p[1], p[2] if len(p) > 2 else 0) for p in parts])
    item = {"status": status, "enabled": True, "service": service, "active_alarms": list(alarms), **extra}
    return C.derive(item, now), now


def old(now=T0 + 100, alarms=(), status="running", last=None, **extra):
    item = {"status": status, "enabled": True, "last_packet_at": now if last is None else last,
            "active_alarms": list(alarms), **extra}
    return C.derive(item, now)


class Fixtures(unittest.TestCase):
    def test_files_match_the_code(self):
        for name, data in make.build().items():
            self.assertEqual(json.loads((FIXTURES / name).read_text()), json.loads(json.dumps(data)), name)

    def test_contract_keys(self):
        for case in json.loads((FIXTURES / "channel.json").read_text()):
            self.assertEqual(set(case["channel"]), KEYS, case["name"])

    def test_sentences(self):
        got = {c["name"]: (c["channel"]["state"], c["channel"]["sentence"])
               for c in json.loads((FIXTURES / "channel.json").read_text())}
        self.assertEqual(got, {
            "ok": ("ok", "Picture and sound are arriving"),
            "degraded_one_sound_track": ("degraded", "1 of 2 sound tracks is missing for 30 s"),
            "down_no_sound": ("down", "No sound for 52 s"),
            "down_recovering": ("down", "Sound is back for 6 s. It was missing for 52 s"),
            "not_monitored_just_started": ("not_monitored", "Monitoring has just started"),
            "not_monitored_disabled": ("not_monitored", "Monitoring is switched off"),
            "fallback_older_probe": ("degraded", "Packets are being lost or damaged for 20 s")})


class Rules(unittest.TestCase):
    def test_stale(self):
        for extra in ({"snapshot_age_s": 11}, {"status": "unresponsive"}, {"status": "restarting"}):
            got, _ = live((30, 0), **extra)
            self.assertEqual((got["state"], got["sentence"]), ("not_monitored", "No current data from the monitor"), extra)
        self.assertEqual(live((30, 0), snapshot_age_s=9)[0]["state"], "ok")

    def test_first_ten_samples(self):
        self.assertEqual(live((9, 0))[0]["state"], "not_monitored")
        self.assertEqual(live((10, 0))[0]["state"], "ok")
        self.assertEqual(live((3, S.NO_SIGNAL))[0]["state"], "degraded")

    def test_link_inputs_go_down_instead_of_not_monitored(self):
        for status, code in (("failed", "INPUT_FAILED"), ("reconnecting", "INPUT_RECONNECT"), ("connecting", "NO_SIGNAL")):
            got, _ = live((12, S.NO_SIGNAL), status=status)
            self.assertEqual((got["state"], got["cause"], got["code"]), ("down", "NO_SIGNAL", code))

    def test_down_wording(self):
        self.assertEqual(live((30, 0), (20, S.NO_VIDEO | S.NO_AUDIO))[0]["sentence"], "No picture and no sound for 20 s")
        got, _ = live((30, 0), (600, S.NO_SIGNAL))
        self.assertEqual((got["sentence"], got["since"]), ("No signal for 10 min", T0 + 30))
        got, _ = live((30, 0), (20, S.HEAVY_LOSS), (4, 0))
        self.assertEqual(got["sentence"], "The heavy packet loss has stopped 4 s ago. It lasted for 20 s")

    def test_cause_order(self):
        got, _ = live((30, 0), (20, S.HEAVY_LOSS | S.NO_PAT | S.PARTIAL))
        self.assertEqual((got["cause"], got["causes"]), ("NO_PAT", ["NO_PAT", "HEAVY_LOSS"]))

    def test_ok_ten_seconds_after_return(self):
        self.assertEqual(live((30, 0), (60, S.NO_AUDIO), (9, 0))[0]["state"], "down")
        got, now = live((30, 0), (60, S.NO_AUDIO), (10, 0))
        self.assertEqual((got["state"], got["since"], got["recovering"]), ("ok", now - 10, False))

    def test_short_interruption_is_degraded_for_ten_seconds(self):
        got, _ = live((30, 0), (4, S.NO_AUDIO))
        self.assertEqual((got["state"], got["sentence"]), ("degraded", "No sound for 4 s"))
        got, _ = live((30, 0), (9, S.NO_SIGNAL), (5, 0))
        self.assertEqual((got["state"], got["sentence"]), ("degraded", "Short interruption 5 s ago: no signal"))
        self.assertEqual(live((30, 0), (9, S.NO_SIGNAL), (10, 0))[0]["state"], "ok")

    def test_partial_needs_two_seconds(self):
        self.assertEqual(live((30, 0), (1, S.PARTIAL, 1))[0]["state"], "ok")
        self.assertEqual(live((30, 0), (2, S.PARTIAL, 1))[0]["state"], "degraded")

    def test_three_errored_seconds_in_a_minute(self):
        self.assertEqual(live((30, 0), (2, S.ERRORED), (5, 0))[0]["state"], "ok")
        got, _ = live((30, 0), (3, S.ERRORED), (5, 0), alarms=[make.alarm("PACKET_LOSS")])
        self.assertEqual((got["state"], got["cause"], got["code"]), ("degraded", "ERRORED", "PACKET_LOSS"))
        self.assertEqual(live((30, 0), (3, S.ERRORED), (60, 0))[0]["state"], "ok")

    def test_technical_and_monitor_alarms_never_change_the_status(self):
        alarms = [make.alarm("PTS_ERROR", 256), make.alarm("PTS_ERROR", 257), make.alarm("MDI_DELAY_FACTOR"),
                  make.alarm("RECEIVER_DROPS")]
        for got in (live((30, 0), alarms=alarms)[0], old(alarms=alarms)):
            self.assertEqual((got["state"], got["technical"], got["monitor_problem"]),
                             ("ok", 3, "Monitor dropped packets"))
        self.assertEqual(live((30, S.MONITOR))[0]["monitor_problem"], "The monitor dropped packets itself")

    def test_radio_channel(self):
        tracker = S.ServiceTracker()
        for i in range(20):
            tracker.update(T0 + i, 0, {"video": [0, 0], "audio": [0, 1]})
        got = C.derive({"status": "running", "service": tracker.snapshot()}, T0 + 19)
        self.assertEqual(got["sentence"], "Sound is arriving")


class Fallback(unittest.TestCase):
    def test_older_probe_state(self):
        got = old()
        self.assertEqual((got["state"], got["basis"]), ("ok", "fallback"))
        self.assertEqual(old(last=T0 + 91)["state"], "ok")
        got = old(last=T0 + 90)
        self.assertEqual((got["state"], got["since"], got["sentence"]), ("down", T0 + 90, "No signal for 10 s"))
        self.assertEqual(old(status="reconnecting", last=T0 + 95)["state"], "degraded")
        self.assertEqual(old(status="failed", last=0)["state"], "down")
        self.assertEqual(old(status="starting")["state"], "not_monitored")
        self.assertEqual(old(last=0)["state"], "not_monitored")
        self.assertEqual(old(last=0, alarms=[make.alarm("NO_SIGNAL", since=T0 + 80)])["state"], "down")

    def test_alarms_only_degrade(self):
        got = old(alarms=[make.alarm("PID_ERROR", 257)])
        self.assertEqual((got["state"], got["cause"]), ("degraded", "PARTIAL"))


if __name__ == "__main__":
    unittest.main()
