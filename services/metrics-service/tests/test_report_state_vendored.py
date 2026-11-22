"""Cycle 22: the vendored per-second state module equals the monolith's src/streamscope/reporting/state.py statement by statement
(design 11.3 "vendored module hash check"). The original comes from MS_MONOLITH_REPORT_STATE, else ./src of the repository."""
from __future__ import annotations

import ast
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

from metrics_service import report_state

HERE = Path(__file__).resolve()
CANDIDATES = [os.environ.get("MS_MONOLITH_REPORT_STATE", ""), str(HERE.parents[3] / "src" / "streamscope" / "reporting" / "state.py")]
ORIGINAL = next((Path(p) for p in CANDIDATES if p and Path(p).is_file()), None)
VENDORED = Path(report_state.__file__)


def statements(path: Path) -> list[str]:
    body = ast.parse(path.read_text()).body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    return [ast.dump(node) for node in body]


@unittest.skipUnless(ORIGINAL, "the monolith state.py is not available")
class Vendored(unittest.TestCase):
    def test_every_statement_is_identical(self):
        self.assertEqual(statements(VENDORED), statements(ORIGINAL))

    def test_the_generator_reproduces_the_file(self):
        spec = importlib.util.spec_from_file_location("vendor_report_state", HERE.parents[1] / "tools" / "vendor_report_state.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            mod.TARGET = Path(d) / "out.py"
            import sys
            argv, sys.argv = sys.argv, ["x", str(ORIGINAL)]
            try:
                mod.main()
            finally:
                sys.argv = argv
            self.assertEqual(mod.TARGET.read_text(), VENDORED.read_text())

    def test_constants_the_reports_rely_on(self):
        self.assertEqual((report_state.GAP_S, report_state.BUCKET_S), (5.0, 900))
        self.assertEqual(report_state.STATES, ("up", "no_signal", "unknown"))


if __name__ == "__main__":
    unittest.main()
