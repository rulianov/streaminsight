"""Cycle 37: the proxy ffmpeg runner must not deadlock on a full stderr pipe and must stop a process that prints nothing."""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from streamscope import media  # noqa: E402

PY = sys.executable
OK = lambda: (True, "")  # noqa: E731


class RunProgress(unittest.TestCase):
    def test_flooded_stderr_does_not_block(self):
        # 400 KB on stderr (the pipe holds 64 KB), then two progress lines: the old reader hung here forever
        script = ("import sys\nfor i in range(4000): sys.stderr.write('x'*100+'\\n')\n"
                  "sys.stderr.write('last warning\\n')\nprint('out_time_us=2000000', flush=True)\nprint('out_time_us=4000000', flush=True)")
        seen = []
        start = time.monotonic()
        code, last, stalled = media.run_progress([PY, "-c", script], seen.append, OK, stall_s=30)
        self.assertLess(time.monotonic() - start, 20)
        self.assertEqual((code, last, stalled), (0, "last warning", False))
        self.assertEqual(seen, [2.0, 4.0])

    def test_silent_process_is_stopped(self):
        start = time.monotonic()
        code, _, stalled = media.run_progress([PY, "-c", "import time; time.sleep(60)"], lambda s: None, OK, stall_s=1.0)
        self.assertTrue(stalled)
        self.assertNotEqual(code, 0)
        self.assertLess(time.monotonic() - start, 15)

    def test_failure_reports_last_stderr_line(self):
        code, last, stalled = media.run_progress([PY, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"], lambda s: None, OK, stall_s=30)
        self.assertEqual((code, last, stalled), (3, "boom", False))

    def test_callback_can_stop_the_run(self):
        script = "import time\nfor i in range(100):\n print('out_time_us=%d' % (i*1000000), flush=True); time.sleep(0.2)"
        orig = time.monotonic
        calls = []

        def every():
            calls.append(1)
            return False, "disk full"
        # the 5 s check interval is real time: shorten it by faking the clock only inside the runner
        t0 = orig()
        media.time = type("T", (), {"monotonic": staticmethod(lambda: orig() + (100 if time.monotonic() - t0 > 0.5 else 0)), "time": time.time, "sleep": time.sleep})
        try:
            code, why, stalled = media.run_progress([PY, "-c", script], lambda s: None, every, stall_s=1000)
        finally:
            media.time = time
        self.assertIsNone(code)
        self.assertEqual(why, "disk full")


if __name__ == "__main__":
    unittest.main()
