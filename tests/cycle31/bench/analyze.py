#!/usr/bin/env python3
"""Summarise bench.py JSON files. usage: analyze.py <results_dir> <benchmark prefix e.g. B1a> -> JSON summary per run + markdown tables."""
import glob, json, os, statistics as st, sys

d, prefix = sys.argv[1], sys.argv[2]


def pct(v, p):
    v = sorted(x for x in v if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def summ(path):
    r = json.load(open(path))
    t0, t1 = r["t0"], r["t1"]
    dt = t1["t"] - t0["t"]
    o = {"label": r["label"], "mode": r["mode"], "dt_s": round(dt, 1)}
    c0, c1 = t0["cpu"], t1["cpu"]
    o["cpu_cores"] = round((c1["usage_usec"] - c0["usage_usec"]) / 1e6 / dt, 4)
    o["cpu_user_cores"] = round((c1["user_usec"] - c0["user_usec"]) / 1e6 / dt, 4)
    o["cpu_sys_cores"] = round((c1["system_usec"] - c0["system_usec"]) / 1e6 / dt, 4)
    mem = [s["mem"] for s in r["samples"] if s.get("mem")]
    o["mem_mean_mb"] = round(st.mean(mem) / 1e6, 1) if mem else None
    o["mem_max_mb"] = round(max(mem) / 1e6, 1) if mem else None
    o["mem_anon_t1_mb"] = round(t1["mem_stat_anon"] / 1e6, 1)
    o["pids_t1"] = t1["pids"]
    for k in ("InErrors", "RcvbufErrors", "InDatagrams", "NoPorts"):
        o["udp_" + k] = t1["udp"][k] - t0["udp"][k]
    hb = t1["host"]["busy_ticks"] - t0["host"]["busy_ticks"]
    o["host_busy_cores"] = round(hb / 100 / dt, 2)
    o["foreign_busy_cores"] = round(o["host_busy_cores"] - o["cpu_cores"], 2)
    o["load_t0"] = t0["load"]; o["load_t1"] = t1["load"]
    if t0.get("nic") and t1.get("nic"):
        o["nic_rx_mbps"] = round((t1["nic"]["rx_bytes"] - t0["nic"]["rx_bytes"]) * 8 / dt / 1e6, 1)
        o["nic_rx_drop"] = t1["nic"]["rx_drop"] - t0["nic"]["rx_drop"]
        o["nic_rx_errs"] = t1["nic"]["rx_errs"] - t0["nic"]["rx_errs"]
    rt = {}
    for k in t1["rt"]:
        a, b = t0["rt"].get(k, {"ticks": 0}), t1["rt"][k]
        rt[k] = {"cpu_cores": round((b["ticks"] - a["ticks"]) / 100 / dt, 4), "rss_mb": round(b["rss"] / 1e6, 1), "n": b["n"]}
    o["runtime"] = rt
    ds0 = {k: v for k, v in r["docker_stats_t0"].items() if not k.startswith("si-c31")}
    ds1 = {k: v for k, v in r["docker_stats_t1"].items() if not k.startswith("si-c31")}
    o["foreign_containers_cpu_pct_t0"] = round(sum(ds0.values()), 1) if ds0 and "error" not in ds0 else None
    o["foreign_containers_cpu_pct_t1"] = round(sum(ds1.values()), 1) if ds1 and "error" not in ds1 else None
    if r.get("idle"):
        return o
    rows = [s["rows"] for s in r["samples"] if "rows" in s]
    ids = list(r["rows1"])
    per = {}
    for sid in ids:
        bps = [x[sid]["bps"] for x in rows if sid in x and x[sid]["bps"]]
        a, b = r["rows0"].get(sid, {}), r["rows1"][sid]
        srt = r["srt"].get(sid, {})
        conn = srt.get("connection") or {}
        rtt = srt.get("rtt_ms") or {}
        per[sid] = {"mbps": round(st.mean(bps) / 1e6, 4) if bps else None,
                    "cc": (b["cc"] or 0) - (a.get("cc") or 0), "sync": (b["sync"] or 0) - (a.get("sync") or 0),
                    "tei": (b["tei"] or 0) - (a.get("tei") or 0), "sock_drops": b["sock_drops"],
                    "reconnects": b["reconnects"], "restarts": b["restarts"], "tdrops": b["tdrops"],
                    "lost": conn.get("packetsLost"), "dropped": conn.get("packetsDropped"), "retrans": conn.get("packetsRetransmitted"),
                    "belated": conn.get("packetsBelated"), "pkts": conn.get("packets"),
                    "rtt_avg": rtt.get("avg"), "rtt_max": rtt.get("max"), "status": b["status"]}
    o["per_input"] = per
    o["n_inputs"] = len(ids)
    o["n_running"] = sum(1 for v in per.values() if v["status"] == "running")
    mb = [v["mbps"] for v in per.values() if v["mbps"]]
    o["mean_mbps_sum"] = round(sum(mb), 2)
    for k in ("cc", "sync", "tei", "sock_drops", "reconnects", "restarts", "tdrops", "lost", "dropped", "retrans", "belated"):
        o["sum_" + k] = sum((v[k] or 0) for v in per.values())
    rttavg = [v["rtt_avg"] for v in per.values() if v["rtt_avg"] is not None]
    o["rtt_avg_mean_ms"] = round(st.mean(rttavg), 3) if rttavg else None
    o["rtt_max_ms"] = max((v["rtt_max"] or 0) for v in per.values())
    lag = [x[s]["lag"] for x in rows for s in x if x[s]["lag"] is not None]
    o["lag_samples"] = len(lag)
    o["lag_p50"] = pct(lag, 50); o["lag_p99"] = pct(lag, 99)
    sint = [x[s]["sint"] for x in rows for s in x if x[s]["sint"]]
    o["sample_interval_p50"] = round(pct(sint, 50), 4); o["sample_interval_p99"] = round(pct(sint, 99), 4); o["sample_interval_max"] = round(max(sint), 4)
    la = [x[s]["loop_age"] for x in rows for s in x if x[s]["loop_age"] is not None]
    o["loop_age_p50_ms"] = round(pct(la, 50) * 1000, 1); o["loop_age_p99_ms"] = round(pct(la, 99) * 1000, 1); o["loop_age_max_ms"] = round(max(la) * 1000, 1)
    sa = [x[s]["snap_age"] for x in rows for s in x if x[s]["snap_age"] is not None]
    o["snap_age_p99_s"] = round(pct(sa, 99), 3) if sa else None
    sm = [s["status_ms"] for s in r["samples"] if s.get("status_ms")]
    o["status_ms_p50"] = round(pct(sm, 50), 1); o["status_ms_p99"] = round(pct(sm, 99), 1)
    hm = [s["health_ms"] for s in r["samples"] if s.get("health_ms")]
    o["health_ms_p50"] = round(pct(hm, 50), 1) if hm else None
    rc = [x["cpu_percent"] for h in r["health"] for x in (h["receivers"] or []) if x.get("cpu_percent") is not None]
    o["receiver_cpu_pct_mean"] = round(st.mean(rc), 2) if rc else None
    o["errors"] = sum(1 for s in r["samples"] if "error" in s)
    return o


if __name__ == "__main__":
    out = {}
    for p in sorted(glob.glob(f"{d}/{prefix}-*/{prefix}-*.json")):
        s = summ(p)
        out[s["label"]] = s
    json.dump(out, open(f"{d}/summary-{prefix}.json", "w"), indent=1)
    cols = ["dt_s", "cpu_cores", "cpu_user_cores", "cpu_sys_cores", "mem_mean_mb", "mem_max_mb", "udp_InErrors", "udp_RcvbufErrors", "host_busy_cores",
            "foreign_busy_cores", "n_running", "mean_mbps_sum", "nic_rx_mbps", "sum_cc", "sum_sync", "sum_tei", "sum_sock_drops", "sum_reconnects",
            "sum_restarts", "sum_lost", "sum_dropped", "sum_retrans", "rtt_avg_mean_ms", "rtt_max_ms", "sample_interval_p99", "sample_interval_max",
            "loop_age_p99_ms", "status_ms_p50", "status_ms_p99", "receiver_cpu_pct_mean"]
    labels = list(out)
    print("| metric | " + " | ".join(labels) + " |"); print("|---|" + "---|" * len(labels))
    for c in cols:
        print(f"| {c} | " + " | ".join(str(out[l].get(c)) for l in labels) + " |")
