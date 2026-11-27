"""Cycle 35 UI (static checks, node for the helpers): overlay warning banner, "Re-run without this area", excluded-area
chips with a remove button, outlines on the PQ frame viewer, theme tokens only.

Run: python3 -m pytest tests/cycle35/test_overlay_ui.py   (or python -m unittest tests.cycle35.test_overlay_ui)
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

NOTICE_JS = JS[JS.index("const pqRect ="):JS.index("async function pqOverlayAction")]
BODY_JS = JS[JS.index("function pqJobBody"):JS.index("function pqAppend")]
BLOCK = CSS[CSS.index("/* cycle 35: fixed overlay"):CSS.index(".pq-dot {")]


class Wiring(unittest.TestCase):
    def test_banner_text_and_buttons(self):
        self.assertIn("A fixed overlay was found in the output at x=${o.x}, y=${o.y}, ${o.w}×${o.h}", NOTICE_JS)
        self.assertIn("Re-run without this area", NOTICE_JS)
        self.assertIn("Show on frame", NOTICE_JS)
        self.assertIn('data-ovl="exclude"', NOTICE_JS)
        self.assertIn('role="group"', NOTICE_JS)

    def test_chips_with_remove(self):
        self.assertIn("Excluded: ${esc(pqRect(o))}", NOTICE_JS)
        self.assertIn('data-ovl="remove"', NOTICE_JS)
        self.assertRegex(NOTICE_JS, r'aria-label="Remove excluded area')

    def test_details_render_the_notice_and_wire_buttons(self):
        self.assertIn("${rows.map(pqOverlayNotice).join('')}<div class=\"table-wrap\"><table class=\"pq-summary\">", JS)
        self.assertIn("$$('#pq-details [data-ovl]').forEach((b) => (b.onclick = () => pqOverlayAction(b)));", JS)

    def test_untrusted_text_escaped(self):
        self.assertIn("name = esc(pqRowName(row))", NOTICE_JS)

    def test_rerun_keeps_settings_and_default_stays_as_delivered(self):
        for key in ("model: job.model", "max_duration_s: job.max_duration_s", "extended: !!job.extended",
                    "body.manual_offset_s", "body.allow_rate_conversion", "body.anchors", "body.exclude_regions"):
            self.assertIn(key, BODY_JS)
        self.assertIn("async function pqRerunExcluding(job, regions)", BODY_JS)
        # the first result is kept (no DELETE) and the new job is its own set
        self.assertNotIn("DELETE", BODY_JS[BODY_JS.index("async function pqRerunExcluding"):])
        # a failed-job re-run carries the job's own exclusion
        self.assertIn("function pqJobBody(job, exclude = job.exclude_regions)", BODY_JS)

    def test_viewer_outlines(self):
        self.assertIn("this.rects = [];", JS)
        self.assertIn("this.outlines(mode === 'sbs' ? W : cw, H, mode === 'sbs');", JS)
        self.assertIn("result.overlay_regions || []).map((o) => ({...o, kind: 'found'}))", JS)
        self.assertIn("this.stage.rectsWidth = result?.reference?.width || 0;", JS)

    def test_job_list_markers(self):
        self.assertIn("sm.overlay_regions", JS)
        self.assertIn("sm.excluded_regions", JS)


class Styles(unittest.TestCase):
    def test_tokens_only(self):
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", BLOCK), [])
        for token in ("--warn-bg", "--warn-border", "--warn-ink"):
            self.assertIn(token, BLOCK)

    def test_contrast_both_themes(self):
        light, dark, _ = contrast.blocks(CSS)
        dark = {**light, **dark}
        for fg, bg in (("--warn-ink", "--warn-bg"), ("--warn-ink2", "--warn-bg")):
            for name, pal in (("light", light), ("dark", dark)):
                ratio = contrast.ratio(pal[fg], pal[bg])
                self.assertGreaterEqual(ratio, 4.5, f"{fg} on {bg} ({name}): {ratio:.2f}")

    def test_wraps_on_narrow_screens(self):
        self.assertIn("flex-wrap: wrap", BLOCK)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Helpers(unittest.TestCase):
    STUB = """
const esc = (v) => String(v).replace(/[&<>"]/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const fmtNum = (n, d = 3) => Number(n).toFixed(d);
const pqSideName = (x) => x.name; const pqRowName = (row) => row.job.output.name;
const PqViewer = {outlines: true}; const calls = [];
const api = async (url, opts) => { calls.push({url, opts}); return {}; };
"""

    def run_js(self, body):
        src = self.STUB + NOTICE_JS + BODY_JS + "\n" + body
        return json.loads(subprocess.run(["node", "-e", src], capture_output=True, text=True, check=True).stdout)

    JOB = ("{id: 'j1', reference: {path: '/r.ts', stream: 0, scan: 'auto', name: 'ref'}, output: {path: '/o.ts', stream: 0, scan: 'auto', name: 'enc'},"
           " model: 'hd', max_duration_s: 60, extended: true, manual_offset_s: 1.5, anchors: [], batch: 'b1', batch_name: 'Set'}")

    def test_notice_html(self):
        out = self.run_js("""
const row = {id: 'j1', job: %s, r: {overlay_regions: [{x: 720, y: 920, w: 480, h: 68, coverage_pct: 100, share_of_error: .98}],
  excluded_regions: [{x: 1, y: 2, w: 30, h: 40}]}};
console.log(JSON.stringify(pqOverlayNotice(row)));""" % self.JOB)
        for text in ("A fixed overlay was found in the output at x=720, y=920, 480×68", "Re-run without this area",
                     "Excluded: 1,2,30×40", "98 % of the picture error", 'data-job="j1"'):
            self.assertIn(text, out)
        self.assertNotIn('data-ovl="exclude" data-i="0" disabled', out)

    def test_no_notice_without_regions(self):
        self.assertEqual(self.run_js("console.log(JSON.stringify(pqOverlayNotice({id: 'a', job: %s, r: {}})));" % self.JOB), "")

    def test_exclude_button_disabled_at_four(self):
        out = self.run_js("""
const four = [1, 2, 3, 4].map((x) => ({x, y: 0, w: 10, h: 10}));
console.log(JSON.stringify(pqOverlayNotice({id: 'a', job: %s, r: {overlay_regions: [{x: 9, y: 9, w: 10, h: 10, coverage_pct: 99, share_of_error: .9}], excluded_regions: four}})));""" % self.JOB)
        self.assertIn('data-ovl="exclude" data-i="0" disabled', out)

    def test_name_is_escaped(self):
        out = self.run_js("""
const job = %s; job.output.name = '<img src=x onerror=1>';
console.log(JSON.stringify(pqOverlayNotice({id: 'a', job, r: {overlay_regions: [{x: 1, y: 2, w: 10, h: 10, coverage_pct: 99, share_of_error: .9}]}})));""" % self.JOB)
        self.assertNotIn("<img", out)

    def test_rerun_body_adds_region_and_keeps_settings(self):
        r = self.run_js("""
(async () => {
  await pqRerunExcluding(%s, [{x: 718, y: 918, w: 484, h: 72, share_of_error: .9, junk: 1}]);
  console.log(JSON.stringify(JSON.parse(calls[0].opts.body)));
})();""" % self.JOB)
        self.assertEqual(r["exclude_regions"], [{"x": 718, "y": 918, "w": 484, "h": 72}])
        self.assertEqual((r["model"], r["max_duration_s"], r["extended"], r["manual_offset_s"]), ("hd", 60, True, 1.5))
        self.assertNotIn("batch", r)             # a set of its own: results with and without the area are not mixed
        self.assertIn("without 718,918,484×72", r["batch_name"])

    def test_dropping_the_last_region_runs_without_the_field(self):
        r = self.run_js("""
(async () => { await pqRerunExcluding(%s, []); console.log(JSON.stringify(JSON.parse(calls[0].opts.body))); })();""" % self.JOB)
        self.assertNotIn("exclude_regions", r)
        self.assertIn("whole picture", r["batch_name"])

    def test_plain_rerun_keeps_job_exclusion(self):
        r = self.run_js("""
(async () => {
  await pqRerun({...%s, exclude_regions: [{x: 5, y: 6, w: 20, h: 20}]});
  console.log(JSON.stringify([JSON.parse(calls[0].opts.body), calls[1].opts.method]));
})();""" % self.JOB)
        self.assertEqual(r[0]["exclude_regions"], [{"x": 5, "y": 6, "w": 20, "h": 20}])
        self.assertEqual(r[0]["batch"], "b1")
        self.assertEqual(r[1], "DELETE")


if __name__ == "__main__":
    unittest.main()
