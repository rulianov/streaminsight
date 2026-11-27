"""Cycle 21 W4 (docs/design/cycle21-alignment-viewer-inspector.md 3.1, 3.3): the PQ frame viewer, plus the cycle 20 integration
fixes found against the real W6/W9 backends. Offline: markup, wiring, styles, viewer helpers in node, the W6 section
contract, the inbox in the frame API roots, and the committed browser shots.

Run: python3 -m pytest tests/cycle21/ui
Live checks: tests/cycle21/ui/run_local.py (real monolith, real ffmpeg/libvmaf jobs, no stubs), tests/cycle20/ui/make_media.sh,
tests/cycle21/ui/make_glitch.sh, tests/cycle20/ui/shoot.mjs (shots in tests/cycle21/ui/shots)."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import types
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
sys.path.insert(0, str(ROOT / "src"))
import contrast  # noqa: E402

VIEWER = INDEX[INDEX.index('<div id="pq-viewer"'):INDEX.index('<div id="pq-details">')]
VIEWER_JS = JS[JS.index("const PQV_LOW"):JS.index("FrameSource.inUse =")]
PQ_JS = JS[JS.index("/* ------------------------------------------------------------ picture quality"):
           JS.index("/* ------------------------------------------------------------ Admin (cycle 18)")]


class Controls(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.controls, self.ids = [], [], []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.append(a["id"])
        if tag in ("input", "select", "textarea", "button"):
            named = bool(a.get("aria-label") or a.get("title")) or "label" in self.stack or tag == "button"
            self.controls.append((a.get("id") or a.get("data-mode") or tag, named))
        if tag not in ("input", "br", "img", "meta", "link", "hr", "option"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag):]


class Markup(unittest.TestCase):
    def test_viewer_after_legend_before_details(self):
        self.assertRegex(INDEX, r'<div class="legend" id="pq-legend"></div>\s*<div id="pq-viewer" class="pq-viewer" role="region"')

    def test_stage_parts_for_framestage(self):
        for needle in ('class="stage-box pqv-stage"', 'class="stage-wrap"', 'class="frame-canvas"', 'class="stage-msg"',
                       'data-side="a"', 'data-side="b"'):
            self.assertIn(needle, VIEWER)

    def test_modes_match_inspector_numbering(self):
        modes = re.findall(r'data-mode="(\w+)"[^>]*title="[^"]*\((\d)\)"', VIEWER)
        self.assertEqual([m for m, _ in modes], ["a", "b", "sbs", "split", "overlay", "diff", "butterfly"])
        self.assertEqual([int(k) for _, k in modes], list(range(1, 8)))
        inspector = re.findall(r'data-mode="(\w+)" [^>]*title="[^"]*\((\d)\)"', INDEX[INDEX.index('id="mode-bar"'):])[:7]
        self.assertEqual(modes, inspector)

    def test_controls_named_and_ids_unique(self):
        p = Controls()
        p.feed(VIEWER)
        self.assertEqual([c for c, ok in p.controls if not ok], [])
        all_ids = Controls()
        all_ids.feed(INDEX)
        self.assertEqual(sorted({i for i in all_ids.ids if all_ids.ids.count(i) > 1}), [])

    def test_chart_is_focusable_and_explains_click(self):
        self.assertRegex(INDEX, r'<canvas id="pq-chart" height="300" role="img" tabindex="0" aria-label="[^"]*click a point')

    def test_keys_documented(self):
        for key in ("←", "→", "Home", "End", "[", "]", "1</kbd>–<kbd>7", "F</kbd>"):
            self.assertIn(key, VIEWER)


class Wiring(unittest.TestCase):
    def test_hooks_and_sync(self):
        self.assertIn("PQ.hooks.draw.push((x, plot) => PqViewer.draw(x, plot));", JS)
        self.assertIn("PQ.hooks.click.push((hit) => PqViewer.click(hit));", JS)
        self.assertRegex(PQ_JS, r"PqViewer\.sync\(\);\s*pqShowView\(PQ\.view\);")
        self.assertIn("new FrameStage($('#pq-viewer .pqv-stage')", VIEWER_JS)

    def test_frames_by_number_field_and_original_size(self):
        # pictures by picture number found from pts_time, with the scored field; deint off (the field picture is the
        # PQ bwdif send_field output), no thumbnail width (original resolution)
        self.assertIn("f[`${key}_field`]", VIEWER_JS)
        self.assertIn("deint: `deint=off&parity=${info.parity || 'auto'}`", VIEWER_JS)
        self.assertNotIn("&w=", VIEWER_JS)
        self.assertIn("approximate (comparison made before v1.1)", VIEWER_JS)

    def test_open_in_inspector_sets_offset(self):
        self.assertIn("Insp.offsets.b = pair.b.n - pair.a.n;", VIEWER_JS)
        self.assertIn("await Insp.go(pair.a.n);", VIEWER_JS)

    def test_keyboard_ignores_form_fields(self):
        self.assertIn("ev.target.closest('input,select,textarea')", VIEWER_JS)
        self.assertIn("$('#pq-chart').addEventListener('keydown', (ev) => PqViewer.key(ev));", JS)

    def test_displayed_bitmaps_are_never_evicted(self):
        self.assertIn("FrameSource.inUse = () => [Insp.images.a, Insp.images.b, PqViewer.images.a, PqViewer.images.b]", JS)

    def test_untrusted_names_escaped(self):
        self.assertIn("${esc(pqRowName(row))}", VIEWER_JS)
        self.assertIn("el.textContent =", VIEWER_JS)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Helpers(unittest.TestCase):
    STUB = """
const el = () => ({style: {}, classList: {toggle() {}, add() {}, remove() {}}, querySelector: () => el(), addEventListener() {},
  getBoundingClientRect: () => ({top: 0}), set innerHTML(v) {}, set textContent(v) {}, setAttribute() {}, focus() {}});
const $ = () => el(), $$ = () => [];
class FrameStage { constructor() { this.mode = 'sbs'; this.zoom = 'fit'; this.msg = el(); } message() {} draw() { return false; } badge() { return el(); } setMode(m) { this.mode = m; } fit() {} }
const PQ = {rows: [], metric: 'vmaf', hooks: {draw: [], click: []}};
const PQ_METRICS = {vmaf: ['VMAF', 2], psnr_y: ['PSNR-Y (dB)', 2]};
const esc = (v) => String(v), fmtNum = (n, d = 3) => Number(n).toFixed(d), fmtSec = (s) => String(s);
const api = async () => ({}); const drawPqChart = () => {}; const pqRowName = () => 'x';
"""

    def run_js(self, body):
        src = self.STUB + VIEWER_JS + "\n" + body
        out = subprocess.run(["node", "-e", src], capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_picture_at_time(self):
        r = self.run_js("""
const index = {pts: [], t: []};
for (let k = 0; k < 100; k++) { index.pts.push(900000 + k * 3600); index.t.push(k * 0.04); }   // 25 fps from 10 s
for (let k = 0; k < 50; k++) { index.pts.push(900000 + k * 3600); index.t.push(4 + k * 0.04); } // PTS reset
console.log(JSON.stringify({a: PqViewer.pictureAt(index, 10.0), b: PqViewer.pictureAt(index, 10.04 * 1 + 0.015),
  c: PqViewer.pictureAt(index, 10.4, 4.4), d: PqViewer.pictureAt(index, 10.4, 0.4), e: PqViewer.pictureAt(index, 99)}));""")
        self.assertEqual(r["a"], 0)
        self.assertEqual(r["b"], 1)
        self.assertEqual(r["c"], 110)  # after the reset, chosen by the timeline hint
        self.assertEqual(r["d"], 10)
        self.assertIsNone(r["e"])

    def test_worst_are_lowest_and_one_second_apart(self):
        r = self.run_js("""
const t = [], vmaf = [];
for (let k = 0; k < 500; k++) { t.push(k * 0.04); vmaf.push(90 + (k % 7)); }
vmaf[100] = 20; vmaf[101] = 21; vmaf[110] = 25; vmaf[300] = 30; vmaf[450] = null;
const row = {id: 'j', r: {frames: {t, vmaf}}};
console.log(JSON.stringify({w: PqViewer.computeWorst(row, 'vmaf'), none: PqViewer.computeWorst(row, 'ssim')}));""")
        self.assertEqual(r["w"][:2], [100, 300])
        self.assertEqual(len(r["w"]), 12)
        self.assertNotIn(101, r["w"])
        self.assertNotIn(110, r["w"])
        self.assertNotIn(450, r["w"])
        self.assertEqual(r["none"], [])

    def test_low_confidence_runs(self):
        r = self.run_js("""
const t = [0, 1, 2, 3, 4, 5, 6], similarity = [0.99, 0.5, 0.6, 0.95, null, 0.7, 0.79];
console.log(JSON.stringify(PqViewer.lowRuns({r: {frames: {t, similarity}}})));""")
        self.assertEqual(r, [[1, 2], [5, 6]])


class ReportIntegration(unittest.TestCase):
    """The report dialog must send only option keys the W6 validator accepts (pq_report.SECTIONS)."""

    def test_metric_option_only_where_the_server_has_one(self):
        from streamscope import pq_report
        with_metric = sorted(t for t, (_, d) in pq_report.SECTIONS.items() if "metric" in d)
        m = re.search(r"if \(\[([^\]]*)\]\.includes\(type\) && !metrics\.includes\(base\.metric\)\)", PQ_JS)
        self.assertTrue(m)
        self.assertEqual(sorted(re.findall(r"'(\w+)'", m.group(1))), with_metric)
        self.assertNotIn("metric", pq_report.SECTIONS["summary_table"][1])

    def test_client_defaults_are_server_options(self):
        from streamscope import pq_report
        block = PQ_JS[PQ_JS.index("const PQR_SECTIONS = ["):PQ_JS.index("const PQR_FORMATS")]
        for type_, options in re.findall(r"\['(\w+)', '[^']*', \{([^}]*)\}\]", block):
            keys = set(re.findall(r"(\w+):", options))
            self.assertLessEqual(keys, set(pq_report.SECTIONS[type_][1]), type_)

    def test_pin_preview_fallback_and_files(self):
        self.assertIn("JSON.stringify({pinned})", PQ_JS)
        self.assertIn("method: 'PUT'", PQ_JS)
        self.assertIn("if (!win) return pqReportPreviewInPage(text);", PQ_JS)
        self.assertIn("iframe sandbox=\"\"", PQ_JS)
        self.assertIn("r.files?.length ? r.files.map((f) => f.format)", PQ_JS)
        self.assertIn("PQR.caps.pdf_reason", PQ_JS)


class InboxFrames(unittest.TestCase):
    """Comparisons may use PQ inbox files (cycle 20 W9); the frame API must read them for the viewer."""

    def test_resolve_media_accepts_inbox_but_not_cache_or_other_types(self):
        from streamscope.monitor import MonitorManager
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for sub in ("pq/inbox/encodes", "pq/outputs", "media", "cache"):
                (root / sub).mkdir(parents=True)
            clip = root / "pq/inbox/encodes/a.mp4"
            clip.write_bytes(b"x")
            (root / "pq/inbox/encodes/notes.txt").write_text("x")
            fake = types.SimpleNamespace(media_roots=[root / "media"], cache_dir=root / "cache",
                                         settings={"database": str(root / "db.sqlite")})
            self.assertEqual(MonitorManager.resolve_media(fake, clip), clip.resolve())
            with self.assertRaises(ValueError):
                MonitorManager.resolve_media(fake, root / "pq/inbox/encodes/notes.txt")
            with self.assertRaises(ValueError):
                MonitorManager.resolve_media(fake, root / "db.sqlite")


class Styles(unittest.TestCase):
    BLOCK = CSS[CSS.index("/* PQ reports band: pin toggle"):]

    def test_variables_only(self):
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", self.BLOCK), [])

    def test_contrast_both_themes(self):
        light, dark, _ = contrast.blocks(CSS)
        dark = {**light, **dark}
        for fg, bg in (("--ink", "--panel"), ("--red", "--panel"), ("--on-brand", "--brand"), ("--muted", "--sub-bg"),
                       ("--ink", "--sub-bg"), ("--ink", "--brand-soft"), ("--warn-ink", "--sub-bg")):
            for name, pal in (("light", light), ("dark", dark)):
                ratio = contrast.ratio(pal[fg], pal[bg])
                self.assertGreaterEqual(ratio, 4.5, f"{fg} on {bg} ({name}): {ratio:.2f}")

    def test_narrow_screens(self):
        self.assertIn("@media (max-width: 600px)", self.BLOCK)
        self.assertIn("flex-wrap: wrap", self.BLOCK)


class Shots(unittest.TestCase):
    EXPECTED = ["pq-viewer-sbs", "pq-viewer-split", "pq-viewer-diff", "pq-worst-chips", "pq-low-confidence-band",
                "pq-viewer-1920", "pq-viewer-375", "insp-from-pq", "pq-reports-band"]

    def test_shots_present_both_themes(self):
        missing = [f"{n}-{t}.png" for n in self.EXPECTED for t in ("light", "dark") if not (SHOTS / f"{n}-{t}.png").is_file()]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
