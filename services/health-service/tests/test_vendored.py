"""AST identity of the vendored rule code with the monolith's src/streamscope/health.py (design 4.2, gate G1 part 1). The same mechanical transform
(`self` -> `st`, two internal calls turned into function calls, `kernel_counters()` -> `kernel_counters(st)`) is applied to the ORIGINAL and the ASTs
are compared, so a changed threshold, message or branch fails here. The original comes from HS_BASELINE_HEALTH (the image), else ./src (read-only)."""
from __future__ import annotations

import ast
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

from health_service import rules_vendored

HERE = Path(__file__).resolve()
CANDIDATES = [os.environ.get("HS_BASELINE_HEALTH", ""), str(HERE.parents[3] / "src" / "streamscope" / "health.py")]
ORIGINAL = next((Path(p) for p in CANDIDATES if p and Path(p).is_file()), None)
VENDORED = Path(rules_vendored.__file__)


def load_tool():
    spec = importlib.util.spec_from_file_location("vendor_health", HERE.parents[1] / "tools" / "vendor_health.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipUnless(ORIGINAL, "the baseline health.py is not available")
class Vendored(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        self.text = ORIGINAL.read_text()
        self.tree = ast.parse(self.text)
        self.vendored = {n.name: n for n in ast.parse(VENDORED.read_text()).body if isinstance(n, ast.FunctionDef)}

    def test_ported_methods_are_identical_to_the_original_after_the_documented_transform(self):
        methods = self.tool.class_methods(self.tree)
        for name in ("_counter", "_threshold", "_detect"):
            with self.subTest(name):
                self.assertEqual(ast.dump(self.tool.ported(methods[name])), ast.dump(self.vendored[name]))

    def test_constants_are_byte_for_byte_the_originals(self):
        consts = self.tool.constants(self.text, self.tree)
        self.assertEqual(sorted(consts), ["DISK_FREE_PERCENT", "EVENT_INTERVAL_S", "THRESHOLDS"])
        vendored_text = VENDORED.read_text()
        for name, segment in consts.items():
            with self.subTest(name):
                self.assertIn(segment, vendored_text)

    def test_every_message_string_of_the_original_detector_is_in_the_vendored_file(self):
        methods = self.tool.class_methods(self.tree)
        strings = {n.value for m in ("_counter", "_threshold", "_detect") for n in ast.walk(methods[m]) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        vendored_strings = {n.value for n in ast.walk(ast.parse(VENDORED.read_text())) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        self.assertGreaterEqual(len(strings), 20)
        self.assertEqual(strings - vendored_strings, set())

    def test_no_self_is_left_in_the_code(self):
        """Guards a method or call that the transform missed."""
        tree = ast.parse(VENDORED.read_text())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {a.arg for n in ast.walk(tree) if isinstance(n, ast.arg) for a in [n]}
        self.assertNotIn("self", names)
        text = VENDORED.read_text()
        self.assertIn("st._event(", text)
        self.assertIn("_counter(st, ", text)

    def test_the_generator_reproduces_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.tool.TARGET = Path(d) / "out.py"
            argv, sys.argv = sys.argv, ["x", str(ORIGINAL)]
            try:
                self.tool.main()
            finally:
                sys.argv = argv
            self.assertEqual(ast.dump(ast.parse(self.tool.TARGET.read_text())), ast.dump(ast.parse(VENDORED.read_text())))


if __name__ == "__main__":
    unittest.main()
