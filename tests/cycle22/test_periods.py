"""Cycle 22 W2: periods, zones, DST, schedule instants (streamscope/reporting/periods.py)."""
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from streamscope.reporting import periods as p

NY = "America/New_York"


def at(zone, *args):
    return datetime(*args, tzinfo=ZoneInfo(zone)).timestamp()


class Presets(unittest.TestCase):
    def test_dst_days_are_23_and_25_hours(self):
        spring = p.period({"preset": "yesterday"}, NY, at(NY, 2026, 3, 9, 12))
        fall = p.period({"preset": "yesterday"}, NY, at(NY, 2026, 11, 2, 12))
        self.assertEqual((spring["to"] - spring["from"]) / 3600, 23)
        self.assertEqual((fall["to"] - fall["from"]) / 3600, 25)
        self.assertEqual(fall["label"], "2026-11-01")
        self.assertEqual(p.offsets(fall["from"], fall["to"], NY), ["-04:00", "-05:00"])

    def test_every_preset_in_several_zones(self):
        for zone in ("America/New_York", "UTC", "Asia/Kolkata", "Asia/Kathmandu", "Australia/Lord_Howe"):
            now = at(zone, 2026, 11, 18, 10, 30)  # a Wednesday
            for preset in p.PRESETS[:-1]:
                r = p.period({"preset": preset}, zone, now)
                self.assertLess(r["from"], r["to"], (zone, preset))
                self.assertLessEqual(r["to"], now)
            week = p.period({"preset": "last_week"}, zone, now)
            self.assertEqual(datetime.fromtimestamp(week["from"], ZoneInfo(zone)).strftime("%a %H:%M"), "Mon 00:00")
            self.assertEqual(datetime.fromtimestamp(week["to"], ZoneInfo(zone)).strftime("%Y-%m-%d"), "2026-11-16")
            month = p.period({"preset": "last_month"}, zone, now)
            self.assertEqual(month["label"], "2026-10")
            # quarter-hour edges: local days always start on a 15-minute bucket edge
            self.assertEqual(p.period({"preset": "yesterday"}, zone, now)["from"] % 900, 0)

    def test_custom_range_and_validation(self):
        r = p.period({"preset": "custom", "from": "2026-11-01T01:30", "to": "2026-11-01T03:00"}, NY, at(NY, 2026, 11, 20))
        self.assertEqual(r["from"], at(NY, 2026, 11, 1, 1, 30))  # ambiguous: first occurrence (EDT)
        self.assertEqual((r["to"] - r["from"]) / 3600, 2.5)
        missing = p.parse_local("2026-03-08T02:30", ZoneInfo(NY))
        self.assertEqual(missing, at(NY, 2026, 3, 8, 3, 0))  # skipped: next valid instant
        with self.assertRaises(ValueError):
            p.period({"preset": "custom", "from": "2025-01-01T00:00", "to": "2026-11-01T00:00"}, NY, at(NY, 2026, 11, 20))
        with self.assertRaises(ValueError):
            p.period({"preset": "custom", "from": "2026-11-02T00:00", "to": "2026-11-01T00:00"}, NY, at(NY, 2026, 11, 20))
        with self.assertRaises(ValueError):
            p.resolve_zone("zone:Mars/Olympus", "UTC")
        self.assertEqual(p.resolve_zone("settings", NY), NY)
        self.assertEqual(p.resolve_zone("utc", NY), "UTC")

    def test_day_edges(self):
        days = p.day_edges(at(NY, 2026, 10, 31), at(NY, 2026, 11, 3), NY)
        self.assertEqual([d[0] for d in days], ["2026-10-31", "2026-11-01", "2026-11-02"])
        self.assertEqual(days[1][2] - days[1][1], 25 * 3600)


class Schedule(unittest.TestCase):
    def test_daily_run_instants_and_missed_limit(self):
        since = at(NY, 2026, 11, 1)
        runs = p.run_instants({"freq": "daily", "at": "07:00"}, NY, since, at(NY, 2026, 11, 20, 8))
        self.assertEqual(len(runs), 7)
        self.assertEqual(runs[-1], at(NY, 2026, 11, 20, 7))
        period = p.scheduled_period({"freq": "daily"}, runs[-1], NY)
        self.assertEqual(period["label"], "2026-11-19")

    def test_spring_forward_time_runs_at_next_valid_minute(self):
        runs = p.run_instants({"freq": "daily", "at": "02:30"}, NY, at(NY, 2026, 3, 7, 12), at(NY, 2026, 3, 8, 12))
        self.assertEqual(runs, [at(NY, 2026, 3, 8, 3, 0)])
        fall = p.run_instants({"freq": "daily", "at": "01:30"}, NY, at(NY, 2026, 10, 31, 12), at(NY, 2026, 11, 1, 12))
        self.assertEqual(len(fall), 1)

    def test_weekly_monthly_last_day(self):
        nxt = p.next_run({"freq": "weekly", "weekday": 1, "at": "06:00"}, NY, at(NY, 2026, 11, 18))
        self.assertEqual(datetime.fromtimestamp(nxt, ZoneInfo(NY)).strftime("%Y-%m-%d %a %H:%M"), "2026-11-23 Mon 06:00")
        last = p.next_run({"freq": "monthly", "monthday": -1, "at": "06:00"}, NY, at(NY, 2027, 2, 1))
        self.assertEqual(datetime.fromtimestamp(last, ZoneInfo(NY)).strftime("%Y-%m-%d"), "2027-02-28")
        self.assertEqual(p.scheduled_period({"freq": "monthly"}, last, NY)["label"], "2027-01")


if __name__ == "__main__":
    unittest.main()
