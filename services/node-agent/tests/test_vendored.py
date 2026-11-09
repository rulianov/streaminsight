"""AST identity of the vendored legacy readers with the monolith's src/streamscope (health.py, monitor.py)."""
from __future__ import annotations

import ast
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from node_agent import legacy_vendored

HERE = Path(__file__).resolve()
SRC = HERE.parents[3] / "src" / "streamscope"
HEALTH, MONITOR = SRC / "health.py", SRC / "monitor.py"
VENDORED = Path(legacy_vendored.__file__)


def functions(path: Path) -> dict[str, str]:
    return {n.name: ast.dump(n) for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)}


@unittest.skipUnless(HEALTH.is_file() and MONITOR.is_file(), "./src is not available")
class Vendored(unittest.TestCase):
    def test_every_vendored_function_is_identical(self):
        vendored, health, monitor = functions(VENDORED), functions(HEALTH), functions(MONITOR)
        self.assertEqual(sorted(vendored), ["_read", "kernel_counters", "network_interfaces"])
        for name in ("_read", "kernel_counters"):
            self.assertEqual(vendored[name], health[name], name)
        self.assertEqual(vendored["network_interfaces"], monitor["network_interfaces"])

    def test_the_generator_reproduces_the_file_byte_for_byte(self):
        spec = importlib.util.spec_from_file_location("vendor_legacy", HERE.parents[1] / "tools" / "vendor_legacy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            mod.TARGET = Path(d) / "out.py"
            argv, sys.argv = sys.argv, ["x", str(HEALTH), str(MONITOR)]
            try:
                mod.main()
            finally:
                sys.argv = argv
            self.assertEqual(mod.TARGET.read_text(), VENDORED.read_text())


if __name__ == "__main__":
    unittest.main()
