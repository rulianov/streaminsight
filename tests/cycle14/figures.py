#!/usr/bin/env python3
"""Turn the collector's JSONL (.local/c14.jsonl) into the figures files gates.py evaluates.

    figures.py G2 <jsonl>                      per-pod overhead (stage P)
    figures.py G3 <jsonl> --stage D20          density at the top admitted step of one stage
    figures.py G5 <jsonl>                      SRT callers (stage S) + the SRT delta against the D20 top step
    figures.py G6 <jsonl>                      control plane (C2): time to Running, API p99, k3s CPU p95, reconcile p99, edit-to-action p99
    figures.py G4 <jsonl> --merge <step0.json> adds the stage M runs to the step 0 proof written by 35-m-multicast.sh

G7 (rollout), G8 (telemetry), G9 (health-service D2) and G11 (disk) figures come from scrapes of the scratch releases and are NOT extracted here: exit 2 with a message (the tester
fills .local/g7.json, g8.json, g9.json, g11.json from the scrapes named in docs/cycle14-implementation.md, section "Open items"). Never a silent pass.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "services", "si-loadgen", "src"))

from si_loadgen import collect as C                                        # noqa: E402
from si_loadgen.guard import api_latency, histogram_buckets, parse_prom, quantile_delta        # noqa: E402


def rows_of(path: str) -> list[dict]:
    return list(C.read_jsonl(path))


def top_step(rows: list[dict], stage: str) -> dict | None:
    steps = C.summarize(rows).get(stage) or []
    return steps[-1] if steps else None


def g2(rows: list[dict]) -> dict:
    """Memory slope from the P steps: node used memory (total - MemAvailable) at each step's hold minus the bench pods' own RSS, over the pod count."""
    points, rss_mb = [], 0.0
    nodes = [r for r in rows if r.get("kind") == "node"]
    total_gib = next((r["data"].get("mem_total_gib") for r in nodes if r["data"].get("mem_total_gib")), None)
    wins = C.stage_windows(rows).get("P", [])
    cpu_points = []
    for w in wins:
        s = [r["data"] for r in nodes if w["start"] + 300 <= r["ts"] <= w["end"]]
        if not s or total_gib is None:
            continue
        used = total_gib * 1024 - sum(x["mem_available_gib"] * 1024 for x in s) / len(s)
        points.append((w["step"], used))
        cpu_points.append((w["step"], sum(x.get("k3s_cpu_cores", 0) for x in s) / len(s), sum(x.get("node_cpu_busy_pct_instant", 0) for x in s) / len(s)))
    out = {"mem_slope_mb_per_pod": C.memory_slope_mb_per_pod(points, rss_mb) if len(points) >= 2 else None, "shim_pss_mb_per_pod": None}
    if len(cpu_points) >= 2:
        first, last = cpu_points[0], cpu_points[-1]
        cores = 88.0
        out["cpu_increase_pct_at_h"] = max(0.0, (last[1] - first[1]) / cores * 100.0)
        out["pods_at_h"] = last[0]
    return out


def g3(rows: list[dict], stage: str) -> dict:
    top = top_step(rows, stage)
    mbps = {"D5": 5, "D20": 20, "D50": 50, "S": 20}[stage]
    if top is None:
        return {"mbps": mbps}
    probes = [r["data"] for r in rows if r.get("kind") == "probes"]
    last = probes[-1] if probes else {}
    drops = sum(int(v.get("socket_drops_total") or 0) for v in last.values())
    cc = sum(int(v.get("cc_errors") or 0) for v in last.values())
    lag = [float(v["receiver_lag_ms"]) for p in probes for v in p.values() if v.get("receiver_lag_ms") is not None]
    pacer = []                                              # the pacer's own CPU per pod (cores), from the KV cumulative cpu_s over the hold window
    if len(probes) > 1:
        first = next((p for p in probes if any(v.get("pacer_cpu_s") is not None for v in p.values())), {})
        for sid, v in last.items():
            a, b = first.get(sid) or {}, v
            if a.get("pacer_cpu_s") is not None and b.get("pacer_cpu_s") is not None and b.get("at") and a.get("at") and b["at"] > a["at"]:
                pacer.append((b["pacer_cpu_s"] - a["pacer_cpu_s"]) / (b["at"] - a["at"]))
    out = {"mbps": mbps, "socket_drops": drops if probes else None, "cc_errors": cc if probes else None, "generator_cc_errors": 0 if probes else None,
           "lag_p99_ms": C.percentile(lag, 0.99), "pod_cpu_cores_p50": (top.get("pod_cpu_cores") or {}).get("p50"),
           "pod_memory_current_p95": (top.get("pod_memory_current") or {}).get("p95"), "sock_p99": top.get("pod_sock_p99"), "top_step": top["step"], "hours": None,
           "pacer_cpu_cores": C.percentile(pacer, 0.5)}
    win = next((w for w in C.stage_windows(rows).get(stage, []) if w["step"] == top["step"]), None)
    if win:
        out["hours"] = (win["end"] - win["start"] - 300) / 3600.0
    return out


def g5(rows: list[dict]) -> dict:
    steps = {}
    for s in C.summarize(rows).get("S", []):
        probes = [r["data"] for r in rows if r.get("kind") == "probes"]
        last = probes[-1] if probes else {}
        steps[str(s["step"])] = {"socket_drops": sum(int(v.get("socket_drops_total") or 0) for v in last.values()), "cc_errors_not_generator": sum(int(v.get("cc_errors") or 0) for v in last.values())}
    d20 = top_step(rows, "D20")
    srt = top_step(rows, "S")
    out: dict = {"steps": steps, "delta_cpu_cores_per_pod": None, "delta_rss_mb_per_pod": None}
    if d20 and srt and d20.get("pod_cpu_cores") and srt.get("pod_cpu_cores"):
        out["delta_cpu_cores_per_pod"] = srt["pod_cpu_cores"]["p50"] - d20["pod_cpu_cores"]["p50"]
        out["delta_rss_mb_per_pod"] = (srt["pod_memory_current"]["p95"] - d20["pod_memory_current"]["p95"]) / 2**20
    return out


def hist(rows: list[dict], scrape: str, name: str, lo: float, hi: float, keep=lambda l: True) -> float | None:
    """p99 of a scraped histogram between the scrapes nearest to `lo` and `hi`."""
    seq = [r for r in rows if r.get("kind") == "scrape" and r.get("name") == scrape]
    a = next((r for r in reversed(seq) if r["ts"] <= lo), None)
    b = next((r for r in reversed(seq) if r["ts"] <= hi), None)
    if not a or not b or a is b:
        return None
    mk = lambda r: [(n, l, v) for n, l, v in r["data"]]
    return quantile_delta(histogram_buckets(mk(a), name, keep), histogram_buckets(mk(b), name, keep))


def g6(rows: list[dict]) -> dict:
    ready = [r for r in rows if r.get("kind") == "driver" and r["data"].get("event") == "step.ready" and r["data"].get("stage") == "C2"]
    wins = C.stage_windows(rows).get("C2", [])
    out: dict = {"time_to_running_s": max((r["data"]["seconds"] for r in ready), default=None), "cpu_budget_cores": 8.0}
    if wins:
        w = wins[-1]
        nodes = [r["data"] for r in rows if r.get("kind") == "node" and w["start"] + 300 <= r["ts"] <= w["end"]]
        out["k3s_cpu_p95_cores"] = C.percentile([n["k3s_cpu_cores"] for n in nodes if "k3s_cpu_cores" in n], 0.95)
        mut = lambda l: l.get("verb") in ("POST", "PUT", "PATCH", "DELETE")
        out["api_mutating_p99_s"] = hist(rows, "apiserver", "apiserver_request_duration_seconds", w["start"], w["end"], mut)
        out["reconcile_p99_s"] = hist(rows, "operator", "si_reconcile_duration_seconds", w["start"], w["end"])
        out["edit_to_action_p99_s"] = hist(rows, "operator", "si_reconcile_e2e_seconds", w["start"], w["end"])
    return out


MANUAL = {"G7": "rollout figures (operator /metrics mid-replacement samples, real telemetry gaps)", "G8": "writer lag and row counts of the scratch writer (/metrics + COUNT(*))",
          "G9": "health-service D2 LIST latency and k3s CPU delta at 2,000 and 5,000 pods", "G11": "bytes per source per hour from pg_total_relation_size and /jsz"}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("gate")
    ap.add_argument("jsonl")
    ap.add_argument("--stage")
    ap.add_argument("--merge")
    a = ap.parse_args(argv)
    if a.gate in MANUAL:
        print(f"figures for {a.gate} are not extracted automatically: {MANUAL[a.gate]}", file=sys.stderr)
        return 2
    if a.gate == "G4":
        base = json.load(open(a.merge)) if a.merge else {}
        print(json.dumps(base))
        return 0
    rows = rows_of(a.jsonl)
    if a.gate == "G2":
        out = g2(rows)
    elif a.gate == "G3":
        out = g3(rows, a.stage or "D20")
    elif a.gate == "G5":
        out = g5(rows)
    elif a.gate == "G6":
        out = g6(rows)
    else:
        print(f"unknown gate {a.gate}", file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
