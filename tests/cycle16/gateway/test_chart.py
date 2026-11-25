"""Cycle 16a chart checks: config.legacyUrl="" renders verbatim (no `default` trap) and the default values render unchanged."""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "deploy" / "probe-gateway"
BASE = ["--set", "image.repository=r/probe-gateway", "--set", "image.tag=1.0.0-abc1234"]


def render(*extra: str) -> str:
    return subprocess.run(["helm", "template", "pg", str(CHART), *BASE, *extra], check=True, capture_output=True, text=True).stdout


@unittest.skipUnless(shutil.which("helm"), "helm not installed")
class ChartTests(unittest.TestCase):
    def test_empty_legacy_url_renders_empty(self):
        out = render("--set", "config.legacyUrl=")
        self.assertIn('{ name: PG_LEGACY_URL, value: "" }', out)
        self.assertNotIn("legacy-core.streaminsight-ingest", out)

    def test_default_keeps_legacy_url(self):
        self.assertIn('value: "http://legacy-core.streaminsight-ingest.svc.cluster.local"', render())

    def test_explicit_history_url(self):
        out = render("--set", "config.legacyUrl=", "--set", "config.historyUrl=http://metrics-service")
        self.assertIn('{ name: PG_HISTORY_URL, value: "http://metrics-service" }', out)


if __name__ == "__main__":
    unittest.main()
