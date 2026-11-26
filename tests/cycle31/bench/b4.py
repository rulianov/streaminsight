#!/usr/bin/env python3
"""B4 media (runs ON the test host, python3.9 stdlib): frame index + 50 frame grabs + playback proxy + captions job on one reference capture.
usage: b4.py <label> <mode> <port> <cgroup> <outdir> <media_path_inside_app>
Timings are wall clock of each step against the app's own HTTP API; cgroup CPU usec per step is recorded as well."""
import json, sys, time, urllib.parse, urllib.request

label, mode, port, cg, outdir, mpath = sys.argv[1:7]
BASE = f"http://127.0.0.1:{port}"


def read(p):
    try:
        return open(p).read()
    except OSError:
        return ""


def cpu():
    for l in read(cg + "/cpu.stat").splitlines():
        if l.startswith("usage_usec"):
            return int(l.split()[1])


def call(path, data=None, timeout=900):
    r = urllib.request.Request(BASE + path, data=json.dumps(data).encode() if data is not None else None,
                               headers={"Content-Type": "application/json"} if data is not None else {})
    with urllib.request.urlopen(r, timeout=timeout) as f:
        body = f.read()
        ct = f.headers.get("Content-Type", "")
    return json.loads(body) if "json" in ct else len(body)


for _ in range(120):
    try:
        urllib.request.urlopen(BASE + "/api/healthz", timeout=3).read(); break
    except Exception:
        time.sleep(1)
time.sleep(10)
q = urllib.parse.quote(mpath)
res = {"label": label, "mode": mode, "path": mpath, "steps": {}}


def step(name, fn):
    t, c = time.time(), cpu()
    out = fn()
    res["steps"][name] = {"wall_s": round(time.time() - t, 3), "cpu_s": round((cpu() - c) / 1e6, 3)}
    return out


info = step("info", lambda: call(f"/api/media/info?path={q}"))
res["info_keys"] = list(info)[:30] if isinstance(info, dict) else None
vid = next(x["index"] for x in info["streams"] if x.get("type") == "video")
res["video_stream"] = vid
index = step("frame_index", lambda: call(f"/api/media/index?path={q}&stream={vid}"))
res["index_keys"] = list(index)[:30] if isinstance(index, dict) else None
frames = index.get("frames")
total = len(frames) if isinstance(frames, list) else int(index.get("frame_count") or index.get("count") or 0)
res["total_frames"] = total
ver = index.get("version")
ns = [int(i * (total - 1) / 49) for i in range(50)]
times = []


def grabs():
    for n in ns:
        t = time.time()
        call(f"/api/media/frame?path={q}&stream={vid}&n={n}&fmt=jpg&w=640&index={ver}")
        times.append(round(time.time() - t, 3))


step("frame_grabs_50", grabs)
res["grab_each_s"] = times
res["grab_median_s"] = sorted(times)[len(times) // 2]


def proxy():
    p = call("/api/media/proxy", {"path": mpath, "stream": vid, "width": 960})
    key = p["key"]
    while True:
        s = call(f"/api/media/proxy/{key}")
        if s.get("status") in ("complete", "failed", "missing"):
            return s
        time.sleep(1)


pr = step("proxy_960", proxy)
res["proxy_status"] = pr.get("status")


def captions():
    j = call("/api/media/captions", {"path": mpath})
    key = j["key"]
    while True:
        s = call(f"/api/media/jobs/{key}")
        if s.get("status") in ("complete", "failed"):
            return s
        time.sleep(1)


cj = step("captions", captions)
res["captions_status"] = cj.get("status"); res["captions_error"] = str(cj.get("error", ""))[:200]
json.dump(res, open(f"{outdir}/{label}.json", "w"), indent=1)
print("done", label, json.dumps(res["steps"]))
