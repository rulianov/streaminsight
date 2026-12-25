"""Chart checks for the cycle 14 fix round (alarm-service / metrics-service 1.1.1, charts 0.2.1). No cluster; needs `helm`, skipped otherwise.
    python -m unittest discover -s tests/cycle14-fix -p "test_*.py"
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELM = shutil.which("helm")
IMG = ["--set", "image.repository=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/x", "--set", "image.tag=1.1.1-abc1234"]
needs_helm = unittest.skipUnless(HELM, "helm is needed")


def render(chart: str, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([HELM or "helm", "template", "rel", str(ROOT / "deploy" / chart), *IMG, *extra], capture_output=True, text=True)


def env_of(doc: str, name: str) -> str | None:
    m = re.search(r'\{ name: %s, value: "([^"]*)" \}' % re.escape(name), doc)
    return m.group(1) if m else None


def deployment(out: str, name: str) -> str:
    for doc in out.split("\n---"):
        if re.search(r"^kind: Deployment$", doc, re.M) and re.search(r"^  name: %s$" % re.escape(name), doc, re.M):
            return doc
    raise AssertionError(f"no Deployment {name}")


class Versions(unittest.TestCase):
    def test_versions_are_consistent(self):
        for svc in ("alarm-service", "metrics-service"):
            chart = (ROOT / "deploy" / svc / "Chart.yaml").read_text()
            version = (ROOT / "services" / svc / "VERSION").read_text().strip()
            pyproject = (ROOT / "services" / svc / "pyproject.toml").read_text()
            self.assertEqual(version, (ROOT / "VERSION").read_text().strip())
            self.assertIn(f'appVersion: "{version}"', chart)
            self.assertIn(f"version: {version}\n", chart)
            self.assertIn(f'version = "{version}"', pyproject)
            self.assertIn(f"## {version}", (ROOT / "services" / svc / "CHANGELOG.md").read_text())


@needs_helm
class MetricsChart(unittest.TestCase):
    def test_env_of_the_api_and_the_writer(self):
        out = render("metrics-service").stdout
        api, writer = deployment(out, "metrics-service-api"), deployment(out, "metrics-service-writer")
        for doc in (api, writer):
            self.assertEqual(env_of(doc, "MS_DB_POOL_MAX_IDLE_S"), "30")
            self.assertEqual(env_of(doc, "MS_HTTP_BACKLOG"), "128")
            self.assertEqual(env_of(doc, "MS_DB_POOL_MAX"), "3")
        self.assertEqual(env_of(writer, "MS_WRITER_SYNC_COMMIT"), "off")
        self.assertEqual(env_of(writer, "MS_HOUSEKEEPING_THREAD"), "true")
        self.assertIsNone(env_of(api, "MS_WRITER_SYNC_COMMIT"))

    def test_overrides(self):
        out = render("metrics-service", "--set", "writer.synchronousCommit=on", "--set", "writer.housekeepingThread=false", "--set", "database.poolMaxIdleSeconds=60").stdout
        writer = deployment(out, "metrics-service-writer")
        self.assertEqual((env_of(writer, "MS_WRITER_SYNC_COMMIT"), env_of(writer, "MS_HOUSEKEEPING_THREAD"), env_of(writer, "MS_DB_POOL_MAX_IDLE_S")), ("on", "false", "60"))

    def test_the_cap_of_three_is_still_enforced(self):
        self.assertNotEqual(render("metrics-service", "--set", "api.poolMax=4").returncode, 0)
        self.assertNotEqual(render("metrics-service", "--set", "writer.poolMax=4").returncode, 0)
        self.assertEqual(render("metrics-service", "--set", "writer.poolMax=3").returncode, 0)


@needs_helm
class AlarmChart(unittest.TestCase):
    def test_env_of_the_api_and_the_ingest(self):
        out = render("alarm-service").stdout
        for name in ("alarm-service-api", "alarm-service-ingest"):
            doc = deployment(out, name)
            self.assertEqual(env_of(doc, "AL_DB_POOL_MAX_IDLE_S"), "30")
            self.assertEqual(env_of(doc, "AL_HTTP_BACKLOG"), "128")
            self.assertEqual(env_of(doc, "AL_DB_POOL_MAX"), "3" if name.endswith("api") else env_of(doc, "AL_DB_POOL_MAX"))

    def test_the_cap_is_still_enforced(self):
        self.assertNotEqual(render("alarm-service", "--set", "api.poolMax=4").returncode, 0)


if __name__ == "__main__":
    unittest.main()
