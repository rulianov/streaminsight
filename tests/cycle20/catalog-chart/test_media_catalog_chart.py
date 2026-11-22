"""Cycle 20 W1c / cycle 21 W5: offline render checks of deploy/media-catalog, media-inspector and media-batch (helm template,
no cluster). Skipped without helm or PyYAML.

Run: python3 -m unittest discover -s tests/cycle20/catalog-chart -v"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BASE = ["--set", "image.repository=r/x", "--set", "image.tag=1.0.0-abc1234"]


def render(chart, *args):
    out = subprocess.run(["helm", "template", "t", str(ROOT / "deploy" / chart), "-n", "streaminsight-ingest", *BASE, *args],
                         capture_output=True, text=True)
    return out.returncode, out.stdout, out.stderr


def docs(text):
    import yaml
    return [d for d in yaml.safe_load_all(text) if d]


def env_of(doc):
    containers = doc["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value") for c in containers for e in c.get("env", [])}


@unittest.skipIf(shutil.which("helm") is None, "helm not installed")
class CatalogChartTest(unittest.TestCase):
    def setUp(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML not installed")

    def test_route_claims_the_library(self):
        code, out, err = render("media-catalog")
        self.assertEqual(code, 0, err)
        route = next(d for d in docs(out) if d["kind"] == "HTTPRoute")
        matches = [m["path"] for rule in route["spec"]["rules"] for m in rule["matches"]]
        self.assertIn({"type": "PathPrefix", "value": "/api/library"}, matches)
        self.assertIn({"type": "Exact", "value": "/api/files"}, matches)

    def test_env_and_in_use_checkers(self):
        code, out, err = render("media-catalog", "--set-json", 'media.uploadQuotas={"pq-inbox": 1073741824}')
        self.assertEqual(code, 0, err)
        dep = next(d for d in docs(out) if d["kind"] == "Deployment")
        env = env_of(dep)
        self.assertEqual(env["CAT_PQ_DIR"], "/var/lib/streamscope/pq")
        self.assertEqual(env["CAT_MAX_PQ_UPLOAD_BYTES"], str(2 << 40))
        self.assertEqual(json.loads(env["CAT_UPLOAD_QUOTAS"]), {"pq-inbox": 1 << 30})
        self.assertEqual(env["CAT_CHECKSUMS"], "1")
        self.assertIn("http://pq-api.streaminsight-ingest.svc.cluster.local", json.loads(env["CAT_INUSE_URLS"]))
        init = " ".join(dep["spec"]["template"]["spec"]["initContainers"][0]["command"])
        for folder in ("$p/references", "$p/outputs", "$p/inbox/references", "$p/inbox/encodes", "$p/inbox/other"):
            self.assertIn(folder, init)

    def test_storage_job_creates_the_inbox(self):
        text = (ROOT / "deploy/media-catalog/storage/si-media.yaml").read_text()
        self.assertIn("pq/inbox/references pq/inbox/encodes pq/inbox/other", text)

    def test_readers_get_the_pq_dir(self):
        for chart, var in (("media-inspector", "MI_PQ_DIR"), ("media-batch", "MB_PQ_DIR")):
            code, out, err = render(chart)
            self.assertEqual(code, 0, err)
            deps = [d for d in docs(out) if d["kind"] == "Deployment"]
            self.assertTrue(deps, chart)
            for dep in deps:
                self.assertEqual(env_of(dep).get(var), "/var/lib/streamscope/pq", (chart, dep["metadata"]["name"]))


if __name__ == "__main__":
    unittest.main()
