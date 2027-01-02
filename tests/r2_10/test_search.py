"""2.10.0: one set of search cases for Python (tr101290.py) and for the page (ui/tr101290.js)."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from streamscope import tr101290

HERE = Path(__file__).parent


class SearchTest(unittest.TestCase):
    def test_python(self):
        for case in json.loads((HERE / "fixtures" / "search.json").read_text())["cases"]:
            for words, want in ((case["yes"], True), (case["no"], False)):
                for text in words:
                    with self.subTest(code=case["row"]["code"], text=text):
                        self.assertEqual(tr101290.matches(case["row"], text, case["channel"], case["messages"]), want)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_page(self):
        run = subprocess.run(["node", "--test", str(HERE / "search.test.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
