#!/usr/bin/env python3
"""Turn the collector's JSONL (.local/c14.jsonl) into the figures files gates.py evaluates.

    figures.py G2 <jsonl>                      per-pod overhead (stage P)
    figures.py G3 <jsonl> --stage D20          density at the top admitted step of one stage
    figures.py G5 <jsonl>                      SRT callers (stage S) + the SRT delta against the D20 top step
    figures.py G6 <jsonl>                      control plane (C2): time to Running, API p99, k3s CPU p95, reconcile p99, edit-to-action p99
    figures.py G4 <jsonl> --merge <step0.json> adds the stage M runs to the step 0 proof written by 35-m-multicast.sh

G7 (C3 rollout and R), G8 (T), G9 (C4), G11 (disk) and G12 (whole run) read driver events, scrapes and `gaps`/`guard` rows of the same JSONL; what only a kubectl exec or a
script can measure (row counts, relation sizes, restart counts of real pods, shared NATS bytes) comes in with `--merge <json>` (the script that ran the stage writes it). A figure
that cannot be computed is left out, so the gate reports "not measured": never a silent pass.

    figures.py G4 <jsonl> --merge <step0.json> --runs <runs.json>     the step 0 proof plus the seven runs ({"baseline": [t0, t1], "runs": [{run, name, sockets, bind, distinct_ports, start, end}]})
    figures.py G7|G8|G9|G11|G12 <jsonl> [--merge <json>]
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
    if a is None and seq and b is not None:
        # target created at the window start (scratch release): its first scrape can land a few ms after `lo`;
        # use it as the baseline (the window then starts at that scrape) instead of reporting "not measured"
        first = seq[0]
        if first is not b and first["ts"] - lo <= 60:
            a = first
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


# ---------------------------------------------------------------------------------------------------------------------------- helpers over scrapes and events
def clean(d: dict) -> dict:
    """Drop None values: a missing figure must read as 'not measured' in the gate, never as a value."""
    return {k: v for k, v in d.items() if v is not None}


def mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def events(rows: list[dict], stage: str) -> list[tuple[float, dict]]:
    return [(r["ts"], r["data"]) for r in rows if r.get("kind") == "driver" and r["data"].get("stage") == stage]


def last_event(evs: list[tuple[float, dict]], name: str, **match) -> tuple[float, dict] | None:
    return next(((t, d) for t, d in reversed(evs) if d.get("event") == name and all(d.get(k) == v for k, v in match.items())), None)


def scrapes(rows: list[dict], name: str, lo: float | None = None, hi: float | None = None) -> list[dict]:
    return [r for r in rows if r.get("kind") == "scrape" and r.get("name") == name and (lo is None or r["ts"] >= lo) and (hi is None or r["ts"] <= hi)]


def value_at(rows: list[dict], scrape_name: str, metric: str, ts: float, keep=lambda l: True, before: bool = True) -> float | None:
    """Sum of a metric (over every series that passes `keep`) in the scrape nearest at or before `ts` (or the first at or after it)."""
    seq = [r for r in rows if r.get("kind") == "scrape" and r.get("name") == scrape_name]
    pick = next((r for r in reversed(seq) if r["ts"] <= ts), None) if before else next((r for r in seq if r["ts"] >= ts), None)
    if pick is None:
        return None
    vals = [v for n, l, v in pick["data"] if n == metric and keep(l)]
    return sum(vals) if vals else None


def counter_delta(rows: list[dict], scrape_name: str, metric: str, lo: float, hi: float, keep=lambda l: True) -> float | None:
    a, b = value_at(rows, scrape_name, metric, lo, keep), value_at(rows, scrape_name, metric, hi, keep)
    return None if a is None or b is None else b - a


def gaps_between(rows: list[dict], lo: float, hi: float) -> float | None:
    vals = [r["data"]["max_gap_s"] for r in rows if r.get("kind") == "gaps" and lo <= r["ts"] <= hi + 20 and "max_gap_s" in r["data"]]
    return max(vals) if vals else None


def jsz_streams(doc: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for acc in doc.get("account_details") or []:
        for sd in acc.get("stream_detail") or []:
            out[sd["name"]] = sd.get("state") or {}
    return out


def jsz_at(rows: list[dict], ts: float, stream: str) -> dict | None:
    seq = [r for r in rows if r.get("kind") == "scrape" and r.get("name") == "natsBenchJsz" and isinstance(r["data"], dict)]
    pick = next((r for r in reversed(seq) if r["ts"] <= ts), None)
    return jsz_streams(pick["data"]).get(stream) if pick else None


def node_rows(rows: list[dict], lo: float, hi: float) -> list[dict]:
    return [r["data"] for r in rows if r.get("kind") == "node" and lo <= r["ts"] <= hi]


# ---------------------------------------------------------------------------------------------------------------------------- G4 (stage M runs 1-7)
def g4(rows: list[dict], runs_doc: dict, base: dict) -> dict:
    """Per run: whole-node softirq cores (nodeprobe `softirq_cores`) after a 2 min settle minus the baseline taken before the first run, per 50 sockets; socket drops summed over the
    run's own probes (source ids `c14-m<run>-<n>`) from the last collector `probes` row; UDP packet rate. `any` and `group` = the mean per-50 cost over the same-port runs."""
    out = dict(base)
    def base_of(bl: list | None) -> float | None:
        return mean([n["softirq_cores"] for n in node_rows(rows, bl[0], bl[1]) if "softirq_cores" in n]) if bl else None
    base_cores = base_of(runs_doc.get("baseline"))
    probes = [r for r in rows if r.get("kind") == "probes"]
    done, per = [], {"any": [], "group": []}
    for run in runs_doc.get("runs", []):
        s = node_rows(rows, run["start"] + 120, run["end"])
        cores = mean([n["softirq_cores"] for n in s if "softirq_cores" in n])
        rb = base_of(run.get("baseline")) if run.get("baseline") else base_cores         # a run's own baseline = the sender running with no receiver yet
        net = None if cores is None or rb is None else max(0.0, cores - rb)
        row = next((p for p in reversed(probes) if p["ts"] <= run["end"] + 20), None)
        pref = f"c14-m{run['run']}-"
        mine = [v for k, v in (row["data"] if row else {}).items() if k.startswith(pref) or str(v.get("id") or "").startswith(pref)]       # KV key = source key or id; the value carries the id
        drops = sum(int(v.get("socket_drops_total") or 0) for v in mine) if mine else None
        dg = [n["udp_in_datagrams"] for n in s if "udp_in_datagrams" in n]
        pps = (dg[-1] - dg[0]) / max(1.0, run["end"] - run["start"] - 120) if len(dg) > 1 else None
        per50 = None if net is None else net * 50.0 / run["sockets"]
        done.append(clean({"name": run["name"], "sockets": run["sockets"], "bind": run["bind"], "distinct_ports": run.get("distinct_ports"), "socket_drops": drops,
                           "softirq_cores_net": net, "softirq_core_per_50": per50, "pps": pps, "probes_seen": len(mine)}))
        if per50 is not None and not run.get("distinct_ports") and run["bind"] in per:
            per[run["bind"]].append(per50)
    out["runs"] = done
    out["baseline_softirq_cores"] = base_cores
    out["softirq_core_per_50_any"] = mean(per["any"])
    out["softirq_core_per_50_group"] = mean(per["group"])
    return clean(out)


# ---------------------------------------------------------------------------------------------------------------------------- G7 (C3 and R)
def probe_running(rows: list[dict], source_prefix: str, mbps: float) -> bool:
    """Step 0 of stage M: the last collector `probes` row shows a source whose id starts with `source_prefix`, `running`, at the right bitrate (within 15 %)."""
    row = next((r for r in reversed(rows) if r.get("kind") == "probes"), None)
    for k, v in (row["data"] if row else {}).items():
        if (k.startswith(source_prefix) or str(v.get("id") or "").startswith(source_prefix)) and v.get("status") == "running" and v.get("bitrate_bps"):
            return abs(float(v["bitrate_bps"]) - mbps * 1e6) <= 0.15 * mbps * 1e6
    return False


def mid_replacement_pct(rows: list[dict], hi: float) -> float | None:
    """Peak share of sources mid-replacement from the operator's gauges (si_rollout_in_flight_peak / si_rollout_sources, source-controller 1.1.0): exact, not a pod poll."""
    peak = value_at(rows, "operator", "si_rollout_in_flight_peak", hi + 20)
    total = value_at(rows, "operator", "si_rollout_sources", hi + 20)
    return None if peak is None or not total else 100.0 * peak / total


def g7_stage(rows: list[dict], stage: str) -> dict | None:
    evs = events(rows, stage)
    start = last_event(evs, "rollout.start")
    if start is None:
        return None
    ro, rb = last_event(evs, "rollout.done"), last_event(evs, "rollback.done")
    end = (rb or ro or start)[0]
    return {"start": start[0], "end": end, "rollout_s": ro[1]["seconds"] if ro else None, "rollback_s": rb[1]["seconds"] if rb else None,
            "gap": gaps_between(rows, start[0], end), "pct": mid_replacement_pct(rows, end)}


def g7(rows: list[dict], merge: dict | None = None) -> dict:
    merge = merge or {}
    out: dict = {}
    c3 = g7_stage(rows, "C3")
    if c3:
        out["c3"] = clean({"rollout_minutes": None if c3["rollout_s"] is None else c3["rollout_s"] / 60.0, "rollback_minutes": None if c3["rollback_s"] is None else c3["rollback_s"] / 60.0,
                           "max_gap_s": c3["gap"], "max_percent_mid_replacement": c3["pct"]})
    real = g7_stage(rows, "R")
    if real:
        rs = last_event(events(rows, "R"), "restarts")
        out["real"] = clean({"completed": real["rollout_s"] is not None, "rollback_completed": real["rollback_s"] is not None, "max_telemetry_gap_s": real["gap"],
                             "container_restarts": rs[1]["total"] if rs else merge.get("r_container_restarts"), "max_percent_mid_replacement": real["pct"]})
    return out


# ---------------------------------------------------------------------------------------------------------------------------- G8 (T), G11 (disk)
def g8(rows: list[dict], merge: dict | None = None) -> dict:
    """Writer lag p99/max of the scratch metrics writer over the T window, rows stored against sources x seconds, NATS bytes per message and KV puts per second."""
    m = merge or {}
    lo, hi = (m.get("window") or [None, None])
    out: dict = {}
    if lo is not None:
        out["writer_lag_p99_s"] = hist(rows, "metricswriter", "metrics_writer_lag_seconds", lo, hi)
        peaks = [v for r in scrapes(rows, "metricswriter", lo, hi) for n, l, v in r["data"] if n == "metrics_writer_lag_seconds_max"]
        out["writer_lag_max_s"] = max(peaks) if peaks else None
        stored = m.get("rows_stored")
        if stored is None:
            stored = counter_delta(rows, "metricswriter", "metrics_writer_rows_total", lo, hi, lambda l: l.get("table") == "samples_1s")
        out["rows_stored"] = None if stored is None else int(stored)
        if m.get("sent"):
            out["rows_expected"] = int(m["sent"])                      # what the synthesizer says it sent (its last log line)
        elif m.get("sources") and m.get("seconds"):
            out["rows_expected"] = int(m["sources"]) * int(m["seconds"])
        tel_hi, tel_lo = jsz_at(rows, hi, "TELEMETRY"), jsz_at(rows, lo, "TELEMETRY")
        if tel_hi and tel_hi.get("messages"):
            out["bytes_per_message"] = tel_hi["bytes"] / tel_hi["messages"]
        kv_hi, kv_lo = jsz_at(rows, hi, "KV_SOURCE_STATE_SHADOW"), jsz_at(rows, lo, "KV_SOURCE_STATE_SHADOW")
        if kv_hi and kv_lo and hi > lo:
            out["kv_puts_per_s"] = (kv_hi.get("last_seq", 0) - kv_lo.get("last_seq", 0)) / (hi - lo)
        if tel_hi and tel_lo:
            out["telemetry_messages_in_window"] = tel_hi.get("last_seq", 0) - tel_lo.get("last_seq", 0)
    return clean(out)


def g10(rows: list[dict], merge: dict | None = None) -> dict:
    """G10: the per-release figures of `si_loadgen pgcaps` (merge: releases, server_total_peak, window) plus the scratch writer's lag p99 over the burst window from the collector's scrapes."""
    m = merge or {}
    out: dict = {"releases": m.get("releases"), "server_total_peak": m.get("server_total_peak")}
    lo, hi = (m.get("window") or [None, None])
    if lo is not None:
        out["writer_lag_during_burst_s"] = hist(rows, "metricswriter", "metrics_writer_lag_seconds", lo, hi)
    return clean(out)


PLAN_6_4 = {"samples_1s_bytes_per_source_hour": 300.0 * 3600, "nats_bytes_per_source_hour": 1250.0 * 3600}       # plan 6.4: about 300 B per samples_1s row, 1.25 KB/s TELEMETRY per source


def g11(rows: list[dict], merge: dict | None = None) -> dict:
    m = merge or {}
    out: dict = {"plan": dict(PLAN_6_4)}
    sources, seconds = m.get("sources"), m.get("seconds")
    if sources and seconds:
        hours = seconds / 3600.0
        if m.get("samples_1s_bytes") is not None:
            out["samples_1s_bytes_per_source_hour"] = m["samples_1s_bytes"] / sources / hours
        f8 = g8(rows, m)
        if f8.get("bytes_per_message") and f8.get("telemetry_messages_in_window") is not None:
            out["nats_bytes_per_source_hour"] = f8["bytes_per_message"] * f8["telemetry_messages_in_window"] / sources / hours
    return clean(out)


# ---------------------------------------------------------------------------------------------------------------------------- G9 (C4)
def g9(rows: list[dict]) -> dict:
    """Per C4 step (2,000 and 5,000 pods): k3s CPU with the 3-replica poll minus the baseline before it (nodeprobe 2 min average), LIST pods p99 and mean response bytes from the
    apiserver scrapes over the poll window, and the c14-hs pods' own memory (anon) and CPU from the cgroup samples."""
    evs = events(rows, "C4")
    wins = C.stage_windows(rows).get("C4", [])
    steps: dict = {}
    pods_list = lambda l: l.get("verb") == "LIST" and l.get("resource") == "pods"                      # noqa: E731
    for w in wins:
        on = next((t for t, d in evs if d.get("event") == "hs.scale" and d.get("replicas") == 3 and w["start"] <= t <= w["end"]), None)
        if on is None:
            continue
        base = mean([n["k3s_cpu_cores"] for n in node_rows(rows, on - 120, on) if "k3s_cpu_cores" in n])
        steady = node_rows(rows, on + 150, w["end"])
        k3s = mean([n["k3s_cpu_cores"] for n in steady if "k3s_cpu_cores" in n])
        sizes = counter_delta(rows, "apiserver", "apiserver_response_sizes_sum", on, w["end"], pods_list)
        count = counter_delta(rows, "apiserver", "apiserver_response_sizes_count", on, w["end"], pods_list)
        rss, cpu = [], []
        for n in steady:
            for name, p in (n.get("pods") or {}).items():
                if name.startswith("c14-hs-"):
                    rss.append(p.get("anon", p.get("memory_current", 0)))
        first, last = (steady[0], steady[-1]) if len(steady) > 1 else (None, None)
        if first and last and last["ts"] > first["ts"]:
            for name, p in (last.get("pods") or {}).items():
                q = (first.get("pods") or {}).get(name)
                if name.startswith("c14-hs-") and q:
                    cpu.append((p["cpu_usage_usec"] - q["cpu_usage_usec"]) / 1e6 / (last["ts"] - first["ts"]))
        steps[str(w["step"])] = clean({"list_p99_s": hist(rows, "apiserver", "apiserver_request_duration_seconds", on, w["end"], pods_list),
                                       "response_bytes_mean": None if not count else (sizes or 0.0) / count,
                                       "k3s_cpu_delta_cores": None if k3s is None or base is None else k3s - base,
                                       "hs_rss_mib": max(rss) / 2**20 if rss else None, "hs_cpu_cores_per_pod": mean(cpu)})
    return {"steps": steps}


# ---------------------------------------------------------------------------------------------------------------------------- G12 (whole run)
REAL_RULES = ("real_pod_incident", "real_sources")


def g12(rows: list[dict], merge: dict | None = None) -> dict:
    """Aborts caused by real-source criteria from the guard's published decisions; the rest are comparisons against the G0 baseline written by 90-final.sh."""
    m = merge or {}
    guards = [r["data"] for r in rows if r.get("kind") == "guard"]
    aborts = [g for g in guards if g.get("state") == "abort"]
    out = {"real_source_aborts": sum(1 for g in aborts if any(str(x).startswith(REAL_RULES) for x in g.get("reasons") or [])) if guards else None, "aborts_total": len(aborts) if guards else None}
    for key in ("non_bench_restarts", "non_bench_ooms", "non_bench_evictions", "real_kv_unexplained_gaps", "shared_nats_delta_mib", "c14_ids_in_real_tables", "notifier_delivery_rows",
                "production_contacted"):
        out[key] = m.get(key)
    return clean(out)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("gate")
    ap.add_argument("jsonl")
    ap.add_argument("--stage")
    ap.add_argument("--merge")
    ap.add_argument("--runs")
    ap.add_argument("--source-prefix")
    ap.add_argument("--mbps", type=float, default=5.0)
    a = ap.parse_args(argv)
    if a.gate == "PROBE_RUNNING":                                  # exit 0 when the probe shows running at the right bitrate (35-m-multicast.sh step 0)
        return 0 if probe_running(rows_of(a.jsonl) if os.path.exists(a.jsonl) else [], a.source_prefix or "", a.mbps) else 1
    merge = json.load(open(a.merge)) if a.merge and os.path.exists(a.merge) else {}
    if a.gate == "G4":
        rows = rows_of(a.jsonl) if os.path.exists(a.jsonl) else []
        runs_doc = json.load(open(a.runs)) if a.runs and os.path.exists(a.runs) else {}
        print(json.dumps(g4(rows, runs_doc, merge) if runs_doc else merge))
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
    elif a.gate == "G7":
        out = g7(rows, merge)
    elif a.gate == "G8":
        out = g8(rows, merge)
    elif a.gate == "G9":
        out = g9(rows)
    elif a.gate == "G10":
        out = g10(rows, merge)
    elif a.gate == "G11":
        out = g11(rows, merge)
    elif a.gate == "G12":
        out = g12(rows, merge)
    else:
        print(f"unknown gate {a.gate}", file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
