"""deploy/report-service renders (helm template, skipped without helm or outside a checkout): defaults (no route, HPA 2-4, RWX PVC kept on uninstall,
no service-account token, hardened container), the env the config reads, the route only with route.enabled, the pool cap guard."""
from __future__ import annotations

import shutil
import subprocess
import unittest

from report_service.config import Config

from .helpers import ROOT

CHART = ROOT / "deploy" / "report-service"
HELM = shutil.which("helm")


def render(*sets: str) -> str:
    args = [HELM, "template", "rs", str(CHART), "--set", "image.repository=x", "--set", "image.tag=1.0.0-abc1234"]
    for s in sets:
        args += ["--set", s]
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


@unittest.skipUnless(HELM and CHART.is_dir(), "helm or the chart is not available")
class Chart(unittest.TestCase):
    def docs(self, text: str) -> list[dict]:
        import yaml
        return [d for d in yaml.safe_load_all(text) if d]

    def test_defaults(self):
        try:
            docs = self.docs(render())
        except ImportError:
            self.skipTest("PyYAML not installed")
        kinds = sorted(d["kind"] for d in docs)
        self.assertEqual(kinds, ["Deployment", "HorizontalPodAutoscaler", "Job", "NetworkPolicy", "PersistentVolumeClaim", "PodDisruptionBudget", "Service"])
        dep = next(d for d in docs if d["kind"] == "Deployment")
        spec = dep["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        c = spec["containers"][0]
        self.assertEqual(c["securityContext"]["capabilities"], {"drop": ["ALL"]})
        self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
        env = {e["name"] for e in c["env"]}
        env_vars = {"RP_DB_URL", "RP_DB_SCHEMA", "RP_FILES_DIR", "RP_METRICS_URL", "RP_ALARMS_URL", "RP_SCTE35_URL", "RP_HEALTH_URL", "RP_NOTIFY_URL",
                    "RP_SOURCES_URL", "RP_SERVER_TIMEZONE", "RP_LEADER_TTL_S", "RP_FILE_DAYS", "RP_STALE_RUN_S", "POD_NAME"}
        self.assertLessEqual(env_vars, env)
        self.assertNotIn("replicas", dep["spec"])                             # the HPA owns replicas
        pvc = next(d for d in docs if d["kind"] == "PersistentVolumeClaim")
        self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteMany"])
        self.assertEqual(pvc["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        values = {e["name"]: e.get("value") for e in c["env"] if "value" in e}
        cfg = Config.from_env({k: v for k, v in values.items() if v is not None})
        self.assertEqual((cfg.db_schema, cfg.files_dir, cfg.page_size, cfg.render_slots), ("report", "/data/reports", 500, 2))

    def test_route_only_when_enabled_and_pool_guard(self):
        self.assertNotIn("HTTPRoute", render())
        text = render("route.enabled=true")
        self.assertIn("value: /api/reports", text)
        self.assertIn("value: /v1/reports", text)
        with self.assertRaises(subprocess.CalledProcessError):
            render("database.poolMax=6")


if __name__ == "__main__":
    unittest.main()
