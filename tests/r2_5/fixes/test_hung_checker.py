"""A hung FFmpeg of the picture and sound checks is noticed by its missing progress report, started again and named as such."""
from __future__ import annotations

import sys
import time
import unittest

from streamscope import content_check as cc

INFO = {"signal": True, "tables": True, "programs": 1, "encrypted": False, "video": True, "audio": True, "signature": ((256, 27),)}
SILENT = "import time; time.sleep(60)"                                                    # reads nothing, says nothing
# reports once, then keeps reading without a word
QUIET = "import sys; print('frame=0\\nprogress=continue', flush=True)\nwhile sys.stdin.buffer.read1(65536): pass"
# keeps reporting but takes no data
DEAF = "import time\nwhile True:\n    print('frame=0\\nprogress=continue', flush=True); time.sleep(0.05)"


class HungCheckerTest(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000.0
        self.detector = None

    def tearDown(self):
        if self.detector:
            self.detector.close()

    def start(self, script):
        self.detector = cc.Detector(cc.worker_settings({"v": 1, "enabled": True}, "UTC"), clock=lambda: self.now,
                                    build=lambda video, silent: [sys.executable, "-c", script])
        self.detector.judge(INFO)
        self.wait(lambda: self.detector.run is not None)
        return self.detector.run

    def wait(self, condition):
        deadline = time.time() + 10
        while not condition():
            self.assertLess(time.time(), deadline, "condition did not become true")
            time.sleep(0.01)

    def second(self, data=b"\x47" + bytes(1315)):
        self.now += 1
        if data:
            self.detector.feed(data)
        self.detector.judge(INFO)
        return self.detector.state["reason"]

    def test_no_report_after_the_first_one_is_replaced_after_ten_seconds(self):
        run = self.start(QUIET)
        self.wait(lambda: run.answered)
        reasons = [self.second() for _ in range(int(cc.STALL_S) + 2)]
        self.assertFalse([r for r in reasons if "key frames" in r])
        self.assertIn(cc.NOT_ANSWERING, reasons)
        self.assertEqual(reasons[-1], cc.HUNG)
        self.assertLess(reasons.index(cc.HUNG), cc.STALL_S + 2)
        self.wait(lambda: self.detector.crashed_at is not None and self.detector.run is None)
        self.assertEqual(self.second(), cc.HUNG)                                   # until the new one has warmed up
        self.now += 10
        self.wait(lambda: self.detector.run is not None)

    def test_the_start_is_given_longer(self):
        run = self.start(SILENT)
        for _ in range(int(cc.START_STALL_S) - 1):
            self.assertNotEqual(self.second(), cc.HUNG)
        self.assertIsNone(run.process.poll())
        self.assertEqual([self.second() for _ in range(3)][-1], cc.HUNG)

    def test_data_that_is_not_taken(self):
        run = self.start(DEAF)
        self.wait(lambda: run.answered)
        self.second(bytes(1024 * 1024))                                             # more than a pipe holds: the write stays
        self.wait(lambda: run.writing_since is not None)
        reasons = []
        for _ in range(int(cc.STALL_S) + 2):
            reasons.append(self.second())
        self.assertIn(cc.HUNG, reasons)
        self.wait(lambda: run.process.poll() is not None)

    def test_without_data_it_is_left_alone(self):
        run = self.start(QUIET)
        self.wait(lambda: run.answered)
        self.second()
        for _ in range(60):
            self.assertNotEqual(self.second(None), cc.HUNG)
        self.assertIsNone(run.process.poll())


if __name__ == "__main__":
    unittest.main()
