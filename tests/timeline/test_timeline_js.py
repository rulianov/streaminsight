"""The Timeline's pure logic (static/timeline.js), run with node; and how the file is served."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/streamscope/static"


class TimelineScriptTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_logic(self):
        run = subprocess.run(["node", "--test", str(ROOT / "tests/timeline/timeline_logic.test.js")],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_loaded_before_app_and_served_on_both_installs(self):
        page = (STATIC / "index.html").read_text()
        self.assertLess(page.index('src="/timeline.js"'), page.index('src="/app.js"'))
        self.assertIn("location = /timeline.js {", (ROOT / "services/web-ui/nginx.conf").read_text())
        self.assertIn("- /timeline.js\n", (ROOT / "deploy/web-ui/values.yaml").read_text())
