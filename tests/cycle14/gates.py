#!/usr/bin/env python3
"""Cycle 14 gate evaluation (design docs/design/cycle14-scale-benchmark.md section 9). PURE: each gate takes the measured figures (a dict, read from the collector's summary JSON by the
shell scripts) and returns a list of (passed, text) checks. The thresholds are the design's; a missing figure is a FAIL with the text "not measured" (never a silent pass),
except where the design says the criterion is skipped without its approval (the script then does not call the gate).

    python3 tests/cycle14/gates.py <G2|G3|G4|G5|G6|G7|G8|G9|G10|G11|G12|G13> <figures.json>      prints PASS:/FAIL: lines, exit 1 on any FAIL
"""
from __future__ import annotations

import json
import sys
from typing import Any, Callable

Check = tuple[bool, str]
MiB = 2**20


def need(d: dict[str, Any], *keys: str) -> tuple[bool, str]:
    missing = [k for k in keys if d.get(k) is None]
    return (not missing, "not measured: " + ", ".join(missing))


def check(cond: bool, text: str) -> Check:
    return bool(cond), text


def g2_overhead(d: dict[str, Any]) -> list[Check]:
    """slope of (node used memory - bench RSS) over pod count <= 25 MB per pod; k3s + containerd CPU increase at H pods <= 5 % of node CPU scaled linearly to 235."""
    out: list[Check] = []
    ok, why = need(d, "mem_slope_mb_per_pod")
    out.append(check(ok and d["mem_slope_mb_per_pod"] <= 25, f"G2 memory per pod {d.get('mem_slope_mb_per_pod')} MB <= 25" if ok else "G2 " + why))
    ok, why = need(d, "cpu_increase_pct_at_h", "pods_at_h")
    if ok:
        scaled = d["cpu_increase_pct_at_h"] * 235 / max(1, d["pods_at_h"])
        out.append(check(scaled <= 5.0, f"G2 k3s+containerd CPU at {d['pods_at_h']} pods {d['cpu_increase_pct_at_h']:.2f} % of node, {scaled:.2f} % scaled to 235 <= 5"))
    else:
        out.append((False, "G2 " + why))
    if d.get("shim_pss_mb_per_pod") is None:
        out.append((False, "G2 shim PSS per pod not measured"))
    return out


def model_cpu_cores(mbps: float) -> float:
    return (75 + 9 * mbps) / 1000.0


def model_mem_bytes(mbps: float, ring_s: float = 60.0) -> float:
    return 75 * MiB + 1.06 * (mbps * 1e6 / 8 * ring_s) + 10 * MiB


def g3_density(d: dict[str, Any]) -> list[Check]:
    """At the top admitted step, 2 h: 0 socket drops, 0 CC errors not produced by the generator, receive-loop lag p99 < 50 ms; CPU and memory within 20 % of the cycle 13 model."""
    out: list[Check] = []
    ok, why = need(d, "mbps", "socket_drops", "cc_errors", "generator_cc_errors", "lag_p99_ms", "pod_cpu_cores_p50", "pod_memory_current_p95")
    if not ok:
        return [(False, "G3 " + why)]
    out.append(check(d["socket_drops"] == 0, f"G3 socket drops {d['socket_drops']} == 0"))
    extra = d["cc_errors"] - d["generator_cc_errors"]
    out.append(check(extra == 0, f"G3 CC errors not produced by the generator: {extra} == 0 (probe {d['cc_errors']}, generator {d['generator_cc_errors']})"))
    out.append(check(d["lag_p99_ms"] < 50, f"G3 receive-loop lag p99 {d['lag_p99_ms']} ms < 50"))
    cpu_model = model_cpu_cores(d["mbps"])
    pacer = d.get("pacer_cpu_cores")
    if pacer is None:
        out.append((False, "G3 pacer CPU not measured: the pod cgroup includes the pacer, which a real input does not have (subtract it)"))
        pacer = 0.0
    cpu = d["pod_cpu_cores_p50"] - pacer
    out.append(check(abs(cpu - cpu_model) <= 0.2 * cpu_model, f"G3 pod CPU {d['pod_cpu_cores_p50']:.3f} - pacer {pacer:.3f} = {cpu:.3f} cores within 20 % of the model {cpu_model:.3f}"))
    mem_model = model_mem_bytes(d["mbps"], d.get("ring_s", 60.0))
    out.append(check(abs(d["pod_memory_current_p95"] - mem_model) <= 0.2 * mem_model,
                     f"G3 pod memory {d['pod_memory_current_p95'] / MiB:.0f} MiB within 20 % of the model {mem_model / MiB:.0f} MiB"))
    out.append(check(d.get("hours", 0) >= 2.0 or d.get("top_step_hours_planned", 2.0) < 2.0, f"G3 top step held {d.get('hours')} h (>= 2 h; D50 1 h)"))
    out.append(check(d.get("sock_p99") is not None, f"G3 memory.stat sock p99 reported: {d.get('sock_p99')}"))
    return out


def g4_multicast(d: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    p = d.get("step0") or {}
    out.append(check(p.get("igmp_only_on_dummy") is True, "G4 step 0: /proc/net/igmp shows 239.255.14.x only on si-bench0"))
    ratio = p.get("phys_tx_delta_pct")
    out.append(check(ratio is not None and abs(ratio) <= 1.0, f"G4 step 0: bond0 and physical NIC TX growth within 1 % of the 60 s baseline ({ratio})"))
    out.append(check(p.get("probe_running") is True, "G4 step 0: the probe shows running at the right bitrate"))
    if not (p.get("igmp_only_on_dummy") and ratio is not None and abs(ratio) <= 1.0):
        out.append((False, "G4 step 0 failed: ABORT and L3 removal of si-bench0; the runs below are void"))
        return out
    for run in d.get("runs", []):
        out.append(check(run.get("socket_drops") == 0, f"G4 run {run.get('name')}: 0 socket drops on the bench probes"))
    any_ = d.get("softirq_core_per_50_any")
    grp = d.get("softirq_core_per_50_group")
    if any_ is None or grp is None:
        out.append((False, "G4 softirq per 50 sockets (INADDR_ANY vs group bind) not measured"))
    else:
        diff = any_ - grp
        out.append((True, f"G4 INADDR_ANY costs {diff:.3f} core per 50 sources more than group bind -> bindGroupAddress default: {'YES' if diff > 0.10 else 'no'}"))
    return out


def g5_srt(d: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    for n in (10, 50, 100):
        s = (d.get("steps") or {}).get(str(n))
        out.append(check(s is not None and s.get("socket_drops") == 0 and s.get("cc_errors_not_generator") == 0, f"G5 {n} SRT callers: 0 drops, 0 CC errors not in the generator"))
    out.append(check(d.get("delta_cpu_cores_per_pod") is not None and d.get("delta_rss_mb_per_pod") is not None, "G5 SRT delta per pod (CPU, RSS) vs loopback at 20 Mb/s reported"))
    return out


def g6_control_plane(d: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    ok, why = need(d, "time_to_running_s", "api_mutating_p99_s", "k3s_cpu_p95_cores", "reconcile_p99_s", "edit_to_action_p99_s")
    if not ok:
        return [(False, "G6 " + why)]
    out.append(check(d["time_to_running_s"] <= 300, f"G6 2,000 CRs -> Running in {d['time_to_running_s']:.0f} s <= 300"))
    out.append(check(d["api_mutating_p99_s"] < 1.0, f"G6 API mutating p99 {d['api_mutating_p99_s']} s < 1"))
    budget = d.get("cpu_budget_cores", 8.0)
    out.append(check(d["k3s_cpu_p95_cores"] < 0.5 * budget, f"G6 k3s CPU p95 {d['k3s_cpu_p95_cores']:.2f} cores < {0.5 * budget:g} (50 % of the {budget:g} core budget)"))
    out.append(check(d["reconcile_p99_s"] < 5, f"G6 operator reconcile p99 {d['reconcile_p99_s']} s < 5"))
    out.append(check(d["edit_to_action_p99_s"] < 5, f"G6 edit-to-action p99 {d['edit_to_action_p99_s']} s < 5"))
    f = d.get("failover") or {}
    out.append(check(f.get("takeover_s") is not None and f["takeover_s"] <= 20 and f.get("pod_deletions") == 0,
                     f"G6 leader failover takeover {f.get('takeover_s')} s <= 20 with {f.get('pod_deletions')} pod deletions (0)"))
    out.append(check(d.get("status_writes_per_cr_30min") is not None, f"G6 status writes per CR per 30 min reported: {d.get('status_writes_per_cr_30min')} (target 0.5)"))
    if d["reconcile_p99_s"] >= 5:
        out.append((True, "G6 NOTE: reconcile criterion failed -> Go controller-runtime fallback decision (plan 5.2)"))
    return out


def g7_rollout(d: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    c3 = d.get("c3")
    if c3 is not None:
        out.append(check(c3.get("rollout_minutes", 1e9) <= 30, f"G7 C3 1,000 sources at 5 % complete in {c3.get('rollout_minutes')} min <= 30"))
        out.append(check(c3.get("max_gap_s", 1e9) <= 5, f"G7 C3 simulated gap per source {c3.get('max_gap_s')} s <= 5"))
        out.append(check(c3.get("rollback_minutes", 1e9) <= 30, f"G7 C3 rollback in {c3.get('rollback_minutes')} min <= 30"))
    r = d.get("real")
    if r is not None:
        out.append(check(r.get("completed") is True and r.get("rollback_completed") is True, "G7 R: rollout and rollback of the real bench population complete"))
        out.append(check(r.get("max_telemetry_gap_s", 1e9) <= 5, f"G7 R: real telemetry gap {r.get('max_telemetry_gap_s')} s <= 5"))
        out.append(check(r.get("container_restarts") == 0, f"G7 R: {r.get('container_restarts')} container restarts (0)"))
        out.append(check(r.get("max_percent_mid_replacement", 100) <= 5.0, f"G7 R: never more than 5 % mid-replacement ({r.get('max_percent_mid_replacement')} %)"))
    if not out:
        out.append((False, "G7 not measured"))
    return out


def g8_telemetry(d: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    ok, why = need(d, "writer_lag_p99_s", "writer_lag_max_s", "rows_expected", "rows_stored")
    if not ok:
        return [(False, "G8 " + why)]
    out.append(check(d["writer_lag_p99_s"] < 5 and d["writer_lag_max_s"] < 5, f"G8 writer lag p99 {d['writer_lag_p99_s']} s, max {d['writer_lag_max_s']} s < 5"))
    out.append(check(d["rows_stored"] == d["rows_expected"], f"G8 lost rows: {d['rows_expected'] - d['rows_stored']} (expected {d['rows_expected']})"))
    out.append(check(d.get("bytes_per_message") is not None, f"G8 bytes per message measured: {d.get('bytes_per_message')}"))
    if d.get("bytes_per_message"):
        retention_min = 2 * 2**30 / (d["bytes_per_message"] * 2000) / 60
        out.append((True, f"G8 TELEMETRY retention at 2,000 sources with the 2 GiB cap: {retention_min:.1f} min"))
    out.append(check(d.get("kv_puts_per_s") is not None, f"G8 KV load reported: {d.get('kv_puts_per_s')} puts/s"))
    return out


def g9_health_d2(d: dict[str, Any]) -> list[Check]:
    """Rule: at 5,000 pods the 3-replica poll costing > 1 core of k3s CPU, or LIST p99 > 1 s, or c14-hs RSS > 400 MiB -> health-service must switch to watch informers."""
    out: list[Check] = []
    for pods in ("2000", "5000"):
        s = (d.get("steps") or {}).get(pods)
        out.append(check(s is not None and s.get("list_p99_s") is not None, f"G9 {pods} pods measured: LIST p99 / bytes / k3s CPU delta / c14-hs RSS"))
    s5 = (d.get("steps") or {}).get("5000")
    if s5 and any(s5.get(k) is None for k in ("list_p99_s", "k3s_cpu_delta_cores", "hs_rss_mib")):
        out.append((False, "G9 verdict needs list_p99_s, k3s_cpu_delta_cores and hs_rss_mib at 5,000 pods: not measured: " + ", ".join(k for k in ("list_p99_s", "k3s_cpu_delta_cores", "hs_rss_mib") if s5.get(k) is None)))
    elif s5:
        breach = s5["k3s_cpu_delta_cores"] > 1.0 or s5["list_p99_s"] > 1.0 or s5["hs_rss_mib"] > 400
        out.append((True, "G9 VERDICT: " + ("health-service must switch to watch informers before cycle 16" if breach else "5 s LIST polling is acceptable at 5,000 pods")))
    return out


def g10_pg_caps(d: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    for rel in ("alarm-service", "metrics-service"):
        r = (d.get("releases") or {}).get(rel)
        if r is None:
            out.append((False, f"G10 {rel} not measured"))
            continue
        cap = r["cap"]
        out.append(check(r["peak_per_pod"] <= cap, f"G10 {rel}: peak connections per pod {r['peak_per_pod']} <= cap {cap}"))
        out.append(check(r["requests"] >= 1000 and r["concurrency"] >= 40, f"G10 {rel}: {r['requests']} requests at {r['concurrency']} concurrent"))
        out.append(check(r["hung"] == 0 and r["max_503_s"] <= r["pool_timeout_s"] + 1.0, f"G10 {rel}: excess requests got 503 within the pool timeout (max {r['max_503_s']} s), {r['hung']} hung"))
        out.append(check(r.get("idle_returns_to_min") is True, f"G10 {rel}: connections fall back to min_size after max_idle"))
    w = d.get("writer_lag_during_burst_s")
    out.append(check(w is not None and w < 5, f"G10 writer lag during the burst {w} s < 5"))
    out.append(check(d.get("server_total_peak", 1e9) < 65, f"G10 server total peak {d.get('server_total_peak')} < 65"))
    return out


def g11_disk(d: dict[str, Any]) -> list[Check]:
    """bytes per source per hour compared with the plan 6.4 table; off by > 25 % -> the plan's footprint is updated."""
    out: list[Check] = []
    for key in ("samples_1s_bytes_per_source_hour", "nats_bytes_per_source_hour"):
        measured, plan = d.get(key), (d.get("plan") or {}).get(key)
        if measured is None or plan is None:
            out.append((False, f"G11 {key} not measured"))
            continue
        off = abs(measured - plan) / plan
        out.append((True, f"G11 {key}: measured {measured:.0f}, plan {plan:.0f} ({off:.0%} off) -> {'UPDATE the plan 6.4 footprint' if off > 0.25 else 'plan stands'}"))
    return out


def g12_no_impact(d: dict[str, Any]) -> list[Check]:
    return [
        check(d.get("real_source_aborts") == 0, f"G12 ABORTs caused by real-source criteria: {d.get('real_source_aborts')} (0)"),
        check(d.get("non_bench_restarts") == 0 and d.get("non_bench_ooms") == 0 and d.get("non_bench_evictions") == 0,
              f"G12 non-bench restarts/OOMs/evictions: {d.get('non_bench_restarts')}/{d.get('non_bench_ooms')}/{d.get('non_bench_evictions')} (0)"),
        check(d.get("real_kv_unexplained_gaps") == 0, f"G12 real sources' KV gaps not explained by SRT reconnects seen by legacy-core: {d.get('real_kv_unexplained_gaps')} (0)"),
        check(abs(d.get("shared_nats_delta_mib", 1e9)) <= 5, f"G12 shared NATS bytes changed by {d.get('shared_nats_delta_mib')} MiB (<= 5)"),
        check(d.get("c14_ids_in_real_tables") == 0, f"G12 c14/bench source ids in the real metrics/alarm tables: {d.get('c14_ids_in_real_tables')} (0)"),
        check(d.get("notifier_delivery_rows") == 0, f"G12 notifier delivery rows created: {d.get('notifier_delivery_rows')} (0)"),
        check(d.get("production_contacted") is False, "G12 production 192.0.2.159 not contacted"),
    ]


def g13_teardown(d: dict[str, Any]) -> list[Check]:
    out = [
        check(d.get("bench_objects_outside_namespaces") == 0, f"G13 objects labelled streaminsight.io/bench=c14 outside the two namespaces: {d.get('bench_objects_outside_namespaces')} (0)"),
        check(d.get("schemas_left") == [], f"G13 schemas c14bench_* / hs14scratch left: {d.get('schemas_left')} (none)"),
        check(d.get("bench_nats_gone") is True, "G13 bench NATS gone"),
        check(d.get("pods_delta") == 0 and abs(d.get("mem_available_delta_gib", 99)) <= 2 and abs(d.get("rootfs_delta_gb", 99)) <= 2,
              f"G13 node back to baseline (pods {d.get('pods_delta')}, MemAvailable {d.get('mem_available_delta_gib')} GiB, root-fs {d.get('rootfs_delta_gb')} GB)"),
    ]
    if d.get("level3_done"):
        out.append(check(not d.get("l3_left"), f"G13 after L3: namespaces, PriorityClass, ClusterRoles, kwok, fake nodes, si-bench0 left: {d.get('l3_left')} (none); nodes = {d.get('node_count')}"))
        out.append(check(d.get("node_count") == 1, "G13 kubectl get nodes = 1"))
    return out


GATES: dict[str, Callable[[dict[str, Any]], list[Check]]] = {
    "G2": g2_overhead, "G3": g3_density, "G4": g4_multicast, "G5": g5_srt, "G6": g6_control_plane, "G7": g7_rollout, "G8": g8_telemetry,
    "G9": g9_health_d2, "G10": g10_pg_caps, "G11": g11_disk, "G12": g12_no_impact, "G13": g13_teardown,
}


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in GATES:
        print("usage: gates.py <" + "|".join(GATES) + "> <figures.json>", file=sys.stderr)
        return 2
    with open(argv[2]) as handle:
        figures = json.load(handle)
    bad = 0
    for ok, text in GATES[argv[1]](figures):
        print(("PASS: " if ok else "FAIL: ") + text)
        bad += 0 if ok else 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
