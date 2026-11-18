"""Runtime timezone (cycle 10 follow-up): the tzclock hook, DST edges around America/New_York, validation, the API, and a change applying to the next alert without a restart."""
from __future__ import annotations

import json
import threading
import unittest
from http.client import HTTPConnection

from notification_service import timezone as tz
from notification_service import tzclock
from notification_service.api import Context, serve_http
from notification_service.notify_vendored import _when, render

from .helpers import Harness, needs_db, settings

# 2026 US transitions: spring forward Sun Mar 8 02:00 EST = 07:00 UTC, fall back Sun Nov 1 02:00 EDT = 06:00 UTC
SPRING = 1772953200.0      # 2026-03-08T07:00:00Z
FALL = 1793512800.0        # 2026-11-01T06:00:00Z


class Hook(unittest.TestCase):
    def tearDown(self):
        tzclock.set_zone(None)

    def test_dst_edges_in_new_york(self):
        tz.apply("server", "America/New_York")
        self.assertEqual(_when(SPRING - 1), "Mar 08 01:59:59 EST")
        self.assertEqual(_when(SPRING), "Mar 08 03:00:00 EDT")                     # 02:xx does not exist
        self.assertEqual(_when(FALL - 1), "Nov 01 01:59:59 EDT")
        self.assertEqual(_when(FALL), "Nov 01 01:00:00 EST")                       # 01:xx happens twice, told apart by the abbreviation
        self.assertEqual(_when(FALL + 3599), "Nov 01 01:59:59 EST")
        self.assertEqual(_when(FALL + 3600), "Nov 01 02:00:00 EST")

    def test_email_clock_formats_used_by_the_vendored_email_code(self):
        """%H:%M:%S, %Z and %z through the hook, `time.time` falling through (cycle 17: `_email_zone`, `build_message`, the Graph token cache)."""
        import time as real_time
        from notification_service.notify_vendored import _email_zone
        tz.apply("server", "America/New_York")
        self.assertEqual(_email_zone(SPRING - 1), "EST (UTC-05:00)")
        self.assertEqual(_email_zone(SPRING), "EDT (UTC-04:00)")
        tz.apply("zone:Asia/Kolkata", "America/New_York")
        self.assertEqual(_email_zone(SPRING), "IST (UTC+05:30)")
        tz.apply("utc", "America/New_York")
        self.assertEqual(_email_zone(SPRING), "UTC (UTC+00:00)")
        self.assertEqual(tzclock.strftime("%H:%M:%S", tzclock.localtime(SPRING)), "07:00:00")
        self.assertAlmostEqual(tzclock.time(), real_time.time(), delta=5)

    def test_modes(self):
        tz.apply("utc", "America/New_York")
        self.assertEqual(_when(SPRING), "Mar 08 07:00:00 UTC")
        tz.apply("zone:Europe/Paris", "America/New_York")
        self.assertEqual(_when(SPRING), "Mar 08 08:00:00 CET")
        tz.apply("zone:Asia/Kolkata", "America/New_York")
        self.assertEqual(_when(SPRING), "Mar 08 12:30:00 IST")
        tz.apply("server", "America/Los_Angeles")
        self.assertEqual(_when(SPRING), "Mar 07 23:00:00 PST")

    def test_group_card_header_uses_the_zone_for_both_times(self):
        item = {"severity": "critical", "subject": "a", "title": "t", "text": "", "meta": [], "ts": SPRING - 30, "link": ""}
        tz.apply("server", "America/New_York")
        _u, body = render({"type": "slack", "url": "x"}, [item, {**item, "subject": "b", "ts": SPRING + 30}], {"public_url": "", "instance_name": "i"})
        context = body["attachments"][0]["blocks"][1]["elements"][0]["text"]
        self.assertTrue(context.startswith("Mar 08 01:59:30 EST – 03:00:30"), context)

    def test_without_a_zone_it_is_the_process_clock(self):
        import time
        tzclock.set_zone(None)
        self.assertEqual(_when(SPRING), time.strftime("%b %d %H:%M:%S %Z", time.localtime(SPRING)))

    def test_parse_validates(self):
        self.assertEqual(tz.parse(" utc "), "utc")
        self.assertEqual(tz.parse("server"), "server")
        self.assertEqual(tz.parse("zone:America/New_York"), "zone:America/New_York")
        for bad in ("zone:Mars/Olympus", "zone:", "zone:../../etc/passwd", "zone:/etc/localtime", "EST", "local", "", None, 5, "zone:America/New_York; rm", "zone:" + "a" * 100):
            with self.assertRaises(ValueError, msg=repr(bad)):
                tz.parse(bad)

    def test_describe(self):
        d = tz.describe("server", "America/New_York", SPRING - 1)
        self.assertEqual((d["effective"], d["abbreviation"], d["utc_offset_s"], d["mode"]), ("America/New_York", "EST", -18000, "server"))
        d = tz.describe("server", "America/New_York", SPRING)
        self.assertEqual((d["abbreviation"], d["utc_offset_s"]), ("EDT", -14400))
        self.assertEqual(tz.describe("utc", "America/New_York", 0)["effective"], "UTC")


def call(port, method, path, body=None, ctype="application/json"):
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, None if body is None else json.dumps(body), {"Content-Type": ctype} if ctype else {})
    r = conn.getresponse()
    out = (r.status, json.loads(r.read() or b"{}"))
    conn.close()
    return out


@needs_db
class Runtime(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: []))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.port = self.server.server_port

    def context(self):
        return self.h.sent[-1][1]["attachments"][0]["blocks"][1]["elements"][0]["text"]

    def test_default_is_server_zone_and_is_exposed(self):
        s, body = call(self.port, "GET", "/v1/notifications/settings")
        self.assertEqual(s, 200)
        self.assertEqual((body["timezone"]["mode"], body["timezone"]["effective"], body["timezone"]["server_timezone"]), ("server", "America/New_York", "America/New_York"))
        s, body = call(self.port, "GET", "/v1/notifications/status")
        self.assertEqual(body["timezone"]["effective"], "America/New_York")

    def test_a_change_applies_to_the_next_alert_without_a_restart(self):
        h = self.h
        h.notifier.save(settings())
        h.now = SPRING - 60
        h.alarm()
        h.tick(0)
        self.assertIn("Mar 08 01:59:00 EST", self.context())
        s, body = call(self.port, "POST", "/v1/notifications/settings", {"timezone": "utc"})
        self.assertEqual((s, body["timezone"]["effective"], body["timezone"]["mode"]), (200, "UTC", "utc"))
        h.now = SPRING + 5
        h.alarm(stream="two")
        h.tick(0)                                                     # same dispatcher object, no restart, one tick later
        self.assertIn("Mar 08 07:00:05 UTC", self.context())
        s, body = call(self.port, "POST", "/v1/notifications/settings", {"timezone": "zone:America/New_York"})
        self.assertEqual(body["timezone"]["abbreviation"], "EDT")
        h.alarm(stream="three")
        h.tick(1)
        self.assertIn("EDT", self.context())
        self.assertEqual(call(self.port, "GET", "/v1/notifications/status")[1]["timezone"]["mode"], "zone:America/New_York")

    def test_the_setting_is_persisted_and_survives_a_takeover(self):
        h = self.h
        call(self.port, "POST", "/v1/notifications/settings", {"timezone": "zone:Europe/Paris"})
        self.assertEqual(h.store.get_runtime("timezone", "server"), "zone:Europe/Paris")
        from .test_persistence import second_leader
        h.notifier.save(settings())
        h2 = second_leader(h)
        h2.now = SPRING
        h2.alarm()
        h2.tick(0)
        self.assertIn("CET", self.context())

    def test_invalid_values_are_400_and_change_nothing(self):
        for bad in ({"timezone": "zone:Mars/Olympus"}, {"timezone": "zone:../x"}, {"timezone": "EST"}, {"timezone": 5}, {"timezone": ""}, {}, {"timezone": "utc", "other": 1}):
            s, body = call(self.port, "POST", "/v1/notifications/settings", bad)
            self.assertEqual(s, 400, bad)
            self.assertIn("error", body)
        self.assertEqual(self.h.store.get_runtime("timezone", "server"), "server")
        self.assertEqual(call(self.port, "POST", "/v1/notifications/settings", {"timezone": "utc"}, ctype="text/plain")[0], 400)

    def test_test_message_uses_the_current_zone(self):
        h = self.h
        h.notifier.save(settings())
        call(self.port, "POST", "/v1/notifications/settings", {"timezone": "zone:Asia/Kolkata"})
        h.notifier.test({"id": "aaaaaaaa", "type": "slack", "name": "NOC"})
        self.assertIn("IST", self.context())

    def test_a_bad_stored_value_falls_back_to_the_server_zone(self):
        h = self.h
        h.store.set_runtime("timezone", "zone:Gone/Away")
        self.assertEqual(h.svc.apply_timezone(), "server")
        self.assertEqual(tzclock.get_zone().key, "America/New_York")


if __name__ == "__main__":
    unittest.main()
