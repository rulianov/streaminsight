"""AST identity of the vendored pure parts with the monolith's src/streamscope/notify.py (design 0, "Code reuse"). Byte-equal payloads depend on it.
The original comes from NT_BASELINE_NOTIFY (the image), else ./src of the repository (read-only reference)."""
from __future__ import annotations

import ast
import os
import unittest
from pathlib import Path

from notification_service import notify_vendored

HERE = Path(__file__).resolve()
CANDIDATES = [os.environ.get("NT_BASELINE_NOTIFY", ""), str(HERE.parents[3] / "src" / "streamscope" / "notify.py")]
ORIGINAL = next((Path(p) for p in CANDIDATES if p and Path(p).is_file()), None)
VENDORED = Path(notify_vendored.__file__)
EXCLUDED = {"_agent", "set_agent_version", "AGENT_VERSION"}                 # the one deliberate difference (User-Agent version is config)


def definitions(path: Path) -> dict[str, str]:
    out = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            out[node.name] = ast.dump(node)
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            out[node.targets[0].id] = ast.dump(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            out[node.target.id] = ast.dump(node)
    return out


@unittest.skipUnless(ORIGINAL, "the baseline notify.py is not available")
class Vendored(unittest.TestCase):
    def test_every_vendored_definition_is_identical(self):
        original, vendored = definitions(ORIGINAL), definitions(VENDORED)
        checked = [name for name in vendored if name not in EXCLUDED]
        self.assertGreaterEqual(len(checked), 35)
        for name in checked:
            with self.subTest(name):
                self.assertIn(name, original)
                self.assertEqual(original[name], vendored[name])

    def test_nothing_that_matters_is_missing(self):
        vendored = definitions(VENDORED)
        for name in ("render", "normalise", "normalise_channel", "public_channel", "instance", "http_request", "_when", "_duration", "_short", "_hint",
                     "ALARMS", "HEALTH", "STYLE", "ORDER", "DEFAULTS", "TELEGRAM_TOKEN", "STARTUP_GRACE_S", "SIGNAL_LOSS_S", "RESTORE_AFTER_S", "DeliveryError"):
            self.assertIn(name, vendored)

    def test_the_generator_reproduces_the_file(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("vendor_notify", HERE.parents[1] / "tools" / "vendor_notify.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            mod.TARGET = Path(d) / "out.py"
            self.assertEqual(mod.main.__module__, "vendor_notify")
            import sys
            argv, sys.argv = sys.argv, ["x", str(ORIGINAL)]
            try:
                mod.main()
            finally:
                sys.argv = argv
            self.assertEqual(mod.TARGET.read_text(), VENDORED.read_text())

    def test_user_agent_is_a_config_value(self):
        notify_vendored.set_agent_version("9.9.9")
        try:
            self.assertEqual(notify_vendored._agent(), "StreamInsight/9.9.9")
        finally:
            notify_vendored.set_agent_version("0.14.0")


if __name__ == "__main__":
    unittest.main()
