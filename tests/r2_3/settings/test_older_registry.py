"""The plan's proof for 4.1: an edit by an OLDER source-registry keeps the annotation `streaminsight.io/settings`.

The older code (git tag v2.1.0 and the 2.2.0 commit) is unpacked and run in its own process against the fake API server, which
models server-side apply (an apply removes only fields its own field manager applied before). The real API server is checked by
the cluster test. Skipped where the git history is not there (a shallow checkout, an image build context)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
REFS = ("v2.1.0", "58d44e2")                   # 2.1.0 and 2.2.0
PATHS = ("src/streamscope", "services/source-registry/src", "services/source-registry/tests")

SCRIPT = r'''
import importlib, json, sys
from source_registry.informer import SourceCache
from source_registry.writer import CrWriter
from source_registry.follower import Follower
from source_registry.metrics import Metrics
from source_registry.crmap import cr_name
from source_registry.manager import RegistryManager
import source_registry
from tests.fake_kube import FakeKube
from tests.helpers import make_cfg, write_config, NS

assert source_registry.__file__.startswith(sys.argv[1]), source_registry.__file__
annotation, manager, key = json.loads(sys.argv[2])

def settings_apply(kube, name):
    kube.apply_livesource(NS, name, {"apiVersion": "streaminsight.io/v1alpha1", "kind": "LiveSource",
        "metadata": {"name": name, "namespace": NS, "annotations": {key: annotation}}}, manager)

def annotations(kube, name):
    return kube.livesources[(NS, name)]["metadata"].get("annotations") or {}

result = {}
name = cr_name("a")
item = {"id": "a", "name": "A", "url": "udp://127.0.0.1:47001", "enabled": False}

# primary mode: the old api writes the input (save, edit, enable switch) through its own writer and legacy methods
kube = FakeKube(user="system:serviceaccount:streaminsight-staging:source-registry")
cfg = make_cfg("", mode="primary")
cache = SourceCache()
writer = CrWriter(kube, cache, cfg, engine="probe", record="probe")
writer.apply([item])
settings_apply(kube, name)
cache.replace(kube.list_livesources(NS)[0])
def old(method, *args):
    before = kube.livesources[(NS, name)]["metadata"]["resourceVersion"]
    getattr(RegistryManager.from_cache(cache, writer), method)(*args)
    return kube.livesources[(NS, name)]["metadata"]["resourceVersion"] != before
result["edited"] = old("save_stream", {**item, "name": "Renamed", "srt_latency_ms": 250})
result["switched"] = old("set_enabled", "a", True)
result["primary"] = annotations(kube, name).get(key)
result["name"] = kube.livesources[(NS, name)]["spec"]["displayName"]

# mirror mode: the old follower projects an edited config.json
import tempfile, pathlib
path = pathlib.Path(tempfile.mkdtemp()) / "config.json"
write_config(path, [item])
kube = FakeKube()
cfg = make_cfg(str(path))
cache = SourceCache()
follower = Follower(kube, cache, cfg, Metrics())
follower.acquire_lease(wait_s=2)
follower.run_pass(force=True)
cache.replace(kube.list_livesources(NS)[0])
settings_apply(kube, name)
cache.replace(kube.list_livesources(NS)[0])
write_config(path, [{**item, "name": "Renamed"}])
follower.run_pass(force=True)
result["mirror"] = annotations(kube, name).get(key)
result["mirror_name"] = kube.livesources[(NS, name)]["spec"]["displayName"]
print(json.dumps(result))
'''


def archive(ref: str, into: str) -> bool:
    out = subprocess.run(["git", "-C", str(ROOT), "archive", ref, "--", *PATHS], capture_output=True)
    if out.returncode:
        return False
    with tarfile.open(fileobj=io.BytesIO(out.stdout)) as tar:
        tar.extractall(into, filter="data")
    return True


class OlderRegistryTest(unittest.TestCase):
    def test_an_edit_by_an_older_registry_keeps_the_settings(self) -> None:
        from streamscope import channel_settings as cs
        annotation = cs.encode(1, cs.merge(cs.empty(), {"contacts": {"encoder": "Example"}}))
        for ref in REFS:
            with self.subTest(ref=ref), tempfile.TemporaryDirectory() as tmp:
                if not archive(ref, tmp):
                    self.skipTest(f"{ref} is not in this checkout")
                old = Path(tmp).resolve()
                path = ":".join(str(old / p) for p in ("src", "services/source-registry/src", "services/source-registry"))
                run = subprocess.run(
                    [sys.executable, "-c", SCRIPT, str(old), json.dumps([annotation, cs.FIELD_MANAGER, cs.ANNOTATION])],
                    cwd=old, capture_output=True, text=True, timeout=60,
                    env={"PYTHONPATH": path, "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
                self.assertEqual(run.returncode, 0, run.stderr[-3000:])
                result = json.loads(run.stdout.splitlines()[-1])
                self.assertTrue(result["edited"] and result["switched"], result)      # the old code really wrote the object
                self.assertEqual((result["name"], result["mirror_name"]), ("Renamed", "Renamed"))
                self.assertEqual(result["primary"], annotation)
                self.assertEqual(result["mirror"], annotation)


if __name__ == "__main__":
    unittest.main()
