"""Cycle 19 WS5: deploy/health-service renders si-media ONCE, read-only, at its root, the storage settings and the telemetry window; the disk
table keeps its labels and logical paths; a scratch release with `disks: []` still mounts nothing."""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:                                                     # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
HS = ROOT / "deploy" / "health-service"
SCRATCH = ROOT / "tests" / "cycle15" / "scratch-values.yaml"
BASE = ["--set", "image.repository=r", "--set", "image.tag=1.1.0-abcdef0"]


def render(*args: str, values: Path | None = None) -> list[dict]:
    cmd = ["helm", "template", "health-service", str(HS), "-n", "streaminsight-ingest", *BASE, *args]
    if values:
        cmd += ["-f", str(values)]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def deployment(docs: list[dict]) -> dict:
    return next(d for d in docs if d["kind"] == "Deployment")["spec"]["template"]["spec"]


def env(container: dict) -> dict:
    return {e["name"]: e.get("value") for e in container["env"]}


@unittest.skipUnless(shutil.which("helm") and yaml, "helm and PyYAML needed")
class Chart(unittest.TestCase):
    def test_each_pvc_once_read_only_at_its_root(self):
        spec = deployment(render())
        c = spec["containers"][0]
        mounts = {m["mountPath"]: m for m in c["volumeMounts"] if m["mountPath"].startswith("/mnt/")}
        self.assertEqual(sorted(mounts), ["/mnt/media-inspector-cache", "/mnt/si-media"])
        self.assertTrue(all(m["readOnly"] and "subPath" not in m for m in mounts.values()))
        claims = [v["persistentVolumeClaim"] for v in spec["volumes"] if "persistentVolumeClaim" in v]
        self.assertEqual(sorted(x["claimName"] for x in claims), ["media-inspector-cache", "si-media"])
        self.assertTrue(all(x["readOnly"] for x in claims))

    def test_env_storage_disks_and_telemetry(self):
        e = env(deployment(render())["containers"][0])
        cats = json.loads(e["HS_STORAGE_CATEGORIES"])
        self.assertEqual([c["key"] for c in cats], ["captures", "uploads", "pq", "media_other", "cache"])
        self.assertTrue(all(c["mount"] in ("/mnt/si-media", "/mnt/media-inspector-cache") for c in cats))
        self.assertEqual((e["HS_STORAGE_SCAN_INTERVAL_S"], e["HS_STORAGE_SCAN_TIMEOUT_S"], e["HS_STORAGE_SCAN_MAX_ENTRIES"]), ("900", "120", "2000000"))
        self.assertEqual((e["HS_STORAGE_POSTGRES"], e["HS_STORAGE_JETSTREAM"], e["HS_TELEMETRY_RECENT_S"]), ("true", "true", "600"))
        disks = json.loads(e["HS_DISKS"])
        self.assertEqual([(d["label"], d["logical"], d["mount"]) for d in disks],
                         [("Captures", "pvc:si-media/captures", "/mnt/si-media/captures"), ("Uploads", "pvc:si-media/uploads", "/mnt/si-media/uploads"),
                          ("Cache", "pvc:media-inspector-cache", "/mnt/media-inspector-cache")])

    def test_storage_can_be_disabled_and_a_category_must_use_a_mounted_volume(self):
        e = env(deployment(render("--set", "storage.enabled=false"))["containers"][0])
        self.assertEqual(e["HS_STORAGE_CATEGORIES"], "[]")
        bad = subprocess.run(["helm", "template", "x", str(HS), *BASE, "--set", "storage.categories[0].key=k", "--set", "storage.categories[0].mount=/nope"],
                             capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("is not a volumes mountPath", bad.stderr)

    def test_scratch_release_with_no_disks_mounts_and_sizes_nothing(self):
        docs = render("--set", "fullnameOverride=health-service-c15", values=SCRATCH)
        spec = deployment(docs)
        self.assertFalse(any("persistentVolumeClaim" in v for v in spec["volumes"]))
        self.assertEqual(env(spec["containers"][0])["HS_STORAGE_CATEGORIES"], "[]")

    def test_the_migrate_job_gets_the_same_env(self):
        job = next((d for d in render() if d["kind"] == "Job"), None)
        if job is None:
            self.skipTest("no migrate job rendered")
        self.assertIn("HS_STORAGE_CATEGORIES", env(job["spec"]["template"]["spec"]["containers"][0]))


if __name__ == "__main__":
    unittest.main()
