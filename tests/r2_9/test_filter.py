"""2.9.0: the Alarms page filter, list and moment. The page code runs with node."""
import shutil
import subprocess
import unittest
from pathlib import Path


class FilterScriptTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_filter(self):
        run = subprocess.run(["node", "--test", str(Path(__file__).with_name("filter.test.js"))],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
