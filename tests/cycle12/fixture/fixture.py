#!/usr/bin/env python3
"""Cycle 12 test fixture: one plain Pod per LiveSource (design 9.1). The cycle 13 operator replaces it and reuses the same template,
annotations and env, so the probe does not change.

    python tests/cycle12/fixture/fixture.py apply  [--only <cr>...] [--image REPO:TAG] [--bitrate-from-legacy URL] [--allow-disk-ring] [--dry-run]
    python tests/cycle12/fixture/fixture.py delete [--only <cr>...]
    python tests/cycle12/fixture/fixture.py status

Needs `kubectl` (KUBECONFIG from the environment; the kubeconfig is never read or printed here) and PyYAML. The pure functions
(`classify`, `resources`, `render`, `plan`) are unit tested without a cluster in tests/cycle12/test_fixture.py.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import yaml

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "deploy" / "probe-worker"
NAMESPACE = "streaminsight-ingest"
LABEL = "streaminsight.io/fixture=cycle12"
DISK_RING_SOURCE = "c12-synth-srt"              # design 5 "Node rule": the disk ring only on the synthetic source
MIB = 1024 * 1024
MAX_POD_NAME = 60


class Refused(Exception):
    """The fixture will not run this source (listener mode, unicast UDP, disk ring on a real input ...)."""


def values() -> dict[str, Any]:
    return yaml.safe_load((CHART / "values.yaml").read_text())["podTemplate"]


def template() -> dict[str, Any]:
    return yaml.safe_load((CHART / "pod-template.yaml").read_text())


def variants() -> dict[str, Any]:
    return yaml.safe_load((CHART / "pod-variants.yaml").read_text())


# ------------------------------------------------------------------ classification (design 6.1)
def classify(spec: dict[str, Any]) -> str:
    """`multicast-host` for udp/rtp with a Class D host, `cni` for SRT/RIST callers; everything else is refused in this cycle."""
    url = urlparse(spec.get("url", ""))
    scheme = url.scheme.lower()
    mode = (spec.get("link") or {}).get("mode", "caller")
    if scheme in ("udp", "rtp"):
        try:
            address = ip_address(url.hostname or "")
        except ValueError:
            raise Refused("udp input without an IPv4 literal host") from None
        if not isinstance(address, IPv4Address) or not address.is_multicast:
            raise Refused("unicast UDP push needs a listener-host probe (cycle 13)")
        if not spec.get("interface"):
            raise Refused("multicast input without an interface")
        return "multicast-host"
    if scheme in ("srt", "rist"):
        if mode == "listener":
            raise Refused("listener mode needs a listener-host probe (cycle 13)")
        return "cni"
    raise Refused(f"unsupported scheme {scheme!r}")


# ------------------------------------------------------------------ resources (design 9.3)
def choose_mbps(spec: dict[str, Any], measured_bps: float | None, default: float | None = None) -> float:
    """expectedBitrateBps when set, else the measured legacy bitrate rounded up to 5 Mb/s, else the default (20)."""
    default = default if default is not None else float(values()["defaultBitrateMbps"])
    expected = float(spec.get("expectedBitrateBps") or 0)
    if expected > 0:
        return expected / 1e6
    if measured_bps and measured_bps > 0:
        return float(max(5, math.ceil(measured_bps / 5e6) * 5))
    return default


def resources(spec: dict[str, Any], mbps: float, disk_ring: bool = False) -> dict[str, str]:
    v = values()
    seconds = int(spec.get("captureSeconds", 60))
    tool = v["memoryToolMiB"] if urlparse(spec["url"]).scheme.lower() in ("srt", "rist") else 0
    buffer_mib = seconds * mbps / 8
    ring_mib = buffer_mib / 13.6 if disk_ring else buffer_mib           # disk ring: only the datagram index stays in memory
    request = v["memoryBaseMiB"] + ring_mib + tool + v["memorySupervisorMiB"]
    out = {"cpu": f"{round(v['cpuBaseMilli'] + v['cpuPerMbpsMilli'] * mbps)}m",
           "memory_request": f"{math.ceil(request)}Mi", "memory_limit": f"{math.ceil(request) + v['memoryLimitHeadroomMiB']}Mi"}
    if disk_ring:
        segment_mib = 4 * mbps / 8
        out["ring_size"] = f"{math.ceil(1.25 * (buffer_mib + segment_mib) + 64)}Mi"
    return out


# ------------------------------------------------------------------ rendering (design 9.2)
def source_key(source_id: str) -> str:
    return hashlib.sha256(source_id.encode()).hexdigest()[:10]


def pod_name(cr_name: str) -> str:
    name = f"probe-{cr_name}"
    if len(name) > MAX_POD_NAME:
        raise Refused("pod name would exceed 60 characters")
    return name


def _fill(node: Any, mapping: dict[str, str]) -> Any:
    if isinstance(node, dict):
        return {k: _fill(v, mapping) for k, v in node.items()}
    if isinstance(node, list):
        return [_fill(v, mapping) for v in node]
    if isinstance(node, str) and node.startswith("@") and node.endswith("@") and node in mapping:
        return mapping[node]
    return node


def render(cr: dict[str, Any], image: str, version: str, mbps: float, allow_disk_ring: bool = False) -> dict[str, Any]:
    spec, meta = cr["spec"], cr["metadata"]
    source_id = spec["sourceId"]
    probe_class = classify(spec)
    disk = spec.get("ringBuffer") == "disk"
    if disk and source_id != DISK_RING_SOURCE and not allow_disk_ring:
        raise Refused("ringBuffer: disk is only allowed on the synthetic source (the node's root disk cannot hold it at density)")
    res = resources(spec, mbps, disk)
    mapping = {
        "@NAME@": pod_name(meta["name"]), "@CR_NAME@": meta["name"], "@CR_UID@": meta.get("uid", ""), "@SOURCE_KEY@": source_key(source_id),
        "@CLASS@": probe_class, "@VERSION@": version, "@IMAGE@": image, "@GENERATION@": str(meta.get("generation", 1)),
        "@SPEC_JSON@": json.dumps(spec, separators=(",", ":"), sort_keys=True), "@CPU@": res["cpu"], "@MEM_REQUEST@": res["memory_request"],
        "@MEM_LIMIT@": res["memory_limit"],
    }
    pod = _fill(copy.deepcopy(template()), mapping)
    pod["spec"]["terminationGracePeriodSeconds"] = int(values()["terminationGracePeriodSeconds"])
    extra = variants()
    if probe_class == "multicast-host":
        patch = _fill(copy.deepcopy(extra["multicast-host"]), {"@INTERFACE@": spec["interface"]})
        pod["spec"].update(patch["podSpec"])
    if disk:
        patch = _fill(copy.deepcopy(extra["disk-ring"]), {"@RING_SIZE@": res["ring_size"]})
        pod["spec"]["volumes"] += patch["volumes"]
        pod["spec"]["containers"][0]["volumeMounts"] += patch["volumeMounts"]
    secret = ((spec.get("link") or {}).get("passphraseSecretRef") or {}).get("name")
    if secret:
        patch = _fill(copy.deepcopy(extra["passphrase"]), {"@SECRET_NAME@": secret})
        config = next(v for v in pod["spec"]["volumes"] if v["name"] == "config")
        config["projected"]["sources"] += patch["projectedSources"]
    return pod


# ------------------------------------------------------------------ plan / apply / delete
class Kubectl:
    def __init__(self, namespace: str = NAMESPACE, runner: Callable[..., subprocess.CompletedProcess] | None = None) -> None:
        self.namespace, self.runner = namespace, runner or subprocess.run

    def run(self, *args: str, stdin: str | None = None, check: bool = True) -> str:
        out = self.runner(["kubectl", "-n", self.namespace, *args], input=stdin, capture_output=True, text=True)
        if check and out.returncode:
            raise RuntimeError(f"kubectl {args[0]} failed: {out.stderr.strip()[:300]}")
        return out.stdout

    def json(self, *args: str) -> dict[str, Any]:
        return json.loads(self.run(*args, "-o", "json"))


@dataclass
class Action:
    cr: str
    action: str                  # create | keep | recreate | skip
    reason: str = ""
    pod: dict[str, Any] | None = None


def plan(crs: list[dict[str, Any]], pods: list[dict[str, Any]], image: str, version: str, measured: dict[str, float] | None = None,
         only: list[str] | None = None, allow_disk_ring: bool = False) -> list[Action]:
    existing = {p["metadata"]["name"]: p for p in pods}
    actions = []
    for cr in sorted(crs, key=lambda c: c["metadata"]["name"]):
        name = cr["metadata"]["name"]
        spec = cr["spec"]
        if only and name not in only and spec.get("sourceId") not in only:
            continue
        if spec.get("enabled", True) is False:
            actions.append(Action(name, "skip", "disabled"))
            continue
        try:
            mbps = choose_mbps(spec, (measured or {}).get(spec["sourceId"]))
            pod = render(cr, image, version, mbps, allow_disk_ring)
        except Refused as exc:
            actions.append(Action(name, "skip", str(exc)))
            continue
        current = existing.get(pod["metadata"]["name"])
        if current is None:
            actions.append(Action(name, "create", pod=pod))
        elif current["metadata"].get("annotations", {}).get("streaminsight.io/spec-generation") != pod["metadata"]["annotations"]["streaminsight.io/spec-generation"] \
                or current["metadata"].get("annotations", {}).get("streaminsight.io/spec") != pod["metadata"]["annotations"]["streaminsight.io/spec"]:
            actions.append(Action(name, "recreate", "spec changed (pod specs are immutable)", pod))
        else:
            actions.append(Action(name, "keep", pod=pod))
    return actions


def measured_bitrates(status_url: str) -> dict[str, float]:
    """Read-only GET of the staging legacy `/api/status`: current bitrate per input id."""
    with urllib.request.urlopen(status_url.rstrip("/") + "/api/status", timeout=10) as response:
        items = json.loads(response.read())
    if isinstance(items, dict):          # the real /api/status answers {"streams": [...]} (found by the cycle 12 cluster test)
        items = items.get("streams", [])
    return {item["id"]: float((item.get("metrics") or {}).get("bitrate_bps") or 0) for item in items}


def apply(kubectl: Kubectl, actions: list[Action], dry_run: bool = False) -> None:
    for item in actions:
        if item.action in ("create", "recreate") and not dry_run:
            if item.action == "recreate":
                kubectl.run("delete", "pod", item.pod["metadata"]["name"], "--wait=true", "--timeout=120s")
            kubectl.run("apply", "--server-side", "--field-manager=cycle12-fixture", "-f", "-", stdin=yaml.safe_dump(item.pod))
        print(f"{item.action:9} {item.cr}" + (f"  ({item.reason})" if item.reason else ""))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("apply", "delete", "status"))
    parser.add_argument("--only", nargs="*", default=[], help="CR names or source ids")
    parser.add_argument("--image", default="", help="<ecr>/streaminsight/probe-worker:<tag> (apply)")
    parser.add_argument("--bitrate-from-legacy", default="", metavar="URL", help="staging legacy-core base URL: size pods from /api/status")
    parser.add_argument("--allow-disk-ring", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    kubectl = Kubectl()
    if args.command == "delete":
        selector = ["-l", LABEL]
        names = [f"probe-{n}" for n in args.only]
        kubectl.run("delete", "pod", *(names or selector), "--ignore-not-found", "--wait=false")
        return 0
    crs = kubectl.json("get", "livesources")["items"]
    pods = kubectl.json("get", "pods", "-l", LABEL)["items"]
    if args.command == "status":
        for pod in sorted(pods, key=lambda p: p["metadata"]["name"]):
            status = pod.get("status", {})
            restarts = sum(c.get("restartCount", 0) for c in status.get("containerStatuses", []))
            print(f"{pod['metadata']['name']:60} {status.get('phase', '?'):10} restarts={restarts}")
        return 0
    if not args.image:
        parser.error("--image is required for apply")
    version = args.image.rsplit(":", 1)[-1]
    measured = measured_bitrates(args.bitrate_from_legacy) if args.bitrate_from_legacy else {}
    apply(kubectl, plan(crs, pods, args.image, version, measured, args.only, args.allow_disk_ring), args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
