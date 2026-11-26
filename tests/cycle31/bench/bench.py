#!/usr/bin/env python3
"""Cycle 31 benchmark sampler (runs ON the test host 198.51.100.59, python3.9 stdlib only).
usage: bench.py <label> <mode native|docker> <port> <cgroup_dir> <warm_s> <dur_s> <outdir> [--idle]
Writes <outdir>/<label>.json: t0/t1 snapshots (cgroup cpu.stat, memory, /proc/net/snmp Udp, /proc/stat, loadavg, NIC bytes,
docker stats of foreign containers), per-10s samples, per-input final SRT stats. Read-only against the app (GET only)."""
import json, os, subprocess, sys, time, urllib.request

label, mode, port, cg, warm, dur, outdir = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], float(sys.argv[5]), float(sys.argv[6]), sys.argv[7]
IDLE = "--idle" in sys.argv
BASE = f"http://127.0.0.1:{port}"
NIC = "enp1s0f0"


def get(path, timeout=20):
    t = time.time()
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        body = r.read()
    return json.loads(body), time.time() - t


def read(p):
    try:
        return open(p).read()
    except OSError:
        return ""


def cpu_stat():
    d = {}
    for line in read(cg + "/cpu.stat").splitlines():
        k, v = line.split()
        d[k] = int(v)
    return d


def snmp_udp():
    lines = [l.split() for l in read("/proc/net/snmp").splitlines() if l.startswith("Udp:")]
    return dict(zip(lines[0][1:], map(int, lines[1][1:])))


def proc_stat():
    f = read("/proc/stat").splitlines()[0].split()[1:]
    v = list(map(int, f))
    return {"busy_ticks": sum(v) - v[3] - v[4], "total_ticks": sum(v)}


def nic():
    for l in read("/proc/net/dev").splitlines():
        if l.strip().startswith(NIC + ":"):
            x = l.split(":")[1].split()
            return {"rx_bytes": int(x[0]), "rx_packets": int(x[1]), "rx_errs": int(x[2]), "rx_drop": int(x[3])}
    return {}


def runtime_procs():
    """CPU ticks and RSS of dockerd, containerd and all containerd-shim processes (shared host: all containers' shims)."""
    out = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        comm = read(f"/proc/{pid}/comm").strip()
        if comm in ("dockerd", "containerd") or comm.startswith("containerd-shim"):
            st = read(f"/proc/{pid}/stat").rsplit(")", 1)[1].split()
            ticks = int(st[11]) + int(st[12])
            rss = 0
            for l in read(f"/proc/{pid}/status").splitlines():
                if l.startswith("VmRSS:"):
                    rss = int(l.split()[1]) * 1024
            k = comm if not comm.startswith("containerd-shim") else "shim"
            o = out.setdefault(k, {"ticks": 0, "rss": 0, "n": 0})
            o["ticks"] += ticks; o["rss"] += rss; o["n"] += 1
    return out


def docker_stats():
    try:
        r = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.CPUPerc}}"], capture_output=True, text=True, timeout=60)
        rows = {}
        for l in r.stdout.strip().splitlines():
            n, c = l.split("\t")
            rows[n] = float(c.strip("%") or 0)
        return rows
    except Exception as e:  # noqa
        return {"error": str(e)}


def snap():
    return {"t": time.time(), "cpu": cpu_stat(), "mem_current": int(read(cg + "/memory.current") or 0),
            "mem_stat_anon": next((int(l.split()[1]) for l in read(cg + "/memory.stat").splitlines() if l.startswith("anon ")), 0),
            "pids": int(read(cg + "/pids.current") or 0),
            "udp": snmp_udp(), "host": proc_stat(), "load": read("/proc/loadavg").split()[:3], "nic": nic(),
            "rt": runtime_procs(), "cg_io": read(cg + "/io.stat")[:400]}


def stream_rows(st):
    rows = {}
    for s in st["streams"]:
        m = s.get("metrics") or {}
        rows[s["id"]] = {"status": s.get("status"), "bps": m.get("bitrate_bps"), "cc": m.get("cc_errors"), "sync": m.get("sync_errors"),
                         "tei": m.get("tei_errors"), "packets": m.get("packets"), "sock_drops": s.get("socket_drops_total"),
                         "lag": m.get("receiver_lag_ms"), "sint": m.get("sample_interval_s"), "loop_age": s.get("receive_loop_age_s"),
                         "snap_age": s.get("snapshot_age_s"), "rtt": (s.get("srt") or {}).get("rtt_ms"),
                         "reconnects": s.get("reconnects"), "restarts": s.get("receiver_restarts"), "tdrops": s.get("telemetry_drops"),
                         "rcpu": s.get("receiver_cpu_percent"), "rrss": s.get("receiver_rss_bytes"), "programs": len(m.get("programs") or {})}
    return rows


def wait_up():
    for _ in range(120):
        try:
            urllib.request.urlopen(BASE + "/api/healthz", timeout=3).read(); return
        except Exception:
            time.sleep(1)
    raise SystemExit("service did not answer /api/healthz")


os.makedirs(outdir, exist_ok=True)
res = {"label": label, "mode": mode, "port": port, "cgroup": cg, "warm_s": warm, "dur_s": dur, "idle": IDLE, "samples": [], "health": []}
wait_up()
res["t_up"] = time.time()
time.sleep(warm)
res["docker_stats_t0"] = docker_stats()
res["t0"] = snap()
if not IDLE:
    st0, _ = get("/api/status"); res["rows0"] = stream_rows(st0)
t_end = res["t0"]["t"] + dur
next_health = time.time()
while time.time() < t_end:
    s = {"t": time.time(), "mem": int(read(cg + "/memory.current") or 0), "cpu_usec": cpu_stat().get("usage_usec")}
    try:
        if not IDLE:
            st, dt = get("/api/status"); s["status_ms"] = round(dt * 1000, 1); s["rows"] = stream_rows(st)
        if time.time() >= next_health:
            h, dt = get("/api/health"); next_health = time.time() + 60
            s["health_ms"] = round(dt * 1000, 1)
            res["health"].append({"t": time.time(), "receivers": h.get("receivers"), "process": h.get("process"), "inputs": h.get("inputs"),
                                  "cpu": h.get("cpu"), "ifs": [i for i in h.get("interfaces", []) if i.get("name") == NIC]})
    except Exception as e:  # noqa
        s["error"] = repr(e)
    res["samples"].append(s)
    time.sleep(max(0, 10 - (time.time() - s["t"])))
res["t1"] = snap()
res["docker_stats_t1"] = docker_stats()
if not IDLE:
    st1, _ = get("/api/status"); res["rows1"] = stream_rows(st1)
    res["srt"] = {}
    for sid in res["rows1"]:
        try:
            res["srt"][sid], _ = get(f"/api/streams/{sid}/srt")
        except Exception as e:  # noqa
            res["srt"][sid] = {"error": repr(e)}
try:
    h, _ = get("/api/health"); res["health_final_process"] = h.get("process"); res["health_final_cpu"] = h.get("cpu")
except Exception as e:  # noqa
    pass
json.dump(res, open(f"{outdir}/{label}.json", "w"))
print("done", label)
