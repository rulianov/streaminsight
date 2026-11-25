"""Cycle 20 W2 + W7a (docs/cycle20-pq-library-ingest-reports.md 1.2, 2.4, 3, 7.4): offline checks of the Picture quality page markup,
wiring, styles and the committed browser shots. stdlib only; node is optional (the helper checks skip without it).

Run: python3 -m unittest discover -s tests/cycle20/ui -t tests -v
Live checks: tests/cycle20/ui/run_local.py (real monolith + report-API stub), make_media.sh, shoot.mjs."""
import json
import re
import shutil
import subprocess
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
JS = (STATIC / "app.js").read_text()
CSS = (STATIC / "styles.css").read_text()
SHOTS = Path(__file__).resolve().parent / "shots"
sys.path.insert(0, str(ROOT / "tests/ui-theme"))
import contrast  # noqa: E402


def block(start, end_marker):
    a = INDEX.index(start)
    return INDEX[a:INDEX.index(end_marker, a)]


QUALITY = block('<section id="quality" class="view">', '<section id="inspector" class="view">')
META = block('<dialog id="meta-dialog">', '</dialog>')
REPORT = block('<dialog id="pq-report-dialog"', '</dialog>')
PQ_JS = JS[JS.index('/* ------------------------------------------------------------ picture quality'):JS.index('/* ------------------------------------------------------------ Admin (cycle 18)')]


class Controls(HTMLParser):
    """Every form control with whether it has an accessible name (wrapping label, aria-label or label[for])."""

    def __init__(self):
        super().__init__()
        self.stack, self.controls, self.ids = [], [], []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.append(a["id"])
        if tag in ("input", "select", "textarea") and a.get("type") != "hidden" and "hidden" not in a:
            self.controls.append((a.get("id") or a.get("name"), bool(a.get("aria-label")) or "label" in self.stack))
        if tag not in ("input", "br", "img", "meta", "link", "hr", "option"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag):]


def parse(html):
    p = Controls()
    p.feed(html)
    return p


class Markup(unittest.TestCase):
    def test_page_bands_in_order(self):
        order = [QUALITY.index(f'id="{i}"') for i in ("pq-library", "pq-new", "pq-sets-band", "pq-result", "pq-reports")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("Where to put files", QUALITY)
        self.assertNotIn('id="pq-roots"', QUALITY)

    def test_three_steps(self):
        for n, legend in ((1, "Reference (master)"), (2, "Encodes"), (3, "Settings")):
            self.assertRegex(QUALITY, r'id="pq-step-%d">\s*<legend><span class="pq-step-n" aria-hidden="true">%d</span> %s' % (n, n, re.escape(legend)))
        self.assertIn('id="pq-set-name"', QUALITY)
        self.assertIn('id="pq-estimate" aria-live="polite"', QUALITY)

    def test_viewer_mount_point_after_legend(self):
        """Cycle 21 W4 mounts its PQ viewer here (docs/cycle21-alignment-viewer-inspector.md section 6)."""
        self.assertRegex(QUALITY, r'<div class="legend" id="pq-legend"></div>\s*<div id="pq-viewer"[ >]')
        self.assertIn('<canvas id="pq-chart" height="300"', QUALITY)

    def test_every_control_has_a_name(self):
        for name, html in (("quality", QUALITY), ("meta", META), ("report", REPORT)):
            p = parse(html)
            unnamed = [c for c, ok in p.controls if not ok]
            self.assertEqual(unnamed, [], f"{name}: controls without a label or aria-label")

    def test_ids_unique(self):
        ids = parse(INDEX).ids
        self.assertEqual(sorted({i for i in ids if ids.count(i) > 1}), [])

    def test_tabs_and_menu_are_accessible(self):
        self.assertIn('role="tablist"', QUALITY)
        self.assertEqual(len(re.findall(r'role="tab" data-view="(frames|rq|cdf)"', QUALITY)), 3)
        self.assertIn('aria-haspopup="true"', QUALITY)
        self.assertIn('id="pq-add-menu" class="pq-menu" role="menu" hidden', QUALITY)
        self.assertEqual(len(re.findall(r'role="menuitem"', QUALITY)), 2)  # cycle 32: masters/encodes are buttons, the menu keeps inbox + advice

    def test_meta_dialog_extended_fields(self):
        for needle in ('id="meta-more"', 'name="role"', 'name="tags"', 'id="meta-settings-rows"', 'id="meta-settings-add"',
                       'id="meta-setting-keys"', 'id="meta-origin"'):
            self.assertIn(needle, META)
        # the plain dialog (TS upload) keeps the three original fields first
        self.assertLess(META.index('name="description"'), META.index('id="meta-more"'))

    def test_report_dialog(self):
        for needle in ('id="pq-report-template"', 'id="pq-report-jobs"', 'id="pq-report-metrics"', 'id="pq-report-sections"',
                       'id="pq-report-formats"', 'id="pq-report-paper"', 'id="pq-report-preview"', 'id="pq-report-generate"',
                       'id="pq-report-save-tpl"', 'value="letter"'):
            self.assertIn(needle, REPORT)
        self.assertLess(REPORT.index('value="letter"'), REPORT.index('value="a4"'))  # US Letter default (20.6)

    def test_ts_analyzer_compare_button(self):
        toolbar = block('<section id="analysis" class="view">', '<p class="upl-help" id="ts-upload-help"')
        self.assertIn('id="analyze-compare-pq"', toolbar)
        self.assertIn("$('#analyze-compare-pq').disabled = !file;", JS)
        self.assertIn('id="report-compare-pq"', JS)


class Wiring(unittest.TestCase):
    def test_functions_exist(self):
        for name in ("loadPq", "loadLibrary", "renderPqLibrary", "renderPqForm", "renderPqSelected", "togglePqOutput", "pqProbe",
                     "loadPqJobs", "renderPqSets", "showPqResults", "renderPqResults", "drawPqChart", "drawPqRateQuality",
                     "drawPqCdf", "pqReportDetect", "pqReportOpen", "pqReportCollect", "loadPqReports", "renderPqReports",
                     "pqOpenWith", "pqTransport", "mediaName"):
            self.assertRegex(JS, r"(async )?function %s\(" % name, name)

    def test_redraw_hooks_kept(self):
        self.assertIn("drawCharts(); drawAlarmChart(); drawPqChart();", JS)
        self.assertIn("window.addEventListener('resize', drawPqChart);", JS)
        self.assertIn("hooks: {draw: [], click: []}", PQ_JS)
        self.assertIn("for (const hook of PQ.hooks.draw) hook(x, c._pq);", PQ_JS)
        self.assertIn("for (const hook of PQ.hooks.click) hook({t, hits, event});", PQ_JS)

    def test_api_contract(self):
        for needle in ("'/api/library?kind=pq'", "'/api/library/meta'", "'/api/library/meta/bulk'", "'/api/library/file'",
                       "`/api/pq/batches/${", "body.batch = PQ.appendTo.batch", "body.batch_name = ", "'/api/pq/reports/capabilities'",
                       "'/api/pq/report-templates'", "'/api/pq/reports'", "'/api/pq/reports/preview'", "/download?format=",
                       "PQ.uploadMasters = UploadButton($('#pq-upload-masters-btn')"):  # cycle 32: uploads go through UploadButton
            self.assertIn(needle, PQ_JS, needle)
        self.assertIn("method: 'PUT'", PQ_JS)

    def test_report_feature_detection_hides_buttons(self):
        self.assertIn("$$('.pq-report-btn').forEach((b) => b.classList.toggle('hidden', !available));", PQ_JS)
        self.assertEqual(len(re.findall(r'class="pq-report-btn hidden"', QUALITY)), 3)
        self.assertIn("PQR.available ? '<button type=\"button\" data-act=\"set-report\">", PQ_JS)

    def test_preview_is_sandboxed(self):
        self.assertIn("frame.setAttribute('sandbox', '')", PQ_JS)
        self.assertNotIn("document.write", PQ_JS)

    def test_untrusted_text_is_escaped(self):
        # names, descriptions, tags and errors always pass through esc() or textContent
        # (confirm() and toast() take plain text, so they are skipped)
        html_lines = [line for line in PQ_JS.splitlines() if "confirm(" not in line and "toast(" not in line]
        for pattern in (r"\$\{mediaName\(f\)\}", r"\$\{m\.description\}", r"\$\{j\.error", r"\$\{t\}<"):
            hits = [line.strip()[:80] for line in html_lines if re.search(pattern, line)]
            self.assertEqual(hits, [], pattern)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Helpers(unittest.TestCase):
    def run_js(self, body):
        grab = lambda name: re.search(r"(function %s\(.*?\n\})" % name, PQ_JS, re.S).group(1)
        src = "\n".join(grab(n) for n in ("mediaStem", "mediaName", "pqParseTags", "pqPhase", "pqEta", "pqDur")) + "\n" + body
        out = subprocess.run(["node", "-e", src], capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_names_tags_phases(self):
        r = self.run_js("""console.log(JSON.stringify({
          a: mediaName({name: 'x/enc-720p.mp4', meta: {title: '  '}}), b: mediaName({name: 'enc.mp4', meta: {title: 'Ladder 720p'}}),
          c: mediaName({path: '/a/b/master.mov'}), d: pqParseTags(' ladder, x264,LADDER,, master '),
          e: [0, .2, .25, .39, .4, .44, .45, .99].map(pqPhase),
          f: pqEta({started: Date.now() / 1000 - 60, progress: .5}), g: Math.round(pqEta({started: Date.now() / 1000 - 600, progress: .25})),
          h: pqEta({started: Date.now() / 1000 - 600, progress: .04}), i: [30, 600, 5400].map(pqDur)}))""")
        self.assertEqual(r["a"], "enc-720p")
        self.assertEqual(r["b"], "Ladder 720p")
        self.assertEqual(r["c"], "master")
        self.assertEqual(r["d"], ["ladder", "x264", "master"])
        self.assertEqual(r["e"], ["Reading reference"] * 2 + ["Reading encode"] * 2 + ["Aligning"] * 2 + ["Scoring"] * 2)
        self.assertIsNone(r["f"])  # no ETA in the first 2 minutes
        self.assertAlmostEqual(r["g"], 1800, delta=3)
        self.assertIsNone(r["h"])  # nor below 5 %
        self.assertEqual(r["i"], ["less than a minute", "10 min", "1 h 30 min"])


class Styles(unittest.TestCase):
    def test_role_chips_use_tokens_only(self):
        for role in ("reference", "encode", "capture", "other", "none"):
            m = re.search(r"\.chip-role-%s[^{]*\{([^}]*)\}" % role, CSS)
            self.assertTrue(m, role)
            self.assertNotRegex(m.group(1), r"#[0-9a-fA-F]{3}", role)

    def test_chip_contrast_both_themes(self):
        light, dark, _ = contrast.blocks(CSS)
        dark = {**light, **dark}
        pairs = [("--blue", "--info-bg"), ("--green", "--good-bg"), ("--warn-ink", "--warn-bg"), ("--muted", "--chip-bg"),
                 ("--red", "--bad-bg"), ("--ink", "--tag-bg"), ("--ink", "--brand-soft"), ("--ink", "--sub-bg")]
        for fg, bg in pairs:
            for name, pal in (("light", light), ("dark", dark)):
                r = contrast.ratio(pal[fg], pal[bg])
                self.assertGreaterEqual(r, 4.4, f"{fg} on {bg} ({name}): {r:.2f}")

    def test_no_new_literal_colours_in_pq_rules(self):
        start = CSS.index("/* Picture quality (cycle 20 W2)")
        body = CSS[start:]
        literals = re.findall(r"^\s*(?:color|background|border(?:-[a-z]+)?):[^;]*#[0-9a-fA-F]{3,8}", body, re.M)
        # only the tooltip keeps its always-dark literal (shared with the old page)
        self.assertEqual(len(literals), 2, literals)


class Shots(unittest.TestCase):
    EXPECTED = ["01-empty", "02-library", "03-sets-running", "04-results-per-picture", "05-results-rate-quality",
                "06-results-distribution", "07-new-comparison", "08-set-failed-row", "09-report-dialog",
                "10-meta-dialog-extended", "11-mobile-375"]

    def test_light_and_dark_shots_committed(self):
        names = {p.name for p in SHOTS.glob("*.png")}
        for stem in self.EXPECTED:
            for scheme in ("light", "dark"):
                self.assertIn(f"{stem}-{scheme}.png", names)
        for p in SHOTS.glob("*.png"):
            self.assertTrue(p.read_bytes().startswith(b"\x89PNG"), p.name)


if __name__ == "__main__":
    unittest.main()
