"""Cycle 23 W5 (docs/design/cycle23-e2e-audit.md): presentation polish. U4 b-d (zone labels on tables and chart axes, *_utc CSV columns,
capture names with the UTC offset; a) server_time_zone in /api/health), U8 (input names), U10 (Splice PTS unit), X1-X5 (tab ARIA,
control names, one h1, non-colour cues, SCTE-35 Decode first). The display zone itself is cycle 18 B (tests/cycle18/test_time_zone.py).

Run: PYTHONPATH=src python3 -m unittest discover -s tests/cycle23 -t tests -v"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from streamscope import alarm_search, monitor
from streamscope.library import Library, LibraryRoots
from streamscope.monitor import CAPTURE_NAME, MonitorManager, capture_stamp

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
JS = (STATIC / "app.js").read_text()
REPORTS = (STATIC / "reports.js").read_text()
CSS = (STATIC / "styles.css").read_text()
MONITOR = (ROOT / "src/streamscope/monitor.py").read_text()


def block(name: str) -> str:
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


def node(expr: str, setup: str = ""):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    prelude = ("const document = {createElement: () => { const d = {set textContent(v) { d.innerHTML = String(v).replace(/&/g, '&amp;')"
               ".replace(/</g, '&lt;').replace(/>/g, '&gt;'); }}; return d; }};\nconst tc = (c) => c;\n"
               "const state = {streams: [{id: 'sports1', name: 'SPORTS1'}, {id: 'la', name: 'La'}]};\nconst AF = {inputCounts: new Map(), inputs: new Set()};\n"
               + "\n".join(block(n) for n in ("esc", "swatch", "INPUT_COLORS", "inputOrder", "inputColor", "inputName", "inputLabel",
                                                "inputKnown", "inputCell")))
    script = f"{prelude}\n{setup}\nprocess.stdout.write(JSON.stringify({expr}));\n"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def with_tz(name: str):
    """Context: the process zone set to `name` (time.localtime follows), restored afterwards."""
    class Ctx:
        def __enter__(self):
            self.patch = mock.patch.dict(os.environ, {"TZ": name})
            self.patch.start()
            time.tzset()

        def __exit__(self, *exc):
            self.patch.stop()
            time.tzset()
    return Ctx()


class CaptureNames(unittest.TestCase):
    """U4 d: capture file names carry the server zone's UTC offset (Q3: keep local time, add the offset)."""

    def test_stamp_has_the_offset(self):
        with with_tz("America/New_York"):
            self.assertEqual(capture_stamp(1795341600), "20261122-050000-0500")    # 10:00 UTC, EST
            self.assertEqual(capture_stamp(1782136800), "20260622-100000-0400")    # summer, EDT
        with with_tz("Asia/Kolkata"):
            self.assertEqual(capture_stamp(1795341600), "20261122-153000+0530")
        with with_tz("UTC"):
            self.assertEqual(capture_stamp(1795341600), "20261122-100000+0000")

    def test_every_capture_name_uses_the_stamp(self):
        self.assertNotIn("time.strftime('%Y%m%d-%H%M%S')", MONITOR)
        self.assertNotIn('time.strftime("%Y%m%d-%H%M%S")', MONITOR)
        self.assertIn('f"{self.config.id}-{capture_stamp()}-buffer.ts"', MONITOR)
        self.assertIn("stamp = capture_stamp()", MONITOR)

    def test_old_and_new_names_both_match(self):
        names = {
            "la-20261111-134702-buffer.ts": ("la", None, "buffer"),                    # before cycle 23
            "la-20261111-134702-0500-buffer.ts": ("la", "-0500", "buffer"),
            "la-2-20261111-134702+0530-rec-30s.ts": ("la-2", "+0530", "rec-30s"),
            "SPORTS1-VVC-20261111-134702-trigger-CC-ERROR.ts": ("SPORTS1-VVC", None, "trigger-CC-ERROR"),
            "SPORTS1-VVC-20261111-134702-0500-rec-manual.ts": ("SPORTS1-VVC", "-0500", "rec-manual"),
        }
        for name, (stream, offset, kind) in names.items():
            m = CAPTURE_NAME.match(name)
            self.assertTrue(m, name)
            self.assertEqual((m["stream"], m["offset"], m["kind"]), (stream, offset, kind), name)
        # the cluster's probe-gateway owner_of stamp still finds negative-offset names (lab: America/New_York)
        self.assertRegex("la-20261111-134702-0500-buffer.ts", r"-\d{8}-\d{6}-")


class OldNamesStillWork(unittest.TestCase):
    """Library (PQ and TS Analyzer pickers), media listing, path resolution (analysis, PQ, frame viewer) and capture deletes take
    names with and without the offset alike."""

    NAMES = ("la-20261111-134702-buffer.ts", "la-20261111-134702-0500-buffer.ts", "la-20261111-134702+0530-rec-30s.ts")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        (root / "captures").mkdir()
        config = root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(root / "captures"), "database": str(root / "db" / "t.db"), "streams": []}))
        self.manager = MonitorManager(config)
        self.roots = LibraryRoots(self.manager, root / "pq")
        self.roots.ensure()
        self.paths = []
        for name in self.NAMES:
            path = root / "captures" / name
            path.write_bytes(b"\x47" * 188)
            self.paths.append(path)

    def tearDown(self):
        self.manager.store.db.close()
        self.tmp.cleanup()

    def test_listings_resolution_and_delete(self):
        listed = {item["name"] for item in Library(self.manager, self.roots).list(kind="ts")["files"]}
        self.assertTrue(set(self.NAMES) <= listed, listed)
        media = {Path(item["path"]).name for item in self.manager.list_media()}
        self.assertTrue(set(self.NAMES) <= media, media)
        for path in self.paths:
            self.assertEqual(self.manager.resolve_media(str(path)), path)
        self.manager.delete_capture(str(self.paths[0]))
        self.assertFalse(self.paths[0].exists())


class ServerZone(unittest.TestCase):
    """U4 a: /api/health carries the IANA name of the server (process) zone."""

    def fake(self):
        telemetry = SimpleNamespace(window_s=600, recent=lambda *a: 0, last_at=lambda *a: None)
        return SimpleNamespace(streams=lambda: [], progress={},
                               health_sampler=SimpleNamespace(telemetry=telemetry, report=lambda r: {"at": 1.0}))

    def test_health_reports_the_process_zone(self):
        with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
            self.assertEqual(MonitorManager.health(self.fake(), 900)["server_time_zone"], "America/New_York")
        with mock.patch.dict(os.environ, {"TZ": ":Asia/Kolkata"}):
            self.assertEqual(MonitorManager.health(self.fake(), 900)["server_time_zone"], "Asia/Kolkata")

    def test_ui_uses_it_only_when_present(self):
        self.assertIn("noteServerZone(h.server_time_zone)", JS)
        self.assertIn("const zone = validZone(name || '');", block("noteServerZone"))


class Tables(unittest.TestCase):
    def test_time_headers_name_the_zone(self):
        tz = '<span class="tz" data-tz-label></span>'
        for header in ("Time", "First", "Last"):
            self.assertNotIn(f"<th>{header}</th>", INDEX)
        self.assertEqual(INDEX.count(f"<th>Time {tz}</th>"), 2)             # health events, notification log
        self.assertIn(f"<th>Time {tz}</th>", (STATIC / "ui/alarm-list.js").read_text())   # the alarm records (2.9.0)
        self.assertEqual(INDEX.count(f"<th>First {tz}</th>"), 2)            # compare, report
        self.assertIn(f"<th>Received {tz}</th>", INDEX)
        labels = block("renderZoneLabels")
        self.assertIn("$$('[data-tz-label]')", labels)
        self.assertIn("e.title = title", labels)

    def test_csv_time_columns_are_utc(self):
        # 2.10.0: the server writes the file, with the columns of before in the same order and three more
        self.assertEqual(alarm_search.CSV_HEADER[:8], ["time_utc", "priority", "input", "input_name", "alarm", "pid", "message", "value"])
        self.assertIn("/api/alarms/export.csv?", JS)
        self.assertIn("'received_utc,source,source_name,pid,command,", JS)
        self.assertNotIn("['time', 'priority',", JS)
        source = Path(alarm_search.__file__).read_text()                    # the server names the file, with a UTC stamp
        self.assertIn('filename="alarms_%s.csv"', source)
        self.assertIn('datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")', source)

    def test_scte_table_decode_first_and_pts_unit(self):
        head = INDEX[INDEX.index('<table class="scte-table">'):]
        head = head[:head.index("</thead>")]
        cells = re.findall(r"<th(?:\s[^>]*)?>(.*?)</th>", head, re.S)
        self.assertEqual(cells[0], '<span class="sr-only">Decode</span>')
        self.assertTrue(cells[1].startswith("Received"))
        self.assertIn("Splice PTS (s)", cells)
        self.assertEqual(len(cells), 15)
        row = block("scteRow")
        self.assertTrue(row.index('data-scte="${i}"') < row.index("fmtTime(source.ts)"))
        self.assertIn("ticks (90 kHz)", row)
        self.assertIn('class="wrap scte-seg"', row)
        report = JS[JS.index('<table class="scte-table"><thead><tr>'):]
        self.assertEqual(len(re.findall(r"<th(?:\s[^>]*)?>", report[:report.index("</thead>")])), 15)
        self.assertRegex(CSS, r"\.scte-table \.scte-seg \{\s*width: 14em;\s*min-width: 12em;\s*white-space: normal;")

    def test_input_names_not_ids(self):
        self.assertIn("inputCell(source.name)", block("scteRow"))
        self.assertIn("name: x.stream_id, input: true", block("renderScte"))
        self.assertIn("inputLabel(s.stream_id)", block("loadScteFacets"))
        cells = node("[inputCell('sports1'), inputCell('hallmark-161'), inputCell('la', inputLabel('la'))]")
        self.assertIn(">SPORTS1</span>", cells[0])
        self.assertIn('title="Input id: sports1"', cells[0])
        self.assertIn("hallmark-161 <small class=\"muted-text\">(deleted)</small>", cells[1])
        self.assertIn("(no longer configured)", cells[1])
        self.assertIn(">La (la)</span>", cells[2])
        # before the input list is loaded nothing is marked deleted
        self.assertNotIn("deleted", node("inputCell('x')", "state.streams = [];"))


class Accessibility(unittest.TestCase):
    def test_tab_pattern(self):
        nav = INDEX.split("<nav>")[1].split("</nav>")[0]
        self.assertIn('<div class="tablist" role="tablist" aria-label="Views">', nav)
        self.assertLess(nav.index("</div>"), nav.index('id="add-stream"'))   # + Add input is not a tab
        self.assertIn(".tablist {\n  display: contents;", CSS)
        sync = block("syncTabAria")
        for needle in ("aria-selected", "b.tabIndex = on ? 0 : -1", "aria-controls"):
            self.assertIn(needle, sync)
        self.assertIn("syncTabAria();\n}", block("show"))
        self.assertIn("b.setAttribute('role', 'tab')", JS)
        self.assertIn("v.setAttribute('role', 'tabpanel')", JS)
        self.assertIn("{ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1}", JS)

    def test_audited_controls_have_names(self):
        class Controls(HTMLParser):
            def __init__(self):
                super().__init__()
                self.found = {}
                self.labels = 0

            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if tag == "label":
                    self.labels += 1
                key = a.get("id") or a.get("name") or a.get("class")
                if tag in ("select", "input"):
                    self.found.setdefault(key, []).append(a.get("aria-label"))

        p = Controls()
        p.feed(INDEX)
        for key in ("graph-stream", "net-metric", "analyze-file", "src-file file-select", "src-stream", "scrub",
                    "t_unit", "t_cooldown"):
            self.assertTrue(p.found.get(key) and all(p.found[key]), key)
        self.assertEqual(len(p.found["src-stream"]), 2)

    def test_one_h1(self):
        self.assertEqual(re.findall(r"<h1[^>]*>(.*?)</h1\s*>", INDEX), ["StreamInsight"])
        self.assertNotIn("<h1", REPORTS)
        self.assertNotIn("<h1", JS)
        self.assertEqual(INDEX.count('<h2 class="view-title">'), 9)
        self.assertRegex(CSS, r"h1,\n\.view-title \{\n  font-size: 24px;")
        self.assertRegex(CSS, r"\.fleet-head h1,\n\.fleet-head \.view-title \{\n  font-size: 28px;")

    def test_status_not_by_colour_only(self):
        cell = JS[JS.index("const cell = (label, value, warn, title = '') =>"):]
        cell = cell[:cell.index("\n  const ipCell")]
        self.assertIn('<b class="warn-mark" aria-hidden="true">!</b><span class="sr-only"> (above the limit)</span>', cell)
        chip = block("srtChip")
        self.assertIn('aria-label="${esc(`${state}: ${text}. Open ${name} link statistics`)}"', chip)
        self.assertIn("verdict === 'bad' || verdict === 'warn' ? '!' : ''", chip)


if __name__ == "__main__":
    unittest.main()
