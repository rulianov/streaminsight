"""Shared renderer (cycle 22 W0): inline SVG charts (line, bar, CDF, timeline), ticks, downsampling, golden SVGs.

Update goldens: UPDATE_GOLDEN=1 PYTHONPATH=src:tests python -m unittest cycle22.test_render_svg
"""
from __future__ import annotations

import math
import re
import unittest
import xml.etree.ElementTree as ET

from streamscope.reporting import render as r
from streamscope.reporting.render import svg

from .test_render_html import HOSTILE, T0, TZ, golden

NS = "{http://www.w3.org/2000/svg}"


def parse(markup: str) -> ET.Element:
    return ET.fromstring(markup)  # raises on malformed XML (bad escaping)


def line_fixture() -> str:
    series = [
        r.Series("SPORTS1-VVC", [(T0 + k * 900, 4 + math.sin(k / 6)) for k in range(100)]),
        r.Series(HOSTILE, [(T0 + k * 900, None if 40 <= k < 44 else 3 + math.cos(k / 5)) for k in range(100)]),
    ]
    return r.line_chart(series, title="Bitrate " + HOSTILE, x_kind="time", tz=TZ, y_label="Mb/s",
                        thresholds=[(2.5, "minimum")])


def cdf_fixture() -> str:
    a = [80 + (k * 37 % 200) / 10 for k in range(500)]
    b = [70 + (k * 53 % 300) / 10 for k in range(500)]
    return r.cdf_chart([("enc 1080p", a), ("enc 720p", b)], title="VMAF distribution", x_label="VMAF",
                       thresholds=[(93, "pass"), (85, "warn")])


def bars_fixture() -> str:
    return r.bar_chart(["11-01", "11-02", "11-03"], [r.BarSeries("Set A", [99.1, 100, None]), r.BarSeries("Set B", [97, 99.5, 98])],
                       title="Daily availability", unit="%", digits=1, value_label="%")


def hbars_fixture() -> str:
    names = ["SPORTS1-VVC", "euronews", "a very long input name that will not fit the label column", HOSTILE]
    return r.bar_chart(names, [r.BarSeries("Availability", [99.98, 97.25, 100, None])], title="Availability per input",
                       horizontal=True, unit="%", digits=2, value_min=95, value_max=100)


def timeline_fixture() -> str:
    lanes = [("SPORTS1-VVC", [(T0 + 3600, T0 + 3610, "down"), (T0 + 7200, T0 + 10800, "unknown")]),
             (HOSTILE, [(T0 + 20000, T0 + 30000, "warn"), (T0 - 100, T0 + 50, "maint")]), ("hallmark", [])]
    return r.timeline_chart(lanes, T0, T0 + 25 * 3600, title="Outages", tz=TZ)


FIXTURES = {"line.svg": line_fixture, "cdf.svg": cdf_fixture, "bars.svg": bars_fixture, "hbars.svg": hbars_fixture,
            "timeline.svg": timeline_fixture}


class GoldenCharts(unittest.TestCase):
    def test_goldens(self):
        for name, fn in FIXTURES.items():
            with self.subTest(name=name):
                golden(self, name, fn() + "\n")

    def test_well_formed_and_accessible(self):
        for name, fn in FIXTURES.items():
            with self.subTest(name=name):
                out = fn()
                self.assertIsInstance(out, r.Markup)
                root = parse(out)
                self.assertEqual(root.get("role"), "img")
                self.assertTrue(root.get("aria-label"))
                self.assertIsNotNone(root.find(NS + "title"))
                self.assertNotIn("<img", out)
                self.assertNotIn("<script", out)
                self.assertNotIn(" id=", out)  # several charts per document: no id collisions
                for el in root.iter():
                    self.assertFalse([a for a in el.attrib if a.lower().startswith("on")])

    def test_legend_and_dash_encoding(self):
        series = [r.Series(f"s{i}", [(0, i), (1, i + 1)]) for i in range(6)]
        out = r.line_chart(series)
        root = parse(out)
        legend = root.find(NS + "g")
        self.assertEqual(len(legend.findall(NS + "text")), 6)
        self.assertIn('stroke-dasharray="6 3"', out)  # slot 5 dashed
        single = r.line_chart([r.Series("only", [(0, 1), (1, 2)])])
        self.assertNotIn('class="rc-legend"', single)

    def test_charts_fit_the_page(self):
        for fn in FIXTURES.values():
            root = parse(fn())
            self.assertLessEqual(int(root.get("width")), 720)


class ChartBehaviour(unittest.TestCase):
    def test_empty_data(self):
        self.assertIn("No data", r.line_chart([r.Series("a", [])]))
        self.assertIn("No data", r.line_chart([r.Series("a", [(0, None), (1, float("nan"))])]))
        self.assertIn("No data", r.bar_chart([], []))
        self.assertIn("No data", r.cdf_chart([("a", [])]))
        self.assertIn("No inputs", r.timeline_chart([], 0, 10))

    def test_gaps_break_lines(self):
        out = r.line_chart([r.Series("a", [(0, 1), (1, 2), (2, None), (3, 3), (4, 4), (5, None), (6, 5)])])
        self.assertEqual(out.count("<polyline"), 2)
        self.assertEqual(out.count("<circle"), 1)  # isolated point stays visible

    def test_values_clamped_to_fixed_range(self):
        out = r.line_chart([r.Series("a", [(0, -50), (1, 150)])], y_min=0, y_max=100, height=200)
        pts = [tuple(map(float, p.split(","))) for p in parse(out).find(NS + "polyline").get("points").split()]
        ys = [p[1] for p in pts]
        self.assertGreaterEqual(min(ys), 0)
        self.assertLessEqual(max(ys), 200)

    def test_bar_validation_and_cut_axis_note(self):
        with self.assertRaises(ValueError):
            r.bar_chart(["a", "b"], [r.BarSeries("x", [1])])
        self.assertIn("axis starts at 95", hbars_fixture())

    def test_timeline_validation_and_min_width(self):
        with self.assertRaises(ValueError):
            r.timeline_chart([("a", [(0, 1, "exploded")])], 0, 10)
        with self.assertRaises(ValueError):
            r.timeline_chart([("a", [])], 10, 10)
        out = r.timeline_chart([("a", [(0, 0.001, "down")])], 0, 86400)
        rect = [e for e in parse(out).iter(NS + "rect") if e.get("class") == "rc-down"][0]
        self.assertGreaterEqual(float(rect.get("width")), 1.0)

    def test_x_kind_validation(self):
        with self.assertRaises(ValueError):
            r.line_chart([r.Series("a", [(0, 1)])], x_kind="log")


class Scales(unittest.TestCase):
    def test_nice_ticks(self):
        self.assertEqual(svg.nice_ticks(0, 100), [0, 20, 40, 60, 80, 100])
        self.assertEqual(svg.nice_ticks(0.1, 0.93), [0.0, 0.2, 0.4, 0.6, 0.8, 1.0])
        flat = svg.nice_ticks(5, 5)
        self.assertTrue(flat[0] < 5 < flat[-1])
        self.assertEqual(svg.nice_ticks(float("nan"), 1), [0.0, 1.0])
        self.assertEqual(svg._tick_label(2.5, 2.5), "2.5")
        self.assertEqual(svg._tick_label(1000, 200), "1,000")

    def test_time_ticks_on_wall_clock_across_dst(self):
        # 25-hour day: ticks every 6 h of local wall time (not every 6 h of elapsed time)
        labels = [label for _, label in svg.time_ticks(T0, T0 + 25 * 3600, TZ)]
        self.assertEqual(labels, ["11-01 00:00", "06:00", "12:00", "18:00", "11-02 00:00"])
        hourly = [label for _, label in svg.time_ticks(T0, T0 + 5 * 3600, TZ)]
        self.assertEqual(hourly, ["00:00", "01:00", "02:00", "03:00", "04:00"])  # repeated 01:00 labelled once
        spring = 1_772_946_000.0  # 2026-03-08 00:00 EST (23-hour day)
        labels = [label for _, label in svg.time_ticks(spring, spring + 23 * 3600, TZ)]
        self.assertIn("06:00", labels)
        hourly = [label for _, label in svg.time_ticks(spring, spring + 5 * 3600, TZ)]
        self.assertNotIn("02:00", hourly)  # does not exist that day
        self.assertIn("03:00", hourly)

    def test_time_ticks_long_ranges(self):
        days = [label for _, label in svg.time_ticks(T0, T0 + 30 * 86400, TZ)]
        self.assertTrue(all(len(d) == 5 and d[2] == "-" for d in days))
        months = [label for _, label in svg.time_ticks(T0, T0 + 400 * 86400, "UTC")]
        self.assertTrue(all(re.match(r"^\d{4}-\d{2}$", m) for m in months))
        self.assertLessEqual(len(months), 8)


class Downsampling(unittest.TestCase):
    def test_keeps_extremes_and_bound(self):
        pts = [(i, 50 + 10 * math.sin(i / 50)) for i in range(20000)]
        pts[12345] = (12345, -999)  # a single-frame drop must survive
        pts[777] = (777, 999)
        out = svg.downsample_minmax(pts, 1500)
        self.assertLessEqual(len(out), 1502)
        ys = [p[1] for p in out]
        self.assertIn(-999, ys)
        self.assertIn(999, ys)
        self.assertEqual([p[0] for p in out], sorted(p[0] for p in out))

    def test_keeps_gaps(self):
        pts = [(i, None if 5000 <= i < 5100 else 1.0) for i in range(10000)]
        out = svg.downsample_minmax(pts, 500)
        gaps = [p for p in out if p[1] is None]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0][0], 5000)

    def test_small_input_unchanged(self):
        pts = [(0, 1), (1, None), (2, 3)]
        self.assertEqual(svg.downsample_minmax(pts, 1500), pts)


class Cdf(unittest.TestCase):
    def test_points(self):
        self.assertEqual(r.cdf_points([3, 1, 2, 2, float("nan")]), [(1, 25.0), (2, 75.0), (2, 75.0), (3, 100.0)])
        many = r.cdf_points(range(100000), max_points=400)
        self.assertLessEqual(len(many), 400)
        self.assertEqual(many[0], (0, 0.001))
        self.assertEqual(many[-1], (99999, 100.0))
        self.assertEqual([p[1] for p in many], sorted(p[1] for p in many))
        self.assertEqual(r.cdf_points([]), [])


if __name__ == "__main__":
    unittest.main()
