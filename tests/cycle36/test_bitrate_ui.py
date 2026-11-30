"""Cycle 36 UI (static checks, node for the helpers): "Bitrate by component" on the Graphs tab, Chart stacked/log options, PID tab
Min/Avg/Max with a TS total row, fallbacks for analyzer version 6 results, theme tokens only.

Run: PYTHONPATH=src python -m unittest tests.cycle36.test_bitrate_ui
"""
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/streamscope/static"
JS = (STATIC / "app.js").read_text()
CSS = (STATIC / "styles.css").read_text()
sys.path.insert(0, str(ROOT / "tests/ui-theme"))
import contrast  # noqa: E402

BLOCK_JS = JS[JS.index("/* cycle 36: bitrate by component"):JS.index("/* end cycle 36 bitrate */")]
CHART_JS = JS[JS.index("const Chart = {"):JS.index("window.addEventListener('resize', () =>\n  Chart.specs")]
PIDS_JS = JS[JS.index("  pids(r) {"):JS.index("  timing(r) {")]
GRAPHS_JS = JS[JS.index("  graphs(r) {"):JS.index("  audio(r) {")]
STYLE = CSS[CSS.index("/* cycle 36: bitrate by component"):]

STUB = """
const esc = (v) => String(v).replace(/[&<>"]/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const fmtNum = (n, d = 3) => (n == null ? '—' : Number(n).toFixed(d));
const fmtRate = (n) => (n == null ? '—' : n >= 1e6 ? (n / 1e6).toFixed(3) + ' Mb/s' : n >= 1e3 ? (n / 1e3).toFixed(1) + ' kb/s' : Math.round(n) + ' b/s');
const fmtSec = (s) => s.toFixed(1) + ' s';
const hex = (n) => '0x' + n.toString(16).toUpperCase().padStart(4, '0');
const pill = (t, c) => `<span class="pill ${c}">${esc(t)}</span>`;
const swatch = (c) => ` data-c="${c}"`;
const COLORS = ['#167b5b', '#285ea8', '#c17a16', '#b5542a'];
const state = {bitrateView: 'kind', bitrateLog: false};
"""


def sample(step=1, programs=0, other=False):
    n = 4
    x = [0.0, 1.0, 2.0, 3.0]

    def item(mean, lo=0, hi=0, **kw):
        out = {"mean": mean, "min_bps": min(mean), "avg_bps": sum(mean) // n, "max_bps": max(mean), **kw}
        if step > 1:
            out["min"], out["max"] = [m - 1 for m in mean], [m + 1 for m in mean]
        return out
    b = {
        "window_s": 1.0, "windows": n, "partial_windows": 1, "covered_s": 4.0, "pcr_pid": 511, "step": step, "x": x,
        "ts": item([3000, 3000, 3000, 3000]),
        "kinds": [{"key": "video", "label": "Video", "pids": [256], **item([2000, 1000, 1500, 1500])},
                  {"key": "audio", "label": "Audio", "pids": [257], **item([500, 500, 500, 500])},
                  {"key": "null", "label": "Null (stuffing)", "pids": [8191], **item([500, 1500, 1000, 1000])}],
        "programs": [], "other": None,
        "pids": [{"pid": 256, "name": "H.264", "kind": "video", **item([2000, 1000, 1500, 1500])},
                 {"pid": 257, "name": "AAC", "kind": "audio", **item([500, 500, 500, 500])}],
    }
    for k in range(programs):
        b["programs"].append({"key": f"p{k + 1}", "program_number": k + 1, "label": f"Program {k + 1}", "pids": [256 + k],
                              **item([1000, 1000, 1000, 1000])})
    if other:
        b["other"] = {"pids": [300, 301], **item([10, 10, 10, 10])}
    return b


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Helpers(unittest.TestCase):
    def run_js(self, body, source=""):
        src = STUB + BLOCK_JS + source + "\n" + body
        proc = subprocess.run(["node", "-e", src], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_by_kind_is_stacked_with_total_overlay(self):
        m = self.run_js("console.log(JSON.stringify(bitrateModel(%s, 'kind')));" % json.dumps(sample()))
        self.assertTrue(m["stacked"])
        self.assertFalse(m["log"])
        names = [s["name"] for s in m["series"]]
        self.assertEqual(names, ["Video", "Audio", "Null (stuffing)", "TS total"])   # stacking order, total line last
        self.assertTrue(m["series"][-1]["overlay"])
        self.assertNotIn("lo", m["series"][0])
        self.assertEqual([r["label"] for r in m["rows"]], names[:-1])
        self.assertEqual(m["rows"][0]["share"], 50.0)
        self.assertEqual((m["rows"][0]["min"], m["rows"][0]["avg"], m["rows"][0]["max"]), (1000, 1500, 2000))

    def test_by_pid_top_eight_shown_and_other_grey(self):
        b = sample(other=True)
        b["pids"] = [{**b["pids"][0], "pid": 256 + k} for k in range(16)]
        m = self.run_js("console.log(JSON.stringify(bitrateModel(%s, 'pid')));" % json.dumps(b))
        self.assertFalse(m["stacked"])
        self.assertTrue(m["log"])
        self.assertEqual(len(m["series"]), 17)
        self.assertEqual(len(m["hidden"]), 9)              # 8 shown, 8 more + Other start unchecked
        self.assertEqual(m["series"][-1]["name"], "Other PIDs")
        self.assertEqual(m["series"][-1]["color"], "#9aa6ad")
        self.assertEqual(m["series"][0]["name"], "PID 256 (0x0100) H.264")

    def test_by_pid_band_only_when_bucketed(self):
        flat = self.run_js("console.log(JSON.stringify(bitrateModel(%s, 'pid')));" % json.dumps(sample()))
        self.assertNotIn("lo", flat["series"][0])
        banded = self.run_js("console.log(JSON.stringify(bitrateModel(%s, 'pid')));" % json.dumps(sample(step=6)))
        self.assertEqual(banded["series"][0]["lo"], [1999, 999, 1499, 1499])
        self.assertEqual(banded["series"][0]["hi"], [2001, 1001, 1501, 1501])

    def test_by_program_button_only_for_mpts(self):
        spts = self.run_js("console.log(JSON.stringify(bitrateViews(%s).map((v) => v[0])));" % json.dumps(sample()))
        mpts = self.run_js("console.log(JSON.stringify(bitrateViews(%s).map((v) => v[0])));" % json.dumps(sample(programs=2)))
        self.assertEqual(spts, ["kind", "pid"])
        self.assertEqual(mpts, ["kind", "pid", "program"])
        m = self.run_js("console.log(JSON.stringify(bitrateModel(%s, 'program')));" % json.dumps(sample(programs=2)))
        self.assertTrue(m["stacked"])
        self.assertEqual([s["name"] for s in m["series"]], ["Program 1", "Program 2", "TS total"])

    def test_section_default_and_fallback(self):
        r = {"graphs": {"duration_s": 4, "bitrate": sample()}}
        html = self.run_js("console.log(JSON.stringify(bitrateSection(%s)));" % json.dumps(r),
                           "const Chart = {card: (id, t) => `<canvas id=\"${id}\"></canvas>`};")
        self.assertIn('data-bview="kind" class="active"', html)
        self.assertIn('data-bview="pid"', html)
        self.assertNotIn('data-bview="program"', html)
        self.assertIn('id="g-br-log"', html)
        self.assertIn("Bitrate by component", html)
        self.assertIn("PID 511", html)
        old = self.run_js("console.log(JSON.stringify(bitrateSection({graphs: {duration_s: 4}})));",
                          "const Chart = {card: () => ''};")
        self.assertIn("predates component bitrates. Press Re-analyze to build them.", old)
        self.assertNotIn("data-bview", old)

    def test_summary_table(self):
        b = sample()
        html = self.run_js("console.log(JSON.stringify(bitrateTable(%s, bitrateModel(%s, 'kind'))));" % (json.dumps(b), json.dumps(b)))
        for text in ("<th>Component</th>", "<th>PIDs</th>", ">Min<", ">Avg<", ">Max<", "Share of TS", "Video", "50.0 %", "TS total", "100.0 %",
                     "0x0100", "1.0 kb/s"):
            self.assertIn(text, html)

    def test_names_are_escaped(self):
        b = sample()
        b["pids"][0]["name"] = "<img src=x onerror=1>"
        html = self.run_js("console.log(JSON.stringify(bitrateTable(%s, bitrateModel(%s, 'pid'))));" % (json.dumps(b), json.dumps(b)))
        self.assertNotIn("<img", html)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ChartOptions(unittest.TestCase):
    """Drive Chart.render with a recording canvas context."""
    SETUP = """
const calls = [];
const ctx = new Proxy({}, {get: (t, k) => k === 'measureText' ? (s) => ({width: s.length * 6}) : (...a) => { calls.push([k, ...a]); }, set: () => true});
const canvas = {dataset: {}, getContext: () => ctx, width: 800, height: 220, style: {}};
const $ = () => canvas;
const sizeCanvas = () => ({w: 800, h: 220, dpr: 1});
const chartAxis = () => '#000', chartGrid = () => '#ccc', isDarkTheme = () => false, tc = (c) => c, zoneAbbr = () => '';
const swatch = () => '', esc = (v) => String(v), $$ = () => [], fmtNum = (n, d = 1) => Number(n).toFixed(d);
const window = {addEventListener() {}};
"""

    def run_js(self, body):
        src = self.SETUP + CHART_JS + "\n" + body
        proc = subprocess.run(["node", "-e", src], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def render(self, spec, hover=None):
        return self.run_js("""
const spec = %s;
spec.fmtY = (v) => String(Math.round(v * 100) / 100);
spec.series.forEach((s) => (s.x = [0, 1, 2]));
spec.hidden = new Set(%s);
Chart.specs.set('c', spec);
Chart.render('c');
calls.length = 0;
Chart.render('c', %s);
const texts = calls.filter((c) => c[0] === 'fillText').map((c) => c[1]);
console.log(JSON.stringify({texts, geom: canvas._geom}));""" % (json.dumps(spec["spec"]), json.dumps(spec.get("hidden", [])), json.dumps(hover)))

    SPEC = {"series": [{"name": "A", "y": [10, 20, 30], "color": "#167b5b"}, {"name": "B", "y": [5, 5, 5], "color": "#285ea8"},
                       {"name": "Total", "y": [15, 25, 35], "color": "#17202a", "overlay": True}],
            "stacked": True, "total": "Sum"}

    def test_stacked_axis_follows_visible_series_and_restacks(self):
        both = self.render({"spec": self.SPEC, "hidden": ["Total"]})
        only_a = self.render({"spec": self.SPEC, "hidden": ["Total", "B"]})
        top_both = max(float(t) for t in both["texts"] if re.fullmatch(r"[\d.]+", t))
        top_a = max(float(t) for t in only_a["texts"] if re.fullmatch(r"[\d.]+", t))
        self.assertGreater(top_both, top_a)              # stack top 35 (30 + 5) vs 30

    def test_tooltip_shows_own_values_and_total_of_visible(self):
        out = self.render({"spec": self.SPEC}, {"x": 2})
        self.assertIn("A: 30", out["texts"])
        self.assertIn("B: 5", out["texts"])            # own value, not the stack height 35
        self.assertIn("Total: 35", out["texts"])
        self.assertIn("Sum: 35", out["texts"])         # total of the visible components (overlay not added twice)
        hidden = self.render({"spec": self.SPEC, "hidden": ["B"]}, {"x": 2})
        self.assertIn("Sum: 30", hidden["texts"])
        self.assertNotIn("B: 5", hidden["texts"])

    def test_tooltip_band_shows_mean_and_range(self):
        spec = {"series": [{"name": "P", "y": [10, 20, 30], "lo": [8, 15, 25], "hi": [12, 25, 35], "color": "#167b5b"}]}
        out = self.render({"spec": spec}, {"x": 1})
        self.assertIn("P: 20 (15 … 25)", out["texts"])

    def test_log_axis_labels_decades_and_floor(self):
        spec = {"series": [{"name": "V", "y": [50000, 1000, 0], "color": "#167b5b"}, {"name": "S", "y": [30, 30, 30], "color": "#285ea8"}],
                "log": True}
        out = self.render({"spec": spec}, {"x": 2})
        labels = [t for t in out["texts"] if re.fullmatch(r"[\d.]+", t)]
        self.assertIn("0", labels)                      # floor for values <= 0
        for decade in ("10", "100", "1000", "10000"):
            self.assertIn(decade, labels)
        self.assertNotIn("50000", labels)
        self.assertIn("V: 0", out["texts"])             # the tooltip still shows the real value


class Wiring(unittest.TestCase):
    def test_graphs_tab_order(self):
        self.assertLess(GRAPHS_JS.index("bitrateSection(r)"), GRAPHS_JS.index("'g-acc'"))
        self.assertIn("drawBitrate(r);", JS[JS.index("const REPORT_AFTER"):JS.index("Chart.draw('g-acc'")])

    def test_chart_helper_options(self):
        for text in ("spec.stacked", "spec.log", "stackOf.get(s)", "s.overlay", "spec.total"):
            self.assertIn(text, CHART_JS)

    def test_pid_tab_columns_and_total_row(self):
        self.assertIn("Bitrate (1 s windows)", PIDS_JS)
        self.assertIn('colspan="3"', PIDS_JS)
        self.assertIn('rowspan="2"', PIDS_JS)
        for col in (">Min<", ">Avg<", ">Max<"):
            self.assertIn("<th class=\"num\">" + col[1:-1] + "</th>", PIDS_JS)
        self.assertNotIn(">Bitrate</th>", PIDS_JS)
        self.assertIn("ts_bitrate_min_bps, r.ts_bitrate_bps, r.ts_bitrate_max_bps", PIDS_JS)
        self.assertIn("TS total", PIDS_JS)
        self.assertIn("p.bitrate_min_bps, p.bitrate_bps, p.bitrate_max_bps", PIDS_JS)

    def test_version6_fallbacks(self):
        self.assertIn("Re-analyze to compute 1 s minimum and maximum", PIDS_JS)
        self.assertIn("(r.analyzer_version || 0) < 7", PIDS_JS)
        self.assertIn("predates component bitrates. Press Re-analyze to build them.", BLOCK_JS)

    def test_colors_come_from_the_dark_theme_map(self):
        dark_map = JS[JS.index("const DARK_SERIES"):JS.index("function tc(")]
        for color in set(re.findall(r"'(#[0-9a-fA-F]{6})'", BLOCK_JS)):
            self.assertIn(color.lower(), dark_map.lower(), color)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class PidTab(unittest.TestCase):
    def render(self, report):
        src = STUB + "const R = {" + PIDS_JS.rstrip().rstrip(",") + "};\nconsole.log(JSON.stringify(R.pids(%s)));" % json.dumps(report)
        proc = subprocess.run(["node", "-e", src], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def pid_row(self, **kw):
        return {"pid": 256, "pid_hex": "0x0100", "name": "H.264", "kind": "video", "observed": True, "advertised": True,
                "program_number": 1, "packets": 1000, "percent": 50.0, "bitrate_bps": 1500000, "cc_errors": 0,
                "scrambled_packets": 0, "pcr": False, **kw}

    def test_version7_has_min_avg_max_and_total_row(self):
        html = self.render({"analyzer_version": 7, "packets": 2000, "ts_bitrate_bps": 3000000, "ts_bitrate_min_bps": 2900000,
                            "ts_bitrate_max_bps": 3100000,
                            "pids": [self.pid_row(bitrate_min_bps=1000000, bitrate_max_bps=2000000)]})
        self.assertIn('<tr class="ts-total">', html)
        self.assertLess(html.index("ts-total"), html.index("0x0100"))
        for text in ("2.900 Mb/s", "<b>3.000 Mb/s</b>", "3.100 Mb/s", "1.000 Mb/s", "<b>1.500 Mb/s</b>", "2.000 Mb/s"):
            self.assertIn(text, html)
        self.assertNotIn("predates", html)

    def test_version6_shows_dashes_title_and_hint(self):
        html = self.render({"analyzer_version": 6, "packets": 2000, "ts_bitrate_bps": 3000000, "pids": [self.pid_row()]})
        self.assertIn("This analysis predates 1 s minimum and maximum bitrates", html)
        self.assertIn('title="Re-analyze to compute 1 s minimum and maximum">—</td>', html)
        self.assertIn("<b>1.500 Mb/s</b>", html)          # Avg is the old bitrate_bps, always there

    def test_short_capture_has_its_own_title(self):
        html = self.render({"analyzer_version": 7, "packets": 10, "ts_bitrate_bps": None, "ts_bitrate_min_bps": None,
                            "ts_bitrate_max_bps": None, "pids": [self.pid_row(bitrate_bps=None, bitrate_min_bps=None, bitrate_max_bps=None)]})
        self.assertIn("No complete 1 s window in this capture", html)
        self.assertNotIn("predates", html)


class Styles(unittest.TestCase):
    def test_tokens_only(self):
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", STYLE), [])
        for token in ("--ink", "--line", "--th-bg"):
            self.assertIn(token, STYLE)

    def test_wraps_on_narrow_screens(self):
        self.assertIn("flex-wrap: wrap", STYLE)

    def test_contrast_both_themes(self):
        light, dark, _ = contrast.blocks(CSS)
        dark = {**light, **dark}
        for name, pal in (("light", light), ("dark", dark)):
            for fg, bg in (("--ink", "--th-bg"), ("--ink", "--panel")):
                ratio = contrast.ratio(pal[fg], pal[bg])
                self.assertGreaterEqual(ratio, 4.5, f"{fg} on {bg} ({name}): {ratio:.2f}")


if __name__ == "__main__":
    unittest.main()
