"""R2 resource sampler (runs as Pod `cycle12-r2`, hostPID, hostPath /sys/fs/cgroup read-only, non-root). Every 10 minutes it records, per probe pod (label streaminsight.io/fixture=cycle12) and
for the legacy-core pod, the pod cgroup's cpu.stat usage_usec, memory.current, memory.stat anon/file/sock, and per process class (supervisor, receiver child, resource tracker, srt/rist/ffmpeg tool,
tini) RSS and cumulative CPU ticks. Only classes and numbers are stored (no command lines). Result keys s-<epoch> in ConfigMap cycle12-r2-samples (ServiceAccount si12-r2)."""
import json
import os
import ssl
import sys
import time
import urllib.request

TOK = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read()
NS = open("/var/run/secrets/kubernetes.io/serviceaccount/namespace").read()
CTX = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
CG = "/sys/fs/cgroup"
INTERVAL = int(os.environ.get("R2_INTERVAL_S", "600"))
HZ = os.sysconf("SC_CLK_TCK")


def api(path, method="GET", body=None, ctype="application/json"):
    rq = urllib.request.Request("https://kubernetes.default.svc" + path, data=body, method=method, headers={"Authorization": f"Bearer {TOK}", "Content-Type": ctype})
    return json.load(urllib.request.urlopen(rq, context=CTX, timeout=20))


def rd(p):
    try:
        return open(p).read()
    except OSError:
        return ""


def kv(path):
    out = {}
    for line in rd(path).splitlines():
        a = line.split()
        if len(a) == 2:
            out[a[0]] = int(a[1]) if a[1].lstrip("-").isdigit() else a[1]
    return out


def pod_cg(uid, qos):
    base = f"{CG}/kubepods.slice" + ("" if qos == "Guaranteed" else f"/kubepods-{qos.lower()}.slice")
    return f"{base}/kubepods{'' if qos == 'Guaranteed' else '-' + qos.lower()}-pod{uid.replace('-', '_')}.slice"


def classify(pid):
    cmd = rd(f"/proc/{pid}/cmdline").replace("\0", " ")
    if "spawn_main" in cmd:
        return "child"
    if "resource_tracker" in cmd:
        return "tracker"
    if cmd.startswith("python -m probe_worker run"):
        return "supervisor"
    if "srt-live-transmit" in cmd or "ristreceiver" in cmd or "ffmpeg" in cmd:
        return "tool"
    if "tini" in cmd:
        return "tini"
    return "other"


def procs(cg):
    out = {}
    for root, dirs, files in os.walk(cg):
        if "cgroup.procs" in files:
            for pid in rd(f"{root}/cgroup.procs").split():
                st = rd(f"/proc/{pid}/stat").rsplit(")", 1)
                f = st[-1].split() if len(st) == 2 else []
                rss = 0
                for line in rd(f"/proc/{pid}/status").splitlines():
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1])
                c = classify(pid)
                e = out.setdefault(c, {"n": 0, "rss_kb": 0, "ticks": 0})
                e["n"] += 1
                e["rss_kb"] += rss
                if len(f) > 13:
                    e["ticks"] += int(f[11]) + int(f[12])
    return out


def sample():
    pods = api(f"/api/v1/namespaces/{NS}/pods")["items"]
    rec = {"t": time.time(), "hz": HZ, "pods": {}}
    for p in pods:
        name = p["metadata"]["name"]
        labels = p["metadata"].get("labels", {})
        if labels.get("streaminsight.io/fixture") not in ("cycle12", "cycle12-scratch") and not name.startswith("legacy-core"):
            continue
        cg = pod_cg(p["metadata"]["uid"], p["status"].get("qosClass", "Burstable"))
        if not os.path.isdir(cg):
            continue
        cpu = kv(f"{cg}/cpu.stat")
        mem = kv(f"{cg}/memory.stat")
        rec["pods"][name] = {"usage_usec": cpu.get("usage_usec"), "mem_current": int(rd(f"{cg}/memory.current") or 0), "anon": mem.get("anon"), "file": mem.get("file"), "sock": mem.get("sock"),
                             "procs": procs(cg) if name.startswith("probe-") else {}, "restarts": sum(c.get("restartCount", 0) for c in p["status"].get("containerStatuses", []))}
    return rec


while True:
    t0 = time.time()
    try:
        rec = sample()
        body = json.dumps({"data": {f"s-{int(rec['t'])}": json.dumps(rec, separators=(",", ":"))}}).encode()
        api(f"/api/v1/namespaces/{NS}/configmaps/cycle12-r2-samples", "PATCH", body, "application/merge-patch+json")
        print(time.strftime("%FT%TZ", time.gmtime()), "stored", len(rec["pods"]), "pods", flush=True)
    except Exception as exc:  # noqa: BLE001
        print("sample failed:", type(exc).__name__, str(exc)[:200], flush=True)
    time.sleep(max(1, INTERVAL - (time.time() - t0)))
