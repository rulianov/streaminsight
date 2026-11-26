#!/usr/bin/env python3
"""Markdown tables (A1 native, B1 docker, A2 native, B2 docker) from analyze.py summaries. usage: tables.py <results_dir> <B1a|B1c28|B1c36|B5>"""
import json, statistics as st, sys

d, bm = sys.argv[1], sys.argv[2]
S = json.load(open(f"{d}/summary-{bm}.json"))
reps = sorted({k.rsplit("-", 1)[1][1:] for k in S})
order = [f"{bm}-{m}{r}" for r in reps for m in "AB"]
nat, dock = [S[f"{bm}-A{r}"] for r in reps], [S[f"{bm}-B{r}"] for r in reps]


def row(name, key, fmt="{:.4g}", diff=True, get=None):
    g = get or (lambda r: r.get(key))
    vals = [g(S[l]) for l in order]
    if any(v is None for v in vals):
        print(f"| {name} | " + " | ".join("n/a" if v is None else fmt.format(v) for v in vals) + " | | | | |")
        return
    n = [g(r) for r in nat]; k = [g(r) for r in dock]
    mn, mk = st.mean(n), st.mean(k)
    dp = (mk - mn) / mn * 100 if mn else float("nan")
    sp_n = (max(n) - min(n)) / mn * 100 if mn else 0
    sp_k = (max(k) - min(k)) / mk * 100 if mk else 0
    print(f"| {name} | " + " | ".join(fmt.format(v) for v in vals) + f" | {fmt.format(mn)} | {fmt.format(mk)} | {dp:+.1f} % | {sp_n:.1f} / {sp_k:.1f} % |")


hdr = [f"{'native' if m == 'A' else 'docker'} {m}{r}" for r in reps for m in "AB"]
print("| metric | " + " | ".join(hdr) + " | native mean | docker mean | docker vs native | range N / D |")
print("|---|" + "---|" * (len(hdr) + 4))
row("service cgroup CPU (cores)", "cpu_cores", "{:.4f}")
row("  user (cores)", "cpu_user_cores", "{:.4f}")
row("  system (cores)", "cpu_sys_cores", "{:.4f}")
row("memory.current mean (MB)", "mem_mean_mb", "{:.0f}")
row("memory.current max sampled (MB)", "mem_max_mb", "{:.0f}")
row("udp InErrors delta", "udp_InErrors", "{:.0f}")
row("udp RcvbufErrors delta", "udp_RcvbufErrors", "{:.0f}")
row("host busy (cores, all processes)", "host_busy_cores", "{:.2f}")
row("foreign busy (host minus service, cores)", "foreign_busy_cores", "{:.2f}")
if bm != "B5":
    row("inputs running / configured", "n_running", "{:.0f}")
    row("sum of mean bitrates (Mb/s)", "mean_mbps_sum", "{:.2f}")
    row("NIC rx (Mb/s)", "nic_rx_mbps", "{:.1f}")
    row("socket_drops_total (sum)", "sum_sock_drops", "{:.0f}")
    row("CC errors (sum, window)", "sum_cc", "{:.0f}")
    row("sync + TEI errors (sum)", "sum_sync", "{:.0f}", get=lambda r: r["sum_sync"] + r["sum_tei"])
    row("receiver reconnects + restarts", "sum_reconnects", "{:.0f}", get=lambda r: r["sum_reconnects"] + r["sum_restarts"])
    row("SRT pktRcvLoss (sum, whole connection)", "sum_lost", "{:.0f}")
    row("SRT pktRcvDrop (sum)", "sum_dropped", "{:.0f}")
    row("SRT retransmitted (sum)", "sum_retrans", "{:.0f}")
    row("SRT msRTT mean of per-input avg (ms)", "rtt_avg_mean_ms", "{:.3f}")
    row("SRT msRTT max (ms)", "rtt_max_ms", "{:.1f}")
    row("receiver sample interval p99 (s)", "sample_interval_p99", "{:.4f}")
    row("receiver sample interval max (s)", "sample_interval_max", "{:.4f}")
    row("receive_loop_age p99 (ms)", "loop_age_p99_ms", "{:.1f}")
    row("receiver_lag_ms samples (null for srt-live-transmit)", "lag_samples", "{:.0f}")
    row("GET /api/status p50 (ms, in-host sampler)", "status_ms_p50", "{:.1f}")
    row("GET /api/status p99 (ms)", "status_ms_p99", "{:.1f}")
    row("receiver process CPU mean (% of one core, per input)", "receiver_cpu_pct_mean", "{:.2f}")
    # per input bitrate agreement
    ids = nat[0]["per_input"].keys()
    worst = 0.0
    for i in ids:
        a = st.mean([r["per_input"][i]["mbps"] for r in nat]); b = st.mean([r["per_input"][i]["mbps"] for r in dock])
        worst = max(worst, abs(b - a) / a * 100)
    print(f"\nPer-input mean bitrate, docker vs native: worst relative difference {worst:.3f} % over {len(list(ids))} inputs (criterion 0.1 %).")
    # CC per input-hour
    hours = nat[0]["n_inputs"] * nat[0]["dt_s"] / 3600
    cn = [r["sum_cc"] / hours for r in nat]; ck = [r["sum_cc"] / hours for r in dock]
    f2 = lambda v: " / ".join(f"{x:.2f}" for x in v)
    print(f"CC errors per input-hour: native {f2(cn)} (mean {st.mean(cn):.2f}), docker {f2(ck)} (mean {st.mean(ck):.2f}); "
          f"allowed docker <= native + max(2, 3 %) = {st.mean(cn) + max(2, 0.03 * st.mean(cn)):.2f}.")
else:
    for k in ("dockerd", "containerd", "shim"):
        row(f"{k} CPU (cores, all containers on the host)", None, "{:.4f}", get=lambda r, k=k: r["runtime"][k]["cpu_cores"])
        row(f"{k} RSS (MB)", None, "{:.1f}", get=lambda r, k=k: r["runtime"][k]["rss_mb"])
