"""Cycle 24 stress test (design section 6): delete while a PQ job, the frame viewer, proxy playback, a PQ report and an
alignment job read, on a real monolith whose cache sits on a small disk. Also the emergency phase and the rebuild
check. Writes a JSON report; exit 1 when an assertion fails.

    # 1. a small test disk (macOS: hdiutil; Linux: a loop device or tmpfs) mounted at MNT
    # 2. the monolith with its cache on it:
    PYTHONPATH=src python tests/cycle24/ui/run_local.py WORK --port 18241 --cache-dir MNT/cache \
        --media MEDIA --media-dir MEDIA
    # 3. the stress:
    PYTHONPATH=src python tests/cycle24/stress.py --base http://127.0.0.1:18241 --media MEDIA --mount MNT \
        --db WORK/streamscope.db --seconds 240 --out report.json

MEDIA from tests/cycle24/make_media.py (ref-720p.ts, out-1..3.ts, fill-0..5.ts). The monolith must be dedicated to
the test (settings are changed through the API). Nothing here touches a real StreamInsight or the cluster.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ALL = ["garbage", "legacy", "frames", "proxy", "signature", "probe", "index"]
ZERO = {"frames": 0, "proxy": 0, "signature": 0, "probe": 0, "index": 0}


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.lock = threading.Lock()
        self.statuses: dict[str, dict[int, int]] = {}

    def call(self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None,
             tag: str = "") -> tuple[int, bytes, dict[str, str]]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={**({"Content-Type": "application/json"} if data else {}),
                                              **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                status, payload, hdrs = resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            status, payload, hdrs = exc.code, exc.read(), dict(exc.headers)
        with self.lock:
            bucket = self.statuses.setdefault(tag or path.split("?")[0], {})
            bucket[status] = bucket.get(status, 0) + 1
        return status, payload, hdrs

    def json(self, method: str, path: str, body: Any = None, tag: str = "") -> Any:
        status, payload, _ = self.call(method, path, body, tag=tag)
        out = json.loads(payload or b"{}")
        if status >= 400:
            raise RuntimeError(f"{method} {path}: {status} {out}")
        return out


def q(**kw: Any) -> str:
    return urllib.parse.urlencode(kw)


def settings(**over: Any) -> dict[str, Any]:
    base = {"mode": "on", "max_total": "0", "budgets": dict(ZERO), "grace_s": dict(ZERO), "interval_s": 60,
            "high_watermark": "10%", "low_watermark": "20%", "floor": "1%", "floor_min": "40MiB", "pin_days": 14}
    base.update(over)
    return base


def pq_run(c: Client, ref: str, out: str, tag: str) -> dict[str, Any]:
    jobs = c.json("POST", "/api/pq/jobs", {"reference": {"path": ref}, "outputs": [{"path": out}], "model": "hd",
                                           "max_duration_s": 3600, "batch_name": tag}, tag="pq")
    job_id = jobs[0]["id"] if isinstance(jobs, list) else jobs["jobs"][0]["id"]
    while True:
        job = c.json("GET", f"/api/pq/jobs/{job_id}", tag="pq")
        if job["status"] in ("complete", "failed"):
            return job
        time.sleep(1)


def scores(job: dict[str, Any]) -> str:
    result = job.get("result") or {}
    keep = {"summary": result.get("summary"), "frames": result.get("frames")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()


def frame(c: Client, path: str, n: int, tag: str = "frame") -> tuple[int, str, str]:
    status, body, headers = c.call("GET", "/api/media/frame?" + q(path=path, stream=0, n=n, fmt="jpg"), tag=tag)
    info = json.loads(headers.get("X-Frame-Info") or "{}")
    return status, hashlib.sha256(body).hexdigest() if status == 200 else "", info.get("checksum", "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--media", required=True)
    ap.add_argument("--mount", required=True, help="mount point of the small disk holding the cache")
    ap.add_argument("--db", required=True, help="the monolith's streamscope.db (metric gaps)")
    ap.add_argument("--seconds", type=float, default=240)
    ap.add_argument("--out", default="stress-report.json")
    ap.add_argument("--udp-port", type=int, default=0, help="feed a UDP input from out-2.ts (receiver gaps check)")
    args = ap.parse_args()
    c = Client(args.base)
    media = Path(args.media).resolve()
    work_refs = c.json("GET", "/api/pq/files")
    paths = {Path(f["path"]).name: f["path"] for f in work_refs["files"]}
    ref, out1, out3 = paths["ref-720p.ts"], paths["out-1.ts"], paths["out-3.ts"]
    viewer_file, play_file = str(media / "fill-0.ts"), str(media / "fill-1.ts")
    fill = [str(media / f"fill-{i}.ts") for i in range(2, 6)]
    report: dict[str, Any] = {"started": time.time(), "failures": [], "phases": {}}
    fail = report["failures"].append

    feeder = None
    stream_id = None
    if args.udp_port:
        stream_id = "c24-udp"
        c.json("POST", "/api/streams", {"id": stream_id, "name": "cycle 24 load", "url": f"udp://127.0.0.1:{args.udp_port}"})
        feeder = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-stream_loop", "-1", "-i",
                                   str(media / "out-2.ts"), "-c", "copy", "-f", "mpegts",
                                   f"udp://127.0.0.1:{args.udp_port}?pkt_size=1316"])
        time.sleep(5)

    # ---------------------------------------------------------------- baseline (cleaner off, empty cache)
    c.json("PUT", "/api/cache/settings", {"mode": "off"})
    t0 = time.time()
    base_pq1, base_pq3 = pq_run(c, ref, out1, "baseline"), pq_run(c, ref, out3, "baseline")
    if base_pq1["status"] != "complete" or base_pq3["status"] != "complete":
        fail(f"baseline PQ failed: {base_pq1.get('error')} {base_pq3.get('error')}")
    frames_n = list(range(0, 120, 3))
    base_frames = {n: frame(c, viewer_file, n, "baseline") for n in frames_n}
    report["phases"]["baseline_s"] = round(time.time() - t0, 1)

    # ---------------------------------------------------------------- phase A: aggressive cleaning under load
    c.json("PUT", "/api/cache/settings", settings())
    stop = threading.Event()
    stats: dict[str, Any] = {"frames": 0, "frame_mismatch": 0, "frame_errors": 0, "ranges": 0, "range_404_after_start": 0,
                             "proxy_rebuilds_before_start": 0, "cleans": 0, "removed": 0, "freed": 0,
                             "fill_requests": 0, "no_space": 0}
    lock = threading.Lock()

    def bump(key: str, n: int = 1) -> None:
        with lock:
            stats[key] += n

    def viewer() -> None:
        rnd = random.Random(1)
        while not stop.is_set():
            start = rnd.choice(frames_n[:-10])
            seq = [n for n in frames_n if start <= n < start + 30]
            if rnd.random() < 0.3:
                seq = seq[::-1]
            for n in seq:
                status, digest, checksum = frame(c, viewer_file, n)
                bump("frames")
                if status != 200:
                    bump("frame_errors")
                elif (digest, checksum) != base_frames[n][1:]:
                    bump("frame_mismatch")
                time.sleep(0.05)

    def playback() -> None:
        while not stop.is_set():
            proxy = c.json("POST", "/api/media/proxy", {"path": play_file, "stream": 0, "width": 960}, tag="proxy")
            while proxy["status"] == "running" and not stop.is_set():
                time.sleep(0.5)
                proxy = c.json("GET", f"/api/media/proxy/{proxy['key']}", tag="proxy")
            if proxy["status"] != "complete":
                if "disk" in str(proxy.get("error")):
                    bump("no_space")
                    time.sleep(2)
                    continue
                fail(f"proxy failed: {proxy}")
                return
            started = False
            offset = 0
            for _ in range(400):                       # ~ a minute of "playback": 256 KiB per 150 ms
                if stop.is_set():
                    return
                status, body, headers = c.call("GET", f"/media/proxy/{proxy['key']}.mp4",
                                               headers={"Range": f"bytes={offset}-{offset + (256 << 10) - 1}"},
                                               tag="proxy-range")
                if status == 404:
                    if started:
                        bump("range_404_after_start")
                    else:
                        bump("proxy_rebuilds_before_start")   # removed between ready and first range: re-request
                    break
                if status not in (200, 206):
                    fail(f"range {status}")
                    break
                started = True
                bump("ranges")
                size = int(headers.get("Content-Range", "/0").rsplit("/", 1)[-1] or 0)
                offset = offset + len(body) if offset + len(body) < size else 0
                time.sleep(0.15)
            if started:
                time.sleep(3)         # paused player: no requests, the lease runs on, then the next "play" starts

    def hammer() -> None:
        while not stop.is_set():
            try:
                plan = c.json("POST", "/api/cache/plan", {"classes": ALL}, tag="plan")
                done = c.json("POST", "/api/cache/clean", {"plan_id": plan["id"]}, tag="clean")
                bump("cleans")
                bump("removed", done["removed"])
                bump("freed", done["freed_bytes"])
            except RuntimeError as exc:
                if "another cache clean" not in str(exc):
                    fail(f"clean: {exc}")
            time.sleep(1.5)

    def filler() -> None:
        i = 0
        while not stop.is_set():
            status, body, _ = c.call("POST", "/api/media/proxy", {"path": fill[i % len(fill)], "stream": 0, "width": 0},
                                     tag="proxy-fill")
            bump("fill_requests")
            if status == 503:
                bump("no_space")
            i += 1
            time.sleep(4)

    results: dict[str, Any] = {}

    def jobs() -> None:
        results["pq1"] = pq_run(c, ref, out1, "stress")
        results["pq3"] = pq_run(c, ref, out3, "stress")
        report_doc = c.json("POST", "/api/pq/reports", {"template_id": "builtin-full",
                                                        "job_ids": [results["pq1"]["id"], results["pq3"]["id"]],
                                                        "formats": ["html"]}, tag="report")
        while True:
            doc = c.json("GET", f"/api/pq/reports/{report_doc['id']}", tag="report")
            if doc["status"] in ("complete", "failed"):
                results["report"] = doc
                break
            time.sleep(1)
        job = c.json("POST", "/api/media/align", {"a": ref, "b": out1, "as": 0, "bs": 0, "search_s": 10}, tag="align")
        while job["status"] not in ("complete", "failed"):
            time.sleep(1)
            job = c.json("GET", f"/api/media/jobs/{job['key']}", tag="align")
        results["align"] = job

    threads = [threading.Thread(target=f, daemon=True) for f in (viewer, playback, hammer, filler)]
    job_thread = threading.Thread(target=jobs, daemon=True)
    t_a = time.time()
    for t in threads + [job_thread]:
        t.start()
    job_thread.join(args.seconds * 3)
    remaining = args.seconds - (time.time() - t_a)
    if remaining > 0:
        time.sleep(remaining)
    stop.set()
    for t in threads:
        t.join(120)
    report["phases"]["A_s"] = round(time.time() - t_a, 1)
    report["phase_a"] = dict(stats)
    for key in ("pq1", "pq3"):
        job = results.get(key) or {}
        if job.get("status") != "complete":
            fail(f"{key} under cleaning: {job.get('status')} {job.get('error')}")
    if results.get("pq1") and scores(results["pq1"]) != scores(base_pq1):
        fail("PQ ref/out-1 scores differ from the run without cleaner")
    if results.get("pq3") and scores(results["pq3"]) != scores(base_pq3):
        fail("PQ ref/out-3 scores differ from the run without cleaner")
    if (results.get("report") or {}).get("status") != "complete":
        fail(f"report: {(results.get('report') or {}).get('error')}")
    if (results.get("align") or {}).get("status") != "complete":
        fail(f"alignment: {(results.get('align') or {}).get('error')}")
    report["phase_a"]["pq_scores_equal"] = bool(results.get("pq1") and scores(results["pq1"]) == scores(base_pq1)
                                                 and scores(results["pq3"]) == scores(base_pq3))
    for key in ("frame_mismatch", "frame_errors", "range_404_after_start"):
        if stats[key]:
            fail(f"{key}: {stats[key]}")
    if stats["removed"] == 0:
        fail("the cleaner removed nothing: the stress did not stress")

    # ---------------------------------------------------------------- rebuild: everything removed comes back
    plan = c.json("POST", "/api/cache/plan", {"classes": ALL})
    c.json("POST", "/api/cache/clean", {"plan_id": plan["id"]})
    rebuilt = {"frames_equal": all(frame(c, viewer_file, n, "rebuild")[1:] == base_frames[n][1:] for n in frames_n[:10])}
    proxy = c.json("POST", "/api/media/proxy", {"path": play_file, "stream": 0, "width": 960})
    while proxy["status"] == "running":
        time.sleep(0.5)
        proxy = c.json("GET", f"/api/media/proxy/{proxy['key']}")
    rebuilt["proxy"] = proxy["status"]
    rebuilt["index"] = bool(c.json("GET", "/api/media/index?" + q(path=fill[0], stream=0)).get("count"))
    report["rebuild"] = rebuilt
    if not all([rebuilt["frames_equal"], rebuilt["proxy"] == "complete", rebuilt["index"]]):
        fail(f"rebuild: {rebuilt}")

    # ---------------------------------------------------------------- phase B: emergency (disk almost full)
    c.json("PUT", "/api/cache/settings", settings(floor="30%", floor_min="300MiB", high_watermark="40%", low_watermark="50%", budgets={**ZERO, "proxy": "100%"}))
    st = os.statvfs(args.mount)
    free = st.f_bavail * st.f_frsize
    ballast = Path(args.mount) / "ballast.bin"
    target = max(0, free - (200 << 20))                 # leave ~200 MiB free, below the 300 MiB floor
    with open(ballast, "wb") as handle:
        handle.truncate(0)
        chunk = b"\0" * (8 << 20)
        written = 0
        while written < target:
            handle.write(chunk[: min(len(chunk), target - written)])
            written += min(len(chunk), target - written)
    time.sleep(3)
    status, body, _ = c.call("POST", "/api/media/proxy", {"path": fill[1], "stream": 0, "width": 960})
    emergency: dict[str, Any] = {"proxy_status": status, "proxy_body": json.loads(body or b"{}")}
    before = sum(1 for _ in (Path(args.mount) / "cache" / "frames").glob("*")) \
        if (Path(args.mount) / "cache" / "frames").exists() else 0
    emergency["frames_equal"] = all(frame(c, viewer_file, n, "emergency")[1:] == base_frames[n][1:]
                                    for n in frames_n[10:20])
    after = sum(1 for _ in (Path(args.mount) / "cache" / "frames").glob("*")) \
        if (Path(args.mount) / "cache" / "frames").exists() else 0
    emergency["frame_folders_written"] = after - before
    job = pq_run(c, ref, out3, "emergency")
    emergency["pq_scores_equal"] = job["status"] == "complete" and scores(job) == scores(base_pq3)
    c.json("PUT", "/api/cache/settings", settings(floor="30%", floor_min="300MiB", high_watermark="40%", low_watermark="50%", budgets={**ZERO, "proxy": "100%"},
                                                  interval_s=60))
    deadline = time.time() + 90
    health = {}
    while time.time() < deadline:
        health = c.json("GET", "/api/health?range=300").get("cache") or {}
        if health.get("state") == "emergency":
            break
        time.sleep(3)
    emergency["health_state"] = health.get("state")
    ballast.unlink()
    deadline = time.time() + 120
    while time.time() < deadline:
        health = c.json("GET", "/api/health?range=300").get("cache") or {}
        if health.get("state") != "emergency":
            break
        c.json("PUT", "/api/cache/settings", settings(floor="30%", floor_min="300MiB", high_watermark="40%", low_watermark="50%", budgets={**ZERO, "proxy": "100%"}))
        time.sleep(5)
    emergency["state_after_ballast_removed"] = health.get("state")
    events = c.json("GET", "/api/health?range=3600").get("events") or []
    emergency["events"] = sorted({e.get("code") for e in events if str(e.get("code", "")).startswith("CACHE_")})
    report["emergency"] = emergency
    if emergency["proxy_status"] != 503 or not emergency["proxy_body"].get("no_space"):
        fail(f"emergency proxy: {emergency['proxy_status']}")
    if not emergency["frames_equal"] or emergency["frame_folders_written"] > 0:
        fail(f"emergency frames: {emergency}")
    if not emergency["pq_scores_equal"]:
        fail("emergency PQ scores differ")
    if emergency["health_state"] != "emergency" or "CACHE_EMERGENCY" not in emergency["events"]:
        fail(f"emergency not reported: {emergency}")

    # ---------------------------------------------------------------- measurements and HTTP summary
    if stream_id:
        db = sqlite3.connect(args.db)
        rows = [r[0] for r in db.execute("SELECT ts FROM metrics WHERE stream_id=? AND ts>=? ORDER BY ts",
                                         (stream_id, t_a))]
        gaps = [round(b - a, 2) for a, b in zip(rows, rows[1:]) if b - a > 1.5]
        report["receiver"] = {"samples": len(rows), "span_s": round(rows[-1] - rows[0], 1) if rows else 0,
                              "gaps_over_1_5s": gaps[:20], "gap_count": len(gaps)}
        if not rows or gaps:
            fail(f"receiver metric gaps: {gaps[:5]}")
        feeder.terminate()
    report["http"] = c.statuses
    five = {tag: {s: n for s, n in st.items() if s >= 500 and not (s == 503 and tag in ("proxy-fill", "/api/media/proxy"))}
            for tag, st in c.statuses.items()}
    five = {k: v for k, v in five.items() if v}
    if five:
        fail(f"5xx answers: {five}")
    usage = c.json("GET", "/api/cache")
    report["cache_events"] = [{k: e.get(k) for k in ("action", "cls", "reason", "actor")} for e in usage["events"][:15]]
    report["finished"] = time.time()
    report["ok"] = not report["failures"]
    Path(args.out).write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps({k: report[k] for k in ("ok", "failures", "phase_a", "rebuild", "emergency")}, indent=2,
                     default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
