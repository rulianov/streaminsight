"""brief_vendored.py is the generated copy of the "scte35 brief" block of the monolith's psi.py (tools/vendor_brief.py, cycle 23 W3).
The repository's ./src is the reference; inside a build context (no ./src next to the service) the check is skipped."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[1]
PSI = SERVICE.parents[1] / "src" / "streamscope" / "psi.py"
TOOL = SERVICE / "tools" / "vendor_brief.py"


@unittest.skipUnless(PSI.exists() and TOOL.exists() and "# ---- BEGIN scte35 brief" in (PSI.read_text() if PSI.exists() else ""),
                     "monolith psi.py with the brief block not found")
class Vendored(unittest.TestCase):
    def test_copy_equals_the_monolith_block(self):
        spec = importlib.util.spec_from_file_location("vendor_brief", TOOL)
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        current = (SERVICE / "src" / "scte35_service" / "brief_vendored.py").read_text()
        self.assertEqual(current, tool.render(PSI.read_text()), "run: python services/scte35-service/tools/vendor_brief.py")


if __name__ == "__main__":
    unittest.main()
