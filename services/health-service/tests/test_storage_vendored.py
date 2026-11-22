"""Cycle 19: the vendored modules are byte-for-byte the monolith's (tools/vendor_storage.py). The originals come from HS_BASELINE_DIR (a
src/streamscope directory, e.g. the image's baseline) when it has them, else ./src (read-only reference); skipped when neither has them (an image built
from a baseline older than cycle 19)."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

from health_service import diskusage_vendored, telemetry_vendored

HERE = Path(__file__).resolve()
CANDIDATES = [os.environ.get("HS_BASELINE_DIR", ""), str(HERE.parents[3] / "src" / "streamscope")]
SOURCE = next((Path(p) for p in CANDIDATES if p and (Path(p) / "diskusage.py").is_file()), None)


def load_tool():
    spec = importlib.util.spec_from_file_location("vendor_storage", HERE.parents[1] / "tools" / "vendor_storage.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipUnless(SOURCE, "the monolith's diskusage.py is not available")
class Vendored(unittest.TestCase):
    def test_diskusage_is_byte_identical(self):
        self.assertEqual(Path(diskusage_vendored.__file__).read_bytes(), (SOURCE / "diskusage.py").read_bytes())

    def test_tracker_class_block_is_byte_identical(self):
        tool = load_tool()
        block = tool.class_block((SOURCE / "health.py").read_text())
        self.assertIn(block, Path(telemetry_vendored.__file__).read_text())
        self.assertTrue(block.startswith("class TelemetryLossTracker:"))

    def test_the_generator_reproduces_both_files(self):
        tool = load_tool()
        with tempfile.TemporaryDirectory() as d:
            tool.DISKUSAGE, tool.TELEMETRY = Path(d) / "a.py", Path(d) / "b.py"
            import sys
            argv, sys.argv = sys.argv, ["x", str(SOURCE)]
            try:
                tool.main()
            finally:
                sys.argv = argv
            self.assertEqual(tool.DISKUSAGE.read_bytes(), Path(diskusage_vendored.__file__).read_bytes())
            self.assertEqual(tool.TELEMETRY.read_text(), Path(telemetry_vendored.__file__).read_text())

    def test_vendored_modules_import_nothing_from_the_monolith(self):
        for mod in (diskusage_vendored, telemetry_vendored):
            text = Path(mod.__file__).read_text()
            self.assertNotIn("streamscope", text.replace("src/streamscope", ""))


if __name__ == "__main__":
    unittest.main()
