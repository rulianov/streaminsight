"""2.8.0 package B: the alarm panel, alarm selection and the link loss texts. The page code runs with node."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class PanelScriptTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_panel(self):
        run = subprocess.run(["node", "--test", str(Path(__file__).with_name("panel.test.js"))],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_the_styles_override_the_old_panel(self):
        css = (ROOT / "src/streamscope/static/ui/timeline.css").read_text()
        for rule in (".tl-valuebar {", ".tl-scroll {", "overscroll-behavior: contain", "@media (max-width: 1099px)",
                     "@media (min-width: 1400px)", "minmax(0, 1fr) 330px"):
            self.assertIn(rule, css)
