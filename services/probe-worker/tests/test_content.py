"""The content check settings of a probe pod (2.4.0)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from probe_worker.config import Settings


class ContentFileTests(unittest.TestCase):
    def test_absent_empty_and_given(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(spec_file=str(Path(directory) / "spec.json"))
            self.assertIsNone(settings.content_from_file())                 # an older source-controller: no checks, no state
            settings.content_file.write_text("")
            self.assertFalse(settings.content_from_file()["enabled"])
            settings.content_file.write_text(json.dumps({"v": 1, "enabled": True, "silent_s": 0, "tz": "Europe/Paris", "blocked": None}))
            got = settings.content_from_file()
            self.assertEqual((got["enabled"], got["silent_s"], got["black_s"], got["tz"], got["blocked"]),
                             (True, 0, 10, "Europe/Paris", None))
            settings.content_file.write_text("[1]")
            self.assertFalse(settings.content_from_file()["enabled"])


if __name__ == "__main__":
    unittest.main()
