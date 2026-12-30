"""Cycle 27 W2 UI (docs/design/cycle27-file-visibility.md section 4): offline checks of loadFiles, the delete button, the PQ TS
button and pqTransport. The option rendering is executed with node against stubbed globals.

Run: python3 -m pytest tests/cycle27/ui
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
JS = (STATIC / "app.js").read_text()
INDEX = (STATIC / "index.html").read_text()


def block(start: str, end: str) -> str:
    return JS[JS.index(start):JS.index(end)]


LOAD = block("const fileOptionLabel", "function updateCaptureDelete() {")
DELETE = block("function updateCaptureDelete() {", "function captureDownload")
REMOVE = JS[JS.index("$('#delete-capture').onclick"):][:1800]


class Static(unittest.TestCase):
    def test_script_parses(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        self.assertEqual(subprocess.run(["node", "--check", str(STATIC / "app.js")], capture_output=True).returncode, 0)

    def test_load_files_uses_the_library_with_a_legacy_fallback(self):
        self.assertIn("/api/library?kind=all", LOAD)
        self.assertIn("/api/files", LOAD)
        self.assertIn("kinds?.ts", LOAD)

    def test_delete_follows_delete_api(self):
        self.assertIn("file?.delete_api", DELETE)
        self.assertIn("file.delete_api || '/api/capture'", REMOVE)

    def test_pq_ts_button_is_always_rendered_with_a_reason(self):
        self.assertNotIn("${f.kinds?.ts ?", JS)
        self.assertEqual(JS.count("${pqTsButton("), 2)
        self.assertIn("whatever the file extension", JS)
        self.assertNotIn("pqIsTs", JS)
        self.assertNotIn("m2ts|mts", JS)
        self.assertNotIn("Available once the file is picked up from the inbox", JS)

    def test_transport_matches_by_exact_path_only(self):
        body = JS[JS.index("async function pqTransport"):][:900]
        self.assertIn("a.path === path", body)
        self.assertNotIn("split('/').pop() === name", body)

    def test_aria_label(self):
        self.assertIn('id="analyze-file" class="file-select" aria-label="File to analyze"', INDEX)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Behaviour(unittest.TestCase):
    def run_js(self, library, legacy_files=None):
        script = f"""
const PQ_ROLES = {{}}; const esc = (s) => String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;');
const mediaName = (f) => f.meta.title; const fmtBytes = (n) => n + 'B';
const state = {{files: []}};
const mk = (cls) => ({{classList: {{contains: (c) => cls.includes(c)}}, value: '', innerHTML: ''}});
const analyze = mk(['file-select']), insp = mk(['file-select', 'src-file']);
const $$ = () => [analyze, insp]; const toast = (m) => {{ throw new Error(m); }};
const calls = []; const updateCaptureDelete = () => {{}};
const lib = {json.dumps(library)};
const api = async (url) => {{ calls.push(url);
  if (url.startsWith('/api/library')) {{ if (lib === null) throw new Error('not found'); return {{files: lib}}; }}
  return {{files: {json.dumps(legacy_files or [])}}}; }};
{LOAD}
(async () => {{ await loadFiles(); console.log(JSON.stringify({{calls, analyze: analyze.innerHTML, insp: insp.innerHTML, n: state.files.length}})); }})();
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def row(self, name, root, ts, label=None, **extra):
        return {"path": f"/m/{root}/{name}", "name": name, "size": 1, "root": root, "root_label": label or root,
                "kinds": {"ts": ts, "pq": True}, "meta": {}, **extra}

    def test_select_shows_ts_rows_grouped_and_inspector_shows_all(self):
        rows = [self.row("a.ts", "captures", True, "Captures"), self.row("b.ts", "pq-outputs", True, "PQ outputs"),
                self.row("c.mxf", "pq-outputs", False, "PQ outputs")]
        out = self.run_js(rows)
        self.assertEqual(out["calls"], ["/api/library?kind=all"])
        self.assertIn('<optgroup label="PQ outputs">', out["analyze"])
        self.assertIn("b.ts", out["analyze"])
        self.assertNotIn("c.mxf", out["analyze"])
        for name in ("a.ts", "b.ts", "c.mxf"):
            self.assertIn(name, out["insp"])
        self.assertNotIn("optgroup", out["insp"])

    def test_old_backend_pq_ts_files_stay_hidden(self):
        out = self.run_js([self.row("a.ts", "captures", True), self.row("b.ts", "pq-outputs", False)])
        self.assertNotIn("b.ts", out["analyze"])

    def test_falls_back_to_api_files_when_library_is_404(self):
        legacy = [{"path": "/c/a.ts", "name": "a.ts", "size": 1, "root": "/c", "meta": {}, "deletable": True}]
        out = self.run_js(None, legacy)
        self.assertEqual(out["calls"], ["/api/library?kind=all", "/api/files"])
        self.assertIn("a.ts", out["analyze"])
        self.assertIn("a.ts", out["insp"])
        self.assertNotIn("optgroup", out["analyze"])


if __name__ == "__main__":
    unittest.main()
