"""Cycle 14 (1.2.0): the gated file:// loopback test input. Default behaviour (env unset) is a ConfigError; with the gate and a pacer the receiver is handed udp://127.0.0.1:<port>."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

from probe_worker import testinput
from probe_worker.config import ConfigError, Settings, load
from probe_worker.testinput import PacerSupervisor, TestInput, TestInputError, parse

from . import helpers  # noqa: F401
from .test_config import Dir, spec

URL = "file:///opt/si-loadgen/ts/20.ts?realtime=1&mbps=20"


def present(_path: str) -> bool:
    return True


class Parse(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(Settings.from_env({}).test_inputs)
        with self.assertRaises(TestInputError) as ctx:
            parse(URL, False, "/p", exists=present)
        self.assertIn("PROBE_TEST_INPUTS", str(ctx.exception))

    def test_ok(self):
        ti = parse(URL, True, "/opt/si-loadgen/bin/si-pace", port=40000, exists=present)
        self.assertEqual((ti.path, ti.mbps, ti.port, ti.receiver_url), ("/opt/si-loadgen/ts/20.ts", 20.0, 40000, "udp://127.0.0.1:40000"))
        self.assertEqual(ti.command(), ["/opt/si-loadgen/bin/si-pace", "--file", "/opt/si-loadgen/ts/20.ts", "--mbps", "20", "--dest", "127.0.0.1:40000"])

    def test_refusals_name_fields_not_values(self):
        for url in ("file://host/opt/si-loadgen/ts/20.ts?realtime=1&mbps=20", "file:///etc/passwd?realtime=1&mbps=20",
                    "file:///opt/si-loadgen/ts/../../../etc/passwd?realtime=1&mbps=20", "file:///opt/si-loadgen/ts/20.ts?mbps=20",
                    "file:///opt/si-loadgen/ts/20.ts?realtime=1", "file:///opt/si-loadgen/ts/20.ts?realtime=1&mbps=abc",
                    "file:///opt/si-loadgen/ts/20.ts?realtime=1&mbps=0", "file:///opt/si-loadgen/ts/20.ts?realtime=1&mbps=9999"):
            with self.assertRaises(TestInputError, msg=url):
                parse(url, True, "/p", exists=present)

    def test_missing_pacer_or_asset(self):
        with self.assertRaises(TestInputError) as ctx:
            parse(URL, True, "/nope/si-pace", exists=lambda p: p != "/nope/si-pace")
        self.assertEqual(ctx.exception.fields, ("PROBE_TEST_PACER",))
        with self.assertRaises(TestInputError):
            parse(URL, True, "/p", exists=lambda p: p == "/p")


class Config(unittest.TestCase):
    def test_file_url_without_the_gate_is_a_config_error(self):
        d = Dir(spec(url=URL, interface=""))
        self.addCleanup(d.close)
        with self.assertRaises(ConfigError) as ctx:
            d.load()
        self.assertEqual(ctx.exception.fields, ("url",))

    def test_with_gate_and_pacer_the_receiver_gets_the_loopback_url(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pacer = Path(tmp.name) / "si-pace"
        pacer.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(pacer, 0o755)
        d = Dir(spec(url=URL, interface=""), PROBE_TEST_INPUTS="1", PROBE_TEST_PACER=str(pacer))
        self.addCleanup(d.close)
        real_exists = os.path.exists
        orig = testinput.parse
        # the asset only exists in the bench image: stand in for it, keep the real pacer check
        testinput_exists = lambda p: True if p.startswith("/opt/si-loadgen/ts/") else real_exists(p)
        import probe_worker.config as pc
        import functools
        patched = functools.partial(orig, exists=testinput_exists)
        testinput.parse = patched                                   # type: ignore[assignment]
        self.addCleanup(lambda: setattr(testinput, "parse", orig))
        cfg = d.load()
        self.assertIsNotNone(cfg.test_input)
        self.assertTrue(cfg.legacy["url"].startswith("udp://127.0.0.1:"))
        self.assertEqual(cfg.legacy["interface"], "")
        self.assertEqual(cfg.spec["url"], URL)                       # the CR spec itself is untouched
        self.assertEqual(cfg.public()["url"], cfg.test_input.receiver_url)

    def test_normal_inputs_are_unchanged(self):
        d = Dir(spec(), PROBE_TEST_INPUTS="1")
        self.addCleanup(d.close)
        cfg = d.load()
        self.assertIsNone(cfg.test_input)
        self.assertEqual(cfg.legacy["url"], "udp://239.1.1.1:5000")


class FakeProc:
    def __init__(self, code=None):
        self.pid = 4242
        self.code = code
        self.terminated = False

    def wait(self, timeout=None):
        deadline = time.time() + (timeout if timeout is not None else 30)
        while self.code is None and not self.terminated and time.time() < deadline:
            time.sleep(0.01)
        return self.code if self.code is not None else -15

    def poll(self):
        return self.code if self.code is not None else (-15 if self.terminated else None)

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


class Supervisor(unittest.TestCase):
    def test_restarts_after_exit_and_stops_cleanly(self):
        procs = []

        def popen(cmd, **kw):
            p = FakeProc(code=1 if not procs else None)
            procs.append((cmd, p))
            return p
        ti = TestInput("/opt/si-loadgen/ts/20.ts", 20.0, 40001, "/p")
        sup = PacerSupervisor(ti, popen=popen, backoff_s=0.05)
        sup.start()
        deadline = time.time() + 5
        while sup.restarts < 1 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(sup.restarts, 1)
        self.assertEqual(len(procs), 2)
        state = sup.state()
        self.assertEqual({k: state[k] for k in ("pid", "restarts", "mbps")}, {"pid": 4242, "restarts": 1, "mbps": 20.0})
        self.assertIn("cpu_s", state)                            # None here: pid 4242 is not a real process
        sup.stop()
        self.assertTrue(procs[1][1].terminated)


if __name__ == "__main__":
    unittest.main()
