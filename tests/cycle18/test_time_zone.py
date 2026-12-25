"""Cycle 18 work stream B (docs/design/cycle18-admin-page.md section 4): per-browser display time zone. Offline checks of the Admin control,
the wiring in app.js and, with node, the REAL zone helpers extracted from app.js (round trips across DST, the header label).

Run: PYTHONPATH=src python3 -m unittest discover -s tests/cycle18 -t tests -v"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
JS = (STATIC / "app.js").read_text()
TIMELINE = (STATIC / "timeline.js").read_text()
REPORTS = (STATIC / "reports.js").read_text()
CSS = (STATIC / "styles.css").read_text()


def block(name: str) -> str:
    """Source of `function name(...) {...}` or `const name = ...;` from app.js (brace matching, as tests/cycle23)."""
    m = re.search(rf"^(async function {name}\(|function {name}\(|const {name} =\s)", JS, re.M)
    if not m:
        raise AssertionError(f"{name} not found in app.js")
    i, depth, opened = m.start(), 0, False
    is_function = "function" in m.group(1)
    while i < len(JS):
        ch = JS[i]
        if ch in "({[":
            depth += 1
            opened = True
        elif ch in ")}]":
            depth -= 1
        if depth == 0 and ((is_function and opened and ch == "}") or (not is_function and ch == ";")):
            return JS[m.start():i + 1]
        i += 1
    raise AssertionError(f"unterminated {name}")


HELPERS = ("browserZone", "validZone", "TZ", "displayZone", "clockOptions", "fmtClock", "fmtTime", "zoneOffset", "zonedInput",
           "parseZonedInput", "zoneAbbr", "zoneDiffers")


def node(expr: str, pref: str = "", tz: str = "America/Los_Angeles"):
    """Evaluates expr with the helpers, the display zone `pref` and the process (browser) zone `tz`."""
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    prelude = "const localStorage = {getItem: () => null};\nlet clockFormat = '24';\n" + "\n".join(block(n) for n in HELPERS)
    script = f"{prelude}\nTZ.pref = {json.dumps(pref)};\nprocess.stdout.write(JSON.stringify({expr}));\n"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": tz})
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


# 2026-11-01: 04:00 UTC = 00:00 EDT, 05:30 UTC = 01:30 EDT (the first 01:30), 07:00 UTC = 02:00 EST; 2026-03-08 07:00 UTC = 03:00 EDT,
# right after the spring-forward gap. The second 01:30 of 2026-11-01 (06:30 UTC) cannot round-trip: a wall time names its first occurrence.
SAMPLES = [1793505600, 1793511000, 1793520000, 1772953200, 1772960400, 1795400000, 1795400000.75]


class Markup(unittest.TestCase):
    def test_control_sits_in_this_browser_section(self):
        section = INDEX[INDEX.index('<section id="admin-display"'):]
        section = section[:section.index("</section>")]
        for needle in ('<select id="time-zone">', '<label for="time-zone">Time zone</label>', 'value="" id="time-zone-browser"',
                       '<option value="UTC">UTC</option>', 'value="server" id="time-zone-server" hidden', '<option value="other">Other…</option>',
                       'id="time-zone-other"', 'list="time-zone-list"', 'aria-label="IANA time zone name"', '<datalist id="time-zone-list">',
                       'id="time-zone-use"'):
            self.assertIn(needle, section)
        self.assertIn("Theme, clock format and time zone are kept.", section)

    def test_every_datetime_input_names_the_zone(self):
        inputs = re.findall(r'(\w+) <span class="tz" data-tz-label></span> <input id="([\w-]+)" type="datetime-local"', INDEX)
        self.assertEqual(sorted(i for _, i in inputs), sorted(["sf-from", "sf-to", "srt-from", "srt-to"]))
        self.assertEqual(INDEX.count('type="datetime-local"'), 4)
        # the Timeline builds its own From/To (with the zone label) and reads them in the display zone
        self.assertIn("tz.dataset.tzLabel = '';", TIMELINE)
        self.assertIn("parseZonedInput(this.from.value)", TIMELINE)

    def test_new_css_uses_variables_only(self):
        block_css = CSS[CSS.index("/* Display time zone and presentation polish"):]
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", block_css), [])
        self.assertNotRegex(block_css, r"\b(rgb|hsl)a?\(")


class Wiring(unittest.TestCase):
    def test_storage_key_and_values(self):
        self.assertIn("const TZ_KEY = 'streaminsight.timeZone';", JS)
        self.assertIn("return v === 'server' ? v : validZone(v) || '';", block("TZ"))
        self.assertIn("event.key !== TZ_KEY", JS)

    def test_clock_options_carry_the_zone(self):
        self.assertIn("timeZone: displayZone()", block("clockOptions"))
        self.assertIn("...clockOptions()", block("fmtClock"))
        self.assertIn("...clockOptions()", block("healthTime"))

    def test_no_browser_zone_parsing_left(self):
        self.assertNotIn("Date.parse(", JS)
        self.assertNotIn("toLocalInput", JS)
        self.assertNotIn("getTimezoneOffset", JS.replace(block("zoneOffset"), ""))
        for needle in ("parseZonedInput(c.from)",
                       "parseZonedInput($('#' + prefix + '-from').value)"):
            self.assertIn(needle, JS)

    def test_alarm_chart_dates_and_axes_follow_the_zone(self):
        self.assertIn("timeZone: displayZone()", TIMELINE)
        self.assertIn("timeTicks(since, until, width, (t) => zoneOffset(t))", TIMELINE)
        self.assertIn("zoneAbbr(win.until)", TIMELINE)
        self.assertIn("xZone: true", block("drawHealthChart"))

    def test_zone_change_keeps_typed_instants_and_redraws(self):
        body = block("setZone")
        self.assertLess(body.index("parseZonedInput"), body.index("TZ.pref = pref"))
        self.assertIn("zonedInput(t)", body)
        retime = block("retime")
        for needle in ("renderZoneLabels()", "drawTimelines()", "refresh()", "renderScte()",
                       "window.siViews?.reports?.retime?.()"):
            self.assertIn(needle, retime)

    def test_server_zone_comes_from_health(self):
        self.assertIn("api('/api/health?range=300')).server_time_zone", block("loadServerZone"))
        self.assertIn("noteServerZone(h.server_time_zone)", block("loadHealth"))

    def test_reports_page_times_follow_the_display_zone(self):
        self.assertIn("const fmtShown = (t) => (t ? `${fmtTime(t)} ${zoneAbbr(t)}` : '–');", REPORTS)
        self.assertIn("fmtShown(r.created)", REPORTS)
        self.assertIn("fmtShown(o.created)", REPORTS)
        self.assertIn("retime()", REPORTS)


class Helpers(unittest.TestCase):
    def round_trip(self, pref, tz="America/Los_Angeles"):
        got = node(f"{json.dumps(SAMPLES)}.map((t) => parseZonedInput(zonedInput(t)))", pref, tz)
        self.assertEqual(got, [int(t) for t in SAMPLES])

    def test_round_trip_utc(self):
        self.round_trip("UTC")

    def test_round_trip_new_york_across_dst(self):
        self.round_trip("America/New_York")

    def test_round_trip_kolkata(self):
        self.round_trip("Asia/Kolkata")

    def test_round_trip_browser_zone(self):
        self.round_trip("", "America/New_York")
        self.round_trip("", "Europe/Paris")

    def test_typed_wall_times(self):
        ny = node("['2026-11-01T01:30', '2026-11-01T01:30:00', '2026-03-08T02:30', '2026-11-22T10:00:00', 'bad'].map(parseZonedInput)",
                  "America/New_York")
        self.assertEqual(ny[:2], [1793511000, 1793511000])      # repeated 01:30: the first one (EDT)
        self.assertEqual(ny[2], 1772955000)                    # skipped 02:30: 03:30 EDT
        self.assertEqual(ny[3], 1795359600)                    # 10:00 EST = 15:00 UTC
        self.assertIsNone(ny[4])                               # NaN -> null in JSON
        self.assertEqual(node("parseZonedInput('2026-11-22T10:00')", "UTC"), 1795341600)
        self.assertEqual(node("zonedInput(1793514600)", "America/New_York"), "2026-11-01T01:30:00")  # the second 01:30 (EST)

    def test_formatting_and_labels(self):
        self.assertEqual(node("zonedInput(1795341600)", "Asia/Kolkata"), "2026-11-22T15:30:00")
        self.assertEqual(node("[zoneAbbr(1795341600), zoneOffset(1795341600)]", "America/New_York"), ["EST", -300])
        self.assertEqual(node("zoneAbbr(1795341600)", "UTC"), "UTC")
        self.assertEqual(node("fmtClock(new Date(1795341600000))", "UTC"), "10:00:00")
        self.assertEqual(node("fmtClock(new Date(1795341600000))", "America/New_York"), "05:00:00")
        # the browser zone is the default; the header names the zone only when it differs from the browser's
        self.assertEqual(node("[displayZone() ?? null, zoneDiffers()]", "", "Asia/Tokyo"), [None, False])
        self.assertEqual(node("zoneDiffers()", "UTC", "Asia/Tokyo"), True)
        self.assertEqual(node("zoneDiffers()", "Asia/Tokyo", "Asia/Tokyo"), False)
        self.assertEqual(node("[validZone('utc'), validZone('Mars/Base'), validZone('')]", ""), ["UTC", None, ""])

    def test_server_preference_without_a_known_zone_uses_the_browser_zone(self):
        self.assertEqual(node("displayZone() ?? null", "server"), None)
        self.assertEqual(node("(TZ.server = 'America/New_York', displayZone())", "server"), "America/New_York")


@unittest.skipUnless((Path(__file__).resolve().parent / "shots").is_dir(), "screenshots are not part of the public repository")
class Screenshots(unittest.TestCase):
    """Real monolith (tests/cycle23/ui/run_local.py, server TZ America/New_York, browser America/Los_Angeles), 1440x900."""

    def test_shots_are_committed(self):
        shots = Path(__file__).resolve().parent / "shots"
        for name in ("08-time-zone-admin-light", "08-time-zone-admin-dark", "09-alarms-new-york-dark", "10-scte35-new-york-light",
                     "11-health-utc-dark", "12-reports-utc-dark"):
            path = shots / f"{name}.jpg"
            self.assertTrue(path.is_file(), name)
            self.assertGreater(path.stat().st_size, 5000, name)


if __name__ == "__main__":
    unittest.main()
