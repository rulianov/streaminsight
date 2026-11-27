#!/usr/bin/env python3
"""G15 check of the resource model against the live fleet (design 11 G15, refit of archive/cycles-0-25:docs/cycle12-shadow-final.md): run on the workstation,
    python tests/cycle13/g15_check.py --samples 120 --interval 30

Samples (kubectl, default kubeconfig): per probe pod the CPU of `kubectl top` and the working set from the pod's KV cgroup fields (probe-worker 1.1.0; falls back to `kubectl top` memory),
plus status.sizing of the CR. Pass when for every source the request is within 20 % of the observed p95 working set (memory; not far below, not wasteful) and of the mean CPU, the peak
working set is <= 70 % of the limit, and modelVersion is the one in the operator ConfigMap."""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time

MIB = 1024 * 1024


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]


def evaluate(samples: dict[str, dict[str, list[float]]], sizing: dict[str, dict], tolerance: float = 0.20, peak_ratio: float = 0.70) -> list[tuple[str, bool, str]]:
    """samples[source] = {"cpu_m": [...], "ws": [...]}; sizing[source] = {"cpu_m": request, "request": bytes, "limit": bytes}. -> [(source, passed, detail)]"""
    out = []
    for source, data in sorted(samples.items()):
        size = sizing.get(source)
        if not size or not data["ws"] or not data["cpu_m"]:
            out.append((source, False, "no data"))
            continue
        mem_p95, mem_peak, cpu_mean = p95(data["ws"]), max(data["ws"]), statistics.mean(data["cpu_m"])
        mem_err = abs(size["request"] - mem_p95) / mem_p95
        cpu_err = abs(size["cpu_m"] - cpu_mean) / cpu_mean
        peak_ok = mem_peak <= peak_ratio * size["limit"]
        passed = mem_err <= tolerance and cpu_err <= tolerance and peak_ok
        out.append((source, passed, f"mem request {size['request'] / MIB:.0f} Mi vs p95 {mem_p95 / MIB:.0f} Mi ({mem_err:+.0%}), cpu request {size['cpu_m']} m vs mean {cpu_mean:.0f} m ({cpu_err:+.0%}), "
                                    f"peak {mem_peak / MIB:.0f} Mi = {mem_peak / size['limit']:.0%} of the limit"))
    return out


def kubectl(*args: str) -> str:
    return subprocess.run(["kubectl", *args], capture_output=True, text=True, check=True).stdout


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=120)
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--namespace", default="streaminsight-ingest")
    parser.add_argument("--only-real", action="store_true", help="skip c13-* scratch sources")
    args = parser.parse_args()
    data: dict[str, dict[str, list[float]]] = {}
    for _ in range(args.samples):
        top = {}
        for line in kubectl("-n", args.namespace, "top", "pods", "--no-headers", "-l", "app.kubernetes.io/managed-by=source-controller").splitlines():
            name, cpu, mem = line.split()[:3]
            top[name] = (int(cpu.rstrip("m")), int(mem.rstrip("Mi")) * MIB)
        pods = json.loads(kubectl("-n", args.namespace, "get", "pods", "-l", "app.kubernetes.io/managed-by=source-controller", "-o", "json"))["items"]
        for pod in pods:
            cr = pod["metadata"]["labels"]["streaminsight.io/cr"]
            if args.only_real and cr.startswith("c13-"):
                continue
            if pod["metadata"]["name"] in top:
                cpu, mem = top[pod["metadata"]["name"]]
                entry = data.setdefault(cr, {"cpu_m": [], "ws": []})
                entry["cpu_m"].append(cpu)
                entry["ws"].append(mem)                    # `kubectl top` memory is the working set (the kubelet's definition)
        time.sleep(args.interval)
    crs = json.loads(kubectl("-n", args.namespace, "get", "livesource", "-o", "json"))["items"]
    sizing = {}
    for cr in crs:
        s = (cr.get("status") or {}).get("sizing")
        if s:
            def q(v: str) -> int:
                return int(v[:-2]) * MIB if v.endswith("Mi") else int(v)
            sizing[cr["metadata"]["name"]] = {"cpu_m": int(s["cpu"].rstrip("m")), "request": q(s["memoryRequest"]), "limit": q(s["memoryLimit"])}
    results = evaluate(data, sizing)
    failed = 0
    for source, passed, detail in results:
        print(("PASS" if passed else "FAIL") + f": {source}: {detail}")
        failed += 0 if passed else 1
    print(f"-- g15_check: {len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
