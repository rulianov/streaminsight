"""Availability method 2 and method 1 (docs/design/product-implementation-plan.md 3.5): pure calculation."""
from __future__ import annotations

import json
import random
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from streamscope import service_state as ss
from streamscope.reporting import compute, output, ses

from . import data

GOLDEN = json.loads(Path(__file__).with_name("method1_golden.json").read_text())
START = float(data.T0 + 7200)
END = START + 3600


ALARM_TABLES = ("Alarms", "Alarms by input", "TR101290")


class Method1(unittest.TestCase):
    def test_figures_and_tables_equal_2_1_0(self):
        """method1_golden.json was written by the 2.1.0 code (make_golden.py)."""
        for name, defn in data.DEFINITIONS.items():
            with self.subTest(name):
                defn = {**defn, "options": {**(defn.get("options") or {}), "availability_method": 1}}
                report = compute.compute(defn, data.PERIOD, data.ZONE, data.legacy_data())
                report = json.loads(json.dumps(report))
                self.assertEqual(report["meta"]["options"].pop("availability_method"), 1)
                # 2.10.0 groups alarms by TR 101 290: the alarm and TR sections differ from 2.1.0, their totals do not
                golden = GOLDEN[name]["report"]
                changed = ("alarms", "tr101290", "onepage")
                if "alarms" in report:
                    self.assertEqual(report["alarms"]["total"], golden["alarms"]["total"])
                self.assertEqual({k: v for k, v in report.items() if k not in changed},
                                 {k: v for k, v in golden.items() if k not in changed})
                report["meta"]["options"]["availability_method"] = 1
                tables = [[t.name, [[repr(v) for v in row] for row in t.materialised()]
                           if t.name != "Summary" else
                           [[repr(v) for v in row] for row in t.materialised() if "Availability calculation" not in repr(row)]]
                          for _, t in output.tables(report) if t.name not in ALARM_TABLES]
                expected = [[title, [r for r in rows if "Alarm events" not in r[0]] if title == "Summary" else rows]
                            for title, rows in GOLDEN[name]["tables"] if title not in ALARM_TABLES]
                self.assertEqual([[title, [r for r in rows if "Alarm events" not in r[0]] if title == "Summary" else rows]
                                  for title, rows in tables], expected)

    def test_every_format_names_the_method(self):
        for method in (1, 2):
            report = compute.compute({"name": "m", "options": {"availability_method": method}}, data.PERIOD, data.ZONE,
                                     data.legacy_data())
            text, html = output.email(report)
            for body in (text, html, output.document(report), json.dumps(output.view(report)["summary"])):
                self.assertIn(output.METHOD_NAMES[method], body)

    def test_a_stored_run_without_the_field_is_method_1(self):
        report = json.loads(json.dumps(compute.compute({"name": "x", "options": {"availability_method": 1}}, data.PERIOD,
                                                       data.ZONE, data.legacy_data())))
        del report["meta"]["options"]["availability_method"]
        self.assertEqual(output.view(report)["tiles"][0]["label"], "Availability")


def run(pieces, intervals=None, buckets=(), start=START, end=END, now=None, maintenance=(), zone="UTC", **options):
    intervals = intervals if intervals is not None else [[start - 3600, end + 3600, "up", ""]]
    clipped = [[max(s, start), min(e, end), state, reason] for s, e, state, reason in intervals if e > start and s < end]
    doc = {"now": now or end + 7200, "streams": {"a": {"id": "a", "name": "A"}}, "intervals": {"a": clipped},
           "wide": {"a": intervals}, "ses": {"a": [list(p) for p in pieces]}, "buckets": list(buckets),
           "maintenance": list(maintenance), "coverage": {}}
    return compute.compute({"name": "t", "options": options}, {"from": start, "to": end}, zone, doc)


def row(bucket, err_only_s, errored_s=0.0):
    return {"stream_id": "a", "bucket": bucket, "err_only_s": err_only_s, "errored_s": errored_s}


class Method2(unittest.TestCase):
    def test_sixty_seconds_without_sound(self):
        report = run([[START + 100, START + 160, ss.NO_AUDIO]])
        self.assertEqual(report["summary"]["down_s"], 60.0)
        self.assertEqual([(o["duration_s"], o["reason"]) for o in report["outages"]], [(60.0, "no sound")])
        self.assertEqual(report["summary"]["availability_pct"], 98.333)       # 3540 / 3600 = 98.3333.. cut

    def test_one_track_of_two_is_not_down(self):
        report = run([], buckets=[row(int(START), 60.0)])
        s = report["summary"]
        self.assertEqual((s["availability_pct"], s["outages"], s["errored_s"]), (100.0, 0, 60.0))
        self.assertEqual(s["health_pct"], 98.333)

    def test_nine_severe_seconds_are_no_outage_but_errored(self):
        report = run([[START + 100, START + 109, ss.NO_SIGNAL]])
        s = report["summary"]
        self.assertEqual((s["outages"], s["availability_pct"], s["glitches"], s["glitch_s"], s["errored_s"]),
                         (0, 100.0, 1, 9.0, 9.0))
        self.assertLess(s["health_pct"], 100.0)
        self.assertEqual(run([[START + 100, START + 110, ss.NO_SIGNAL]])["summary"]["down_s"], 10.0)

    def test_good_seconds_inside_down_and_mixed_causes(self):
        pieces = [[START, START + 6, ss.NO_SIGNAL], [START + 6, START + 12, ss.HEAVY_LOSS],
                  [START + 21, START + 30, ss.NO_PMT]]
        report = run(pieces)
        self.assertEqual([(o["duration_s"], o["reason"], o["flaps"]) for o in report["outages"]],
                         [(30.0, "no signal, no PMT, heavy loss", 1)])
        self.assertEqual(run(pieces[:2] + [[START + 22, START + 30, ss.NO_PMT]])["outages"][0]["duration_s"], 12.0)

    def test_threshold_applies_to_entry_and_exit(self):
        pieces = [[START, START + 15, ss.NO_SIGNAL], [START + 30, START + 40, ss.NO_SIGNAL]]
        self.assertEqual(run(pieces)["summary"]["outages"], 2)
        self.assertEqual(run(pieces, outage_min_s=16)["summary"]["outages"], 0)
        self.assertEqual(run(pieces, outage_min_s=5)["summary"]["outages"], 2)
        report = run([[START, START + 25, 1], [START + 40, START + 70, 1]], outage_min_s=20)
        self.assertEqual([o["duration_s"] for o in report["outages"]], [70.0])

    def test_general_threshold_equals_the_contract_at_ten(self):
        rng = random.Random(5)
        for _ in range(200):
            t, severe, unknown = 0.0, [], []
            while t < 600:
                t += rng.uniform(0.5, 30)
                length = rng.uniform(0.5, 25)
                (unknown if rng.random() < 0.15 else severe).append((t, t + length, 1))
                t += length
            mine = ses.down_periods(severe, 0, 700, [u[:2] for u in unknown], 10.0000001)
            theirs = ss.down_periods(severe, 0, 700, [u[:2] for u in unknown])
            self.assertEqual([(p["start"], p["end"], p["ongoing"], p["pieces"]) for p in mine],
                             [(p["start"], p["end"], p["ongoing"], p["pieces"]) for p in theirs])

    def test_outage_over_the_period_edge_is_computed_with_a_margin(self):
        report = run([[START - 5, START + 5, ss.NO_SIGNAL]])      # 5 s inside: down, because 10 in a row
        self.assertEqual((report["summary"]["down_s"], report["summary"]["outages"]), (5.0, 1))
        report = run([[END - 4, END + 8, ss.NO_SIGNAL]])
        self.assertEqual(report["summary"]["down_s"], 4.0)
        report = run([[START - 3000, START + 20, ss.NO_SIGNAL]])
        self.assertEqual(report["summary"]["down_s"], 20.0)

    def test_unknown_time(self):
        ivs = [[START - 3600, START + 100, "up", ""], [START + 100, START + 400, "unknown", ""],
               [START + 400, END + 3600, "up", ""]]
        report = run([[START + 80, START + 100, 1], [START + 400, START + 420, 1]], ivs)
        s = report["summary"]
        self.assertEqual((s["down_s"], s["unknown_raw_s"], s["outages"]), (40.0, 300.0, 1))
        self.assertEqual(s["coverage_pct"], 91.66)
        self.assertTrue(report["inputs"][0]["low_confidence"])
        self.assertTrue(any("Low confidence" in n for n in report["meta"]["data_notes"]))
        strict = run([[START + 80, START + 100, 1], [START + 400, START + 420, 1]], ivs, unknown_as="down")["summary"]
        self.assertEqual(strict["down_s"], 340.0)

    def test_maintenance_and_truncation(self):
        window = {"scope": {"all": True}, "recurrence": "none", "start": START, "end": START + 130}
        report = run([[START + 100, START + 160, 1]], buckets=[row(int(START), 5.0)], maintenance=[window])
        s = report["summary"]
        self.assertEqual((s["down_s"], s["planned_s"], report["outages"][0]["planned"]), (30.0, 130.0, "partly"))
        self.assertEqual(s["availability_pct"], 99.135)          # 3440 / 3470 = 99.13544
        day = run([[START + 100, START + 110, 1]], end=START + 1_000_000 // 1, now=START + 2_000_000)
        self.assertEqual(day["summary"]["availability_pct"], 99.999)     # 99.999 exactly is not rounded to 100
        self.assertFalse(run([[START, START + 36, 1]])["inputs"][0]["sla_met"])     # 99.0 < 99.9
        self.assertEqual(compute._cut(100 * 999 / 1000, 3), 99.9)

    def test_old_rows_use_errored_seconds(self):
        report = run([], buckets=[row(int(START), None, errored_s=7.0), row(int(START) + 900, 3.0, errored_s=50.0)])
        self.assertEqual(report["summary"]["errored_s"], 10.0)

    def test_days_of_23_and_25_hours_add_up_to_the_period(self):
        zone = ZoneInfo("America/New_York")
        rng = random.Random(9)
        for first, hours in (((2026, 3, 7), 71), ((2026, 10, 31), 73)):
            start = datetime(*first, tzinfo=zone).timestamp()
            end = start + hours * 3600
            midnight = datetime(first[0], first[1], first[2], tzinfo=zone).timestamp() + 86400
            pieces = [[midnight - 4, midnight + 6, 1]]                   # across a local midnight
            t = midnight + 100
            while t < end - 100:
                length = rng.uniform(1, 40)
                pieces.append([t, t + length, 1])
                t += length + rng.uniform(1, 3000)
            report = run(pieces, start=start, end=end, zone="America/New_York", now=end + 9999)
            self.assertEqual(sorted(d["hours"] for d in report["daily"])[1], 24.0)
            self.assertIn(float(hours - 48), [d["hours"] for d in report["daily"]])
            self.assertAlmostEqual(sum(d["down_s"] for d in report["daily"]), report["summary"]["down_s"], places=6)
            self.assertEqual([d["down_s"] for d in report["daily"][:2]], [4.0, report["daily"][1]["down_s"]])
            self.assertGreaterEqual(report["daily"][1]["down_s"], 6.0)

    def test_headline_order(self):
        labels = [t["label"] for t in output.view(run([]))["tiles"]]
        self.assertEqual(labels[:3], ["Inputs meeting target", "Worst input", "Average availability"])
        self.assertEqual(output.view(run([]))["tiles"][2]["status"], "")

    def test_without_pieces_the_no_signal_intervals_count(self):
        ivs = [[START, START + 100, "up", ""], [START + 100, START + 130, "no_signal", "SRT/RIST reconnecting"],
               [START + 130, END, "up", ""]]
        doc = {"now": END + 999, "streams": {}, "intervals": {"a": ivs}, "coverage": {}}
        report = compute.compute({"name": "t"}, {"from": START, "to": END}, "UTC", doc)
        self.assertEqual([(o["down_s"], o["reason"]) for o in report["outages"]], [(30.0, "SRT/RIST reconnecting")])
        self.assertTrue(any("signal loss" in n for n in report["meta"]["data_notes"]))


def sample(ts, bitrate=5e6, cc=0, tei=0, sync=0, lost=0, drops=0, packets=None, flags=None):
    return (ts, bitrate, cc, tei, sync, lost, drops, packets if packets is not None else int(ts) * 1000, flags)


class Classify(unittest.TestCase):
    def classify(self, rows, prev=None):
        return ses.classify(rows, 900.0, 1800.0, prev)

    def test_flags_of_samples_without_ses_flags(self):
        prev = sample(900.0)
        self.assertEqual(ses.derived_flags(sample(901.0, bitrate=0), prev), ss.NO_SIGNAL)
        self.assertEqual(ses.derived_flags(sample(901.0), prev), 0)
        self.assertEqual(ses.derived_flags(sample(901.0, lost=429), prev), ss.HEAVY_LOSS)      # 429 / 1429 = 30.02 %
        self.assertEqual(ses.derived_flags(sample(901.0, lost=428), prev), ss.ERRORED)
        self.assertEqual(ses.derived_flags(sample(901.0, cc=1), prev), ss.ERRORED)
        self.assertEqual(ses.derived_flags(sample(901.0, lost=900, drops=1), prev), ss.MONITOR)

    def test_pieces_and_errored_seconds(self):
        rows = [sample(901.0, flags=0), sample(902.0, flags=ss.NO_AUDIO), sample(903.0, flags=ss.PARTIAL),
                sample(904.0), sample(905.0, cc=2), sample(906.0, flags=ss.NO_PMT | ss.ERRORED), sample(950.0, flags=0)]
        pieces, err_only = self.classify(rows, sample(900.0))
        self.assertEqual(pieces, [[901.0, 902.0, ss.NO_AUDIO], [903.0, 905.0, 0], [905.0, 906.0, ss.NO_PMT]])
        self.assertEqual(err_only, {900: 2.0})

    def test_window_clipping(self):
        rows = [sample(1799.0, flags=1), sample(1803.0, flags=1)]
        self.assertEqual(self.classify(rows, sample(1798.0))[0], [[1798.0, 1800.0, 1]])

    def test_fill_adds_old_signal_loss_only_outside_processed_buckets(self):
        ivs = [[0.0, 1000.0, "up", ""], [1000.0, 2000.0, "no_signal", ""], [2000.0, 2700.0, "unknown", ""]]
        got = ses.fill([[1795.0, 1800.0, ss.NO_AUDIO]], ivs, {900}, 0.0, 2700.0)
        self.assertEqual(got, [[0.0, 900.0, 0], [1795.0, 1800.0, ss.NO_AUDIO], [1800.0, 2000.0, ss.NO_SIGNAL]])


if __name__ == "__main__":
    unittest.main()
