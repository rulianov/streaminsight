#!/usr/bin/env python3
"""B3 capture (runs ON the test host, python3.9 stdlib): 120 s simultaneous record on all inputs of the running mode, then a TS check of
every capture file (sync byte, TEI, continuity counter per PID) and file sizes. usage: b3.py <label> <mode> <port> <cgroup> <outdir>"""
import json, os, sys, threading, time, urllib.request, glob

label, mode, port, cg, outdir = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5]
BASE = f"http://127.0.0.1:{port}"
CAP = "/opt/si-c31/data/captures"
DUR = 120


def req(path, data=None, timeout=30):
    r = urllib.request.Request(BASE + path, data=json.dumps(data).encode() if data is not None else None,
                               headers={"Content-Type": "application/json"} if data is not None else {})
    with urllib.request.urlopen(r, timeout=timeout) as f:
        return json.loads(f.read())


def read(p):
    try:
        return open(p).read()
    except OSError:
        return ""


def cpu_usec():
    for l in read(cg + "/cpu.stat").splitlines():
        if l.startswith("usage_usec"):
            return int(l.split()[1])


def udp():
    ls = [l.split() for l in read("/proc/net/snmp").splitlines() if l.startswith("Udp:")]
    return dict(zip(ls[0][1:], map(int, ls[1][1:])))


def rows():
    out = {}
    for s in req("/api/status")["streams"]:
        m = s.get("metrics") or {}
        out[s["id"]] = {"cc": m.get("cc_errors"), "sync": m.get("sync_errors"), "tei": m.get("tei_errors"),
                        "drops": s.get("socket_drops_total"), "restarts": s.get("receiver_restarts"), "reconnects": s.get("reconnects"),
                        "recording": s.get("recording"), "tdrops": s.get("telemetry_drops"), "bps": m.get("bitrate_bps")}
    return out


def scan(path):
    n = bad_sync = tei = cc_err = 0
    last = {}
    with open(path, "rb") as f:
        while True:
            buf = f.read(188 * 20000)
            if not buf:
                break
            for i in range(0, len(buf) - 187, 188):
                p = buf[i:i + 4]
                n += 1
                if p[0] != 0x47:
                    bad_sync += 1
                    continue
                if p[1] & 0x80:
                    tei += 1
                pid = ((p[1] & 0x1F) << 8) | p[2]
                if pid == 0x1FFF:
                    continue
                afc = (p[3] >> 4) & 3
                cc = p[3] & 15
                if afc & 1:
                    prev = last.get(pid)
                    if prev is not None and cc != prev and cc != (prev + 1) & 15:
                        cc_err += 1
                    last[pid] = cc
    return {"packets": n, "sync_bad": bad_sync, "tei": tei, "cc_err": cc_err}


for _ in range(120):
    try:
        urllib.request.urlopen(BASE + "/api/healthz", timeout=3).read(); break
    except Exception:
        time.sleep(1)
time.sleep(60)
ids = list(rows())
res = {"label": label, "mode": mode, "dur_s": DUR, "n_inputs": len(ids), "ids": ids}
res["rows0"] = rows(); res["udp0"] = udp(); res["cpu0"] = cpu_usec(); res["t0"] = time.time()
errors = {}


def go(sid):
    try:
        errors[sid] = req("/api/capture", {"stream_id": sid, "mode": "record", "duration_s": DUR, "analyze": False})
    except Exception as e:  # noqa
        errors[sid] = {"error": repr(e)}


ths = [threading.Thread(target=go, args=(s,)) for s in ids]
t_start = time.time()
[t.start() for t in ths]; [t.join() for t in ths]
res["start_calls_s"] = round(time.time() - t_start, 3)
res["start_results"] = {k: ({"error": v["error"]} if "error" in v else {"path": v.get("path")}) for k, v in errors.items()}
time.sleep(DUR + 3)
for _ in range(60):
    r = rows()
    if not any(v["recording"] for v in r.values()):
        break
    time.sleep(2)
res["t1"] = time.time(); res["cpu1"] = cpu_usec(); res["udp1"] = udp(); res["rows1"] = rows()
files = sorted(glob.glob(CAP + "/**/*.ts", recursive=True))
res["files"] = {}
for f in files:
    st = os.stat(f)
    res["files"][os.path.basename(f)] = {"bytes": st.st_size, "mb_s": round(st.st_size / DUR / 1e6, 3)}
res["total_bytes"] = sum(v["bytes"] for v in res["files"].values())
res["total_mb_s"] = round(res["total_bytes"] / DUR / 1e6, 3)
res["scan"] = {os.path.basename(f): scan(f) for f in files}
for f in files:
    os.remove(f)
json.dump(res, open(f"{outdir}/{label}.json", "w"), indent=1)
print("done", label, len(files), "files", res["total_bytes"])
