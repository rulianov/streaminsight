"""Kubernetes: what probe-gateway sends arrives unchanged in the probe (source-controller's test pod -> `probe_worker test`)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from streamscope import input_test

ROOT = Path(__file__).resolve().parents[3]
for _service in ("source-controller", "probe-worker"):
    sys.path.append(str(ROOT / "services" / _service / "src"))

try:
    from probe_worker import inputtest as probe
    from probe_worker import log as probe_log
    from source_controller.config import Config
    from source_controller.inputtest import InputTests, check
    from source_controller.model import Model
    from source_controller.podspec import PodBuilder, Templates
except ImportError:                                     # without PyYAML
    probe = None


@unittest.skipIf(probe is None, "needs the service sources and PyYAML")
class ClusterPathTest(unittest.TestCase):
    def test_settings_survive_the_pod(self) -> None:
        quiet, probe_log.QUIET = probe_log.QUIET, True
        self.addCleanup(setattr, probe_log, "QUIET", quiet)
        builder = PodBuilder(Templates(ROOT / "deploy" / "probe-worker"), Model())
        tests = InputTests(None, Config(), builder)     # type: ignore[arg-type]
        for body in ({"url": "srt://192.0.2.1:9000", "passphrase": "very-secret-passphrase", "encryption_bits": 256,
                      "srt_latency_ms": 500},
                     {"url": "rist://0.0.0.0:8000", "link_mode": "listener", "rist_buffer_ms": 900},
                     {"url": "udp://239.1.1.1:5000", "interface": "bond0"}):
            with self.subTest(url=body["url"]), tempfile.TemporaryDirectory() as folder:
                asked = input_test.parse_request(body)
                request = check(asked)
                pod = tests.build_pod("0123abcd", "input-test-0", request, "registry.example/probe-worker:1")
                spec = Path(folder) / "spec.json"
                spec.write_text(pod["metadata"]["annotations"]["streaminsight.io/spec"])
                (Path(folder) / "passphrase").write_text(request["passphrase"])
                env = {"PROBE_SPEC_FILE": str(spec), "PROBE_TERMINATION_LOG": str(Path(folder) / "out")}
                with mock.patch.object(input_test, "listen", return_value=input_test.result()) as listen:
                    probe.run(env)
                config = listen.call_args.args[0]
                self.assertEqual({key: getattr(config, key) for key in input_test.FIELDS}, asked)
                self.assertEqual(json.loads((Path(folder) / "out").read_text())["state"], "done")


if __name__ == "__main__":
    unittest.main()
