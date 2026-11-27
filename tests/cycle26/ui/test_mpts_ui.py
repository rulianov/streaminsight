"""Cycle 26 UI (docs/design/cycle26-pq-mpts.md section 7): offline checks of the PQ form markup and wiring for MPTS files
(service select, PID/audio selects, same-file encodes, labels in the job list). The behaviour was also driven in a real
browser against tests/cycle24/ui/run_local.py (see archive/cycles-0-25:docs/cycle26-implementation.md).

Run: python3 -m pytest tests/cycle26/ui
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
INDEX = (STATIC / "index.html").read_text()
JS = (STATIC / "app.js").read_text()
STEP1 = INDEX[INDEX.index('<fieldset class="pq-step" id="pq-step-1">'):INDEX.index('<fieldset class="pq-step" id="pq-step-2">')]


class Collect(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.hidden = {}, set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids[a["id"]] = tag
            if "hidden" in (a.get("class") or "").split():
                self.hidden.add(a["id"])


class Markup(unittest.TestCase):
    def test_step1_has_the_service_audio_and_pid_controls(self):
        parsed = Collect()
        parsed.feed(STEP1)
        for key in ("pq-ref-service", "pq-ref-service-wrap", "pq-ref-audio", "pq-ref-audio-wrap", "pq-ref-stream",
                    "pq-ref-stream-label", "pq-ref-adv-sum", "pq-ref-info", "pq-ref-scan"):
            self.assertIn(key, parsed.ids)
        # an SPTS reference looks exactly as before: service and audio controls start hidden
        self.assertEqual({"pq-ref-service-wrap", "pq-ref-audio-wrap"} & parsed.hidden,
                         {"pq-ref-service-wrap", "pq-ref-audio-wrap"})
        self.assertIn("Stream and scan", STEP1)

    def test_ids_stay_unique(self):
        ids = re.findall(r'\bid="([^"]+)"', INDEX)
        self.assertEqual(len(ids), len(set(ids)))


class Wiring(unittest.TestCase):
    def test_script_parses(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        self.assertEqual(subprocess.run(["node", "--check", str(STATIC / "app.js")], capture_output=True).returncode, 0)

    def test_request_bodies_carry_the_service_choice(self):
        body = JS[JS.index("function pqSideBody(item) {"):JS.index("function pqSnapshot(path) {")]
        for key in ("side.program", "side.video_pid", "side.audio_pid"):
            self.assertIn(key, body)
        # SPTS sides keep the old keys only
        self.assertIn("if (item.info?.mpts)", body)
        self.assertIn("path: item.path, stream: item.stream, scan: item.scan, meta: pqSnapshot(item.path)", body)

    def test_rerun_echoes_the_selection(self):
        rerun = JS[JS.index("async function pqRerun(job) {"):JS.index("function pqAppend(s) {")]
        for key in ("selection: x.selection", "program: x.selection.service_id", "video_pid: x.selection.video_pid"):
            self.assertIn(key, rerun)

    def test_names_show_the_service_everywhere(self):
        self.assertIn("const pqSelLabel = (side) =>", JS)
        self.assertRegex(JS, r"const pqSideName = \(side\) => \{[^}]*pqSelLabel\(side\)")
        self.assertIn("service ${sel.service_id}", JS)

    def test_reference_file_can_be_an_encode_of_an_mpts_reference(self):
        toggle = JS[JS.index("async function togglePqOutput(path, on) {"):JS.index("function pqAnotherService(key) {")]
        self.assertIn("PQ.refInfo?.mpts && PQ.refInfo.path === path", toggle)
        outputs = JS[JS.index("function renderPqOutputs() {"):JS.index("$('#pq-outputs').addEventListener")]
        self.assertIn("same file as the reference", outputs)
        self.assertIn("f.path !== refPath || sameFile", outputs)

    def test_submit_waits_for_a_service(self):
        steps = JS[JS.index("function pqUpdateSteps() {"):JS.index("async function pqSetReference(")]
        self.assertIn("choose which service of", steps)
        self.assertIn("Choose the service for", steps)
        self.assertIn("i.info && i.stream == null", steps)


if __name__ == "__main__":
    unittest.main()
