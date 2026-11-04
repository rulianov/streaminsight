"""The spawn wrapper: picklable by qualified name, installed over receiver._receiver_main, calls the baseline function unchanged."""
from __future__ import annotations

import pickle
import unittest
from unittest import mock

from streamscope import monitor, receiver

from probe_worker import child

from . import helpers  # noqa: F401


class SpawnWrapperTests(unittest.TestCase):
    def test_pickles_by_qualified_name(self):
        self.assertEqual((child.main.__module__, child.main.__qualname__), ("probe_worker.child", "main"))
        self.assertIs(pickle.loads(pickle.dumps(child.main)), child.main)

    def test_the_original_is_the_baseline_function(self):
        self.assertIsNotNone(child.ORIGINAL_MAIN)
        self.assertEqual((child.ORIGINAL_MAIN.__module__, child.ORIGINAL_MAIN.__name__), ("streamscope.receiver", "_receiver_main"))

    def test_install_rebinds_the_name_processworker_spawns(self):
        saved = receiver._receiver_main
        try:
            child.install()
            self.assertIs(receiver._receiver_main, child.main)
        finally:
            receiver._receiver_main = saved

    def test_main_applies_the_class_and_calls_the_original_with_the_same_arguments(self):
        calls = []
        saved = monitor.StreamWorker
        try:
            with mock.patch.object(child, "ORIGINAL_MAIN", lambda *a: calls.append(a)), \
                    mock.patch.dict("os.environ", {"PROBE_RING_BUFFER": "disk", "PROBE_RING_DIR": "/nonexistent-never-used"}):
                child.main({"id": "x"}, {"capture_dir": "/c"}, "control", "telemetry", 4)
            self.assertEqual(calls, [({"id": "x"}, {"capture_dir": "/c"}, "control", "telemetry", 4)])
            self.assertTrue(issubclass(monitor.StreamWorker, saved) and monitor.StreamWorker is not saved)
        finally:
            monitor.StreamWorker = saved

    def test_without_seams_the_baseline_class_is_untouched(self):
        saved = monitor.StreamWorker
        with mock.patch.object(child, "ORIGINAL_MAIN", lambda *a: None), mock.patch.dict("os.environ", {"PROBE_RING_BUFFER": "memory",
                                                                                                          "PROBE_BIND_GROUP_ADDRESS": "0"}):
            child.main({}, {}, None, None, None)
        self.assertIs(monitor.StreamWorker, saved)


if __name__ == "__main__":
    unittest.main()
