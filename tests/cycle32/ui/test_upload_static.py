"""Cycle 32 WP1 (docs/cycle32-upload-ux.md section 8): markup, CSS and wiring of the one upload pattern. No browser, no node
needed except for the syntax check.

Run: PYTHONPATH=src python -m unittest discover -s tests/cycle32/ui -t .
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
JS = (STATIC / "app.js").read_text()
INDEX = (STATIC / "index.html").read_text()
CSS = (STATIC / "styles.css").read_text()


class Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, {k: (v if v is not None else "") for k, v in attrs}))


M = Markup()
M.feed(INDEX)
BY_ID = {a["id"]: (t, a) for t, a in M.tags if "id" in a}
FILE_INPUTS = [a for t, a in M.tags if t == "input" and a.get("type") == "file"]


class Inputs(unittest.TestCase):
    def test_script_parses(self):
        if shutil.which("node"):
            self.assertEqual(subprocess.run(["node", "--check", str(STATIC / "app.js")], capture_output=True).returncode, 0)

    def test_old_label_pattern_is_gone(self):
        self.assertNotIn('<label class="upload"', INDEX)
        self.assertNotIn('class="upload-progress"', INDEX)
        self.assertNotRegex(CSS, r"\.upload input\b")
        self.assertNotRegex(CSS, r"(?m)^\.upload\s*[,{]")
        self.assertNotIn("upload-progress", CSS)
        self.assertNotIn("#upload-progress", JS)

    def test_every_file_input_is_hidden_and_has_one_controlling_button(self):
        self.assertEqual(sorted(a["id"] for a in FILE_INPUTS),
                         ["import-file", "pq-upload-encodes", "pq-upload-inbox", "pq-upload-masters", "upload-file"])
        for a in FILE_INPUTS:
            self.assertIn("hidden", a, a["id"])
            self.assertEqual(a.get("tabindex"), "-1", a["id"])
            self.assertEqual(a.get("aria-hidden"), "true", a["id"])
            buttons = [x for t, x in M.tags if t == "button" and x.get("aria-controls") == a["id"]]
            self.assertEqual(len(buttons), 1, a["id"])

    def test_media_inputs_have_no_accept_but_the_import_keeps_it(self):
        for a in FILE_INPUTS:
            if a["id"] == "import-file":
                self.assertIn(".xls,.xlsx", a["accept"])
            else:
                self.assertNotIn("accept", a, a["id"])

    def test_no_bare_choose_file_label_or_preview_submit(self):
        dialog = INDEX[INDEX.index('<dialog id="import-dialog"'):INDEX.index("</dialog>", INDEX.index('<dialog id="import-dialog"'))]
        self.assertNotIn("Excel workbook<input", dialog)
        self.assertNotIn(">Preview<", dialog)
        self.assertNotIn('type="submit"', dialog)
        self.assertIn('id="import-choose"', dialog)
        self.assertIn("Choose another file", dialog)

    def test_buttons_are_real_buttons_with_text(self):
        for bid, text in (("ts-upload-btn", "Upload capture"), ("pq-upload-masters-btn", "Upload masters"),
                          ("pq-upload-encodes-btn", "Upload encodes"), ("import-inputs", "Import inputs…")):
            self.assertEqual(BY_ID[bid][0], "button", bid)
            seg = INDEX[INDEX.index(f'id="{bid}"'):]
            self.assertIn(text, seg[: seg.index("</button>")], bid)
        self.assertEqual(BY_ID["ts-upload-btn"][1].get("aria-describedby"), "ts-upload-help")
        self.assertIn("ts-upload-help", BY_ID)


class Regions(unittest.TestCase):
    def test_queue_has_no_aria_live_and_the_live_region_is_separate(self):
        queue = BY_ID["upload-queue"][1]
        self.assertNotIn("aria-live", queue)
        self.assertEqual(queue.get("aria-labelledby"), "upq-title")
        live = BY_ID["upload-live"][1]
        self.assertEqual(live.get("role"), "status")
        self.assertEqual(live.get("aria-live"), "polite")
        self.assertIn("sr-only", live["class"])
        self.assertEqual(BY_ID["toast"][1].get("role"), "status")

    def test_panel_header_and_hint(self):
        self.assertIn("Clear finished", INDEX)
        self.assertIn('aria-expanded="true" aria-controls="upq-list"', INDEX)
        self.assertEqual(BY_ID["upload-hint"][1].get("role"), "region")
        self.assertEqual(BY_ID["upload-hint"][1].get("tabindex"), "-1")
        for sym in ("i-upload", "i-pause", "i-play", "i-x", "i-retry"):
            self.assertIn(f'<symbol id="{sym}"', INDEX)

    def test_pq_header_and_menu(self):
        self.assertNotIn("Add files ▾", INDEX)
        self.assertIn("More ways to add ▾", INDEX)
        self.assertIn("Upload to the inbox (role from subfolder)…", INDEX)
        self.assertIn("Copy large files to the server…", INDEX)
        self.assertEqual(INDEX.count('role="menuitem"'), 2)
        self.assertNotIn("pq-copy-hint", INDEX + JS)
        zone = BY_ID["pq-drop"][1]
        self.assertEqual(zone.get("data-zone"), "pq")
        self.assertIn("Drop video files here to add them to the library", INDEX)
        self.assertIn("Tap Upload masters or Upload encodes to choose files", INDEX)

    def test_texts_of_section_4(self):
        for text in ("Drop to upload and analyze", "Drop the file on an upload area", "Drop one .xls or .xlsx file",
                     "Add ${n} file${n === 1 ? '' : 's'} as:", "Inbox: decide later", "Faster ways to copy large files",
                     "Choose file to resume", "Add details", "Compare against this master", "Show in library",
                     "Add to Picture quality library", "Not an MPEG-TS file.", "Master = the original; encode = the version you want to score.", "Hide uploads", "Show uploads", "Checking ${file.name}…"):
            self.assertIn(text, INDEX + JS, text)


class Css(unittest.TestCase):
    def test_responsive_and_input_type_rules(self):
        self.assertRegex(CSS, r"@media \(max-width: 480px\)")
        self.assertRegex(CSS, r"@media \(pointer: coarse\)[^@]*min-height: 44px")
        self.assertRegex(CSS, r"@media \(hover: none\)[^@]*\.upl-zone-tap")
        self.assertRegex(CSS, r"@media \(prefers-reduced-motion: reduce\)[^@]*transition: none")

    def test_classes_exist(self):
        for cls in (".upl-btn", ".btn-ico", ".upl-zone", ".upl-zone.is-over", ".upl-overlay", ".upq-head", ".upq-list", ".upl-chip",
                    ".upload-item-msg", ".upload-item-next", ".upl-hint", ".upl-help"):
            self.assertIn(cls, CSS, cls)

    def test_only_existing_tokens(self):
        tokens = set(re.findall(r"--[a-z0-9-]+", CSS[CSS.index(".btn-ico"):CSS.index(".analyzer {")]))
        defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", CSS))
        self.assertLessEqual(tokens - defined, set(), "undefined CSS variables")


class Wiring(unittest.TestCase):
    def test_blocks_and_functions(self):
        for needle in ("/* UploadKit:start", "/* UploadKit:end */", "/* UploadButton:start */", "/* UploadButton:end */",
                       "function UploadButton(", "function uploadDropZone(", "async function largeFileHint(", "async function uploadsRestore(",
                       "const UploadQueue =", "const renderUploadQueue = () => UploadQueue.sync();"):
            self.assertIn(needle, JS, needle)
        for old in ("function uploadCapture(", "function uploadCaptureLegacy(", "async function uploadCapture("):
            self.assertNotIn(old, JS)

    def test_instances(self):
        self.assertRegex(JS, r"UploadButton\(\$\('#ts-upload-btn'\), \$\('#upload-file'\)")
        self.assertIn("PQ.uploadMasters = UploadButton(", JS)
        self.assertIn("PQ.uploadEncodes = UploadButton(", JS)
        self.assertIn("PQ.uploadInbox = UploadButton(", JS)
        self.assertRegex(JS, r"ImportUpload = UploadButton\(\$\('#import-inputs'\), \$\('#import-file'\)")
        self.assertIn("expect: 'spreadsheet', multiple: false", JS)

    def test_tus_contract(self):
        self.assertIn("X-SI-Content-Check", JS)
        self.assertIn("X-SI-Targets", JS)
        self.assertIn("[404, 409, 410, 415].includes(r.status)", JS)
        self.assertIn("UploadKit.metaKey", JS)
        self.assertIn("/api/upload-servers", JS[JS.index("async function largeFileHint("):])

    def test_pending_names_use_the_old_key_format(self):
        self.assertIn("`si.tus.${f.name}.${f.size}.${f.lastModified}`", JS)

    def test_window_drop_guard(self):
        self.assertIn("for (const type of ['dragover', 'drop'])", JS)
        self.assertIn("[data-upl-zone]", JS)

    def test_zone_wiring(self):
        self.assertIn("uploadDropZone($('#pq-drop'), { onFiles: pqAskRole })", JS)
        self.assertIn("drop: $('#analysis')", JS)
        self.assertIn("drop: $('#import-dialog')", JS)


if __name__ == "__main__":
    unittest.main()
