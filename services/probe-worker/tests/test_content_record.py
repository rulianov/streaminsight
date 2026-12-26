"""The CONTENT_CHANGED record of a probe (2.4.0): the saved expected content comes from a file, the record goes out once per change."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from probe_worker.app import Runtime
from probe_worker.config import Settings
from probe_worker.store import ProbeStore

from .helpers import ident


class Bus:
    drops = 0

    def __init__(self) -> None:
        self.sent: list[dict] = []

    def publish_nowait(self, lane, subject, payload, headers) -> None:
        self.sent.append(json.loads(payload)["data"])


def info(width):
    return {"programs": [{"number": 1, "video": [{"pid": 256, "codec": "H.264", "width": width, "height": 720}], "audio": [],
                          "captions": False, "scte35": False}]}


class ContentRecordTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(spec_file=str(Path(directory.name) / "spec.json"))
        self.width = 1280
        self.rt = Runtime.__new__(Runtime)
        self.rt.cfg = SimpleNamespace(settings=self.settings, source_id="la")
        self.rt.ident = ident()
        self.rt.bus = Bus()
        self.rt.store = ProbeStore(self.rt.bus, self.rt.ident)
        self.rt.clock = lambda: 100.0
        self.rt.worker = SimpleNamespace(state=lambda: {"status": "running", "service_info": info(self.width)})
        self.rt._content_keys, self.rt._compared_at = {}, 0.0

    def check(self, times=1):
        for _ in range(times):
            self.rt._compared_at = float("-inf")
            self.rt._check_expected_content()
        return [(a["code"], a["priority"]) for a in self.rt.bus.sent]

    def test_one_record_per_change(self):
        self.assertEqual(self.check(3), [])                                            # no projection
        self.settings.expected_file.write_text("")
        self.assertEqual(self.check(3), [])                                            # nothing saved
        self.settings.expected_file.write_text(json.dumps({"v": 1, **info(1920)}))
        self.assertEqual(self.check(), [])                                             # seen once
        self.assertEqual(self.check(4), [("CONTENT_CHANGED", 2)])
        self.settings.expected_file.write_text(json.dumps({"v": 1, **info(1280)}))     # the current state accepted
        self.assertEqual(self.check(2), [("CONTENT_CHANGED", 2)])
        self.width = 1920
        self.assertEqual(len(self.check(2)), 2)

    def test_a_stand_by_probe_does_not_repeat_it_when_it_takes_over(self):
        self.settings.expected_file.write_text(json.dumps({"v": 1, **info(1920)}))
        self.rt.ident.active = False
        self.assertEqual(self.check(3), [])
        self.rt.ident.active = True
        self.assertEqual(self.check(3), [])


if __name__ == "__main__":
    unittest.main()
