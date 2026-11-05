#!/usr/bin/env python3
"""Render (and optionally apply) a SCRATCH probe pod with the fixture's template for tests that need a second probe next to the 13 (design 11.2 N1/N2, RS case 3, F2, F5).
It is not a fixture pod: label streaminsight.io/fixture=cycle12-scratch, no ownerReference (no CR), its own source id (so telemetry subject and KV key never collide with a real probe).

  scratch_pod.py <cr-name> <source-id> <url> [--like <real CR name>] [--env K=V]... [--label k=v]... [--capture-seconds N] [--mem-request Mi] [--mem-limit Mi]
                 [--interface IF] [--secret NAME] [--bits N] [--latency MS] [--apply|--delete]
--like copies the spec (interface, limits, link, capture seconds) of a real CR (read only) and replaces sourceId/url/displayName."""
import argparse
import copy
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixture"))
import fixture  # noqa: E402
import yaml  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("name")
ap.add_argument("source_id")
ap.add_argument("url", nargs="?", default="")
ap.add_argument("--like", default="")
ap.add_argument("--env", action="append", default=[])
ap.add_argument("--label", action="append", default=[])
ap.add_argument("--capture-seconds", type=int, default=0)
ap.add_argument("--mem-request", default="")
ap.add_argument("--mem-limit", default="")
ap.add_argument("--interface", default="")
ap.add_argument("--secret", default="")
ap.add_argument("--bits", type=int, default=0)
ap.add_argument("--latency", type=int, default=120)
ap.add_argument("--mbps", type=float, default=5.0)
ap.add_argument("--image", default="")
ap.add_argument("--apply", action="store_true")
ap.add_argument("--delete", action="store_true")
a = ap.parse_args()
kc = fixture.Kubectl()
if a.delete:
    kc.run("delete", "pod", f"probe-{a.name}", "--ignore-not-found", "--wait=true")
    sys.exit(0)
image = a.image or kc.run("get", "ds", "probe-worker-node", "-o", "jsonpath={.spec.template.spec.containers[0].image}")
if a.like:
    spec = copy.deepcopy(kc.json("get", "livesource", a.like)["spec"])
else:
    spec = {"displayName": a.source_id, "interface": a.interface, "enabled": True, "expectedBitrateBps": int(a.mbps * 1e6), "captureSeconds": 30, "position": 9100,
            "limits": {"bitrateTolerancePercent": 15, "dfMs": 50, "pcrJitterMs": 25, "pcrAccuracyAlarm": False},
            "link": {"mode": "caller", "latencyMs": a.latency, "encryptionBits": a.bits, "ristBufferMs": 0}}
spec.update({"sourceId": a.source_id, "displayName": f"c12 scratch {a.source_id}"})
if a.url:
    spec["url"] = a.url
if a.capture_seconds:
    spec["captureSeconds"] = a.capture_seconds
if a.secret:
    spec["link"]["passphraseSecretRef"] = {"name": a.secret}
    spec["link"]["encryptionBits"] = a.bits or 128
cr = {"metadata": {"name": a.name, "uid": "", "generation": 1}, "spec": spec}
pod = fixture.render(cr, image, image.rsplit(":", 1)[-1], a.mbps if not a.like else 20.0)
meta = pod["metadata"]
meta.pop("ownerReferences", None)
meta["labels"]["streaminsight.io/fixture"] = "cycle12-scratch"
for kv in a.label:
    k, v = kv.split("=", 1)
    meta["labels"][k] = v
c = pod["spec"]["containers"][0]
c["env"] += [{"name": kv.split("=", 1)[0], "value": kv.split("=", 1)[1]} for kv in a.env]
if a.mem_request:
    c["resources"]["requests"]["memory"] = a.mem_request
if a.mem_limit:
    c["resources"]["limits"]["memory"] = a.mem_limit
text = yaml.safe_dump(pod)
if a.apply:
    kc.run("apply", "-f", "-", stdin=text)
    print(f"applied probe-{a.name}")
else:
    print(text)
