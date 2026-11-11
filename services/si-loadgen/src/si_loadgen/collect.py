"""c14-collector: writes everything measured into one JSONL stream (`/results/c14-<run>.jsonl`, a PVC) and a per-stage summary into the bench NATS KV C14_RESULTS.

Sources: node/pod samples from c14-nodeprobe (bench NATS `c14.node.sample`), driver events (`c14.driver.event`), and scrapes every 15 s of text endpoints
(operator /metrics, apiserver /metrics (ClusterRole si-c14-metrics-reader), bench NATS /varz /jsz, CNPG :9187). Scrapes keep only the metric families listed in KEEP so the file stays
small. `summarize()` (pure, tested) turns a JSONL file into the per-stage figures the gates read; tests/cycle14/report.py builds the capacity table from the same function.
"""
from __future__ import annotations

import json
import math
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable

from .guard import parse_prom

KEEP = ("apiserver_request_duration_seconds_bucket", "apiserver_request_total", "apiserver_response_sizes_sum", "apiserver_response_sizes_count", "apiserver_storage_objects", "apiserver_longrunning_requests", "si_", "metrics_writer_",
        "cnpg_backends_total", "process_cpu_seconds_total", "process_resident_memory_bytes", "notification_", "health_")


def reduce_apiserver(rows: list[list[Any]]) -> list[list[Any]]:
    """The apiserver exposes ~1 MB of histogram series per scrape (every resource x verb x scope x le), 98 % of the results file in the first cluster run. The figures read only the
    mutating-verb and LIST latency, the pods LIST response sizes and the 429/5xx counts: keep exactly those series."""
    out = []
    hist: dict[tuple[str, str, str, str], float] = {}
    for n, l, v in rows:
        if n == "apiserver_request_duration_seconds_bucket":
            if l.get("verb") not in ("POST", "PUT", "PATCH", "DELETE", "LIST"):
                continue
            # the figures filter on verb, and on resource == pods for LIST: sum every other label away (10,000+ series per scrape otherwise)
            key = (l["verb"], str(l.get("le", "")), str(l.get("scope", "")), "pods" if l.get("resource") == "pods" else "")
            hist[key] = hist.get(key, 0.0) + float(v)
            continue
        elif n.startswith("apiserver_response_sizes"):
            if not (l.get("verb") == "LIST" and l.get("resource") == "pods"):
                continue
        elif n == "apiserver_request_total":
            if not (str(l.get("code", "")).startswith("5") or l.get("code") == "429"):
                continue
        out.append([n, l, v])
    out.extend(["apiserver_request_duration_seconds_bucket", {"verb": k[0], "le": k[1], "scope": k[2], "resource": k[3]}, v] for k, v in hist.items())
    return out


def keep_families(text: str, prefixes: tuple[str, ...] = KEEP) -> list[list[Any]]:
    return [[n, l, v] for n, l, v in parse_prom(text) if n.startswith(prefixes)]


def scrape(url: str, token: str | None = None, timeout: float = 10.0) -> str:             # pragma: no cover (network)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    import ssl
    ctx = ssl.create_default_context() if url.startswith("https") else None
    if ctx is not None:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE                # in-cluster scrape of the apiserver by service name; the token is the credential, the data is read-only metrics
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", "replace")


class GapTracker:
    """Per-source silence between two telemetry messages (G7: simulated gap per source during C3, real telemetry gap during R). Only CLOSED gaps count (a message arrived after a
    silence); sources silent right now are reported separately so a source that never resumes is visible, not hidden. `snapshot()` returns the window since the last call."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.last: dict[str, float] = {}
        self.worst: dict[str, float] = {}

    def observe(self, source: str, at: float | None = None) -> None:
        now = self.clock() if at is None else at
        prev = self.last.get(source)
        if prev is not None and now - prev > self.worst.get(source, 0.0):
            self.worst[source] = now - prev
        self.last[source] = now

    def forget(self, source: str) -> None:
        self.last.pop(source, None)

    def snapshot(self, reset: bool = True, silent_after_s: float = 5.0) -> dict[str, Any]:
        now = self.clock()
        top = sorted(self.worst.items(), key=lambda kv: -kv[1])[:5]
        out = {"sources": len(self.last), "max_gap_s": top[0][1] if top else 0.0, "gaps_over_5s": sum(1 for g in self.worst.values() if g > 5.0),
               "worst": [[k, round(v, 3)] for k, v in top], "silent_now": sum(1 for t in self.last.values() if now - t > silent_after_s)}
        if reset:
            self.worst = {}
        return out


class JsonlWriter:
    def __init__(self, path: str, clock: Callable[[], float] = time.time) -> None:
        self.path, self.clock = path, clock
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(path, "a", buffering=1)

    def write(self, kind: str, data: Any, name: str = "") -> None:
        self.handle.write(json.dumps({"ts": self.clock(), "kind": kind, "name": name, "data": data}, separators=(",", ":")) + "\n")

    def close(self) -> None:
        self.handle.close()


# ---------------------------------------------------------------------------------------------------------------------------- summaries
def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, max(0, math.ceil(q * len(v)) - 1))]


def read_jsonl(path: str) -> Iterable[dict[str, Any]]:
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def stage_windows(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """{stage: [{step, start, end}]} from driver events (step.start / step.done)."""
    windows: dict[str, list[dict[str, Any]]] = {}
    open_steps: dict[tuple[str, int], float] = {}
    for r in rows:
        if r.get("kind") != "driver":
            continue
        e = r["data"]
        if e.get("event") == "step.start":
            open_steps[(e["stage"], e["step"])] = r["ts"]
        elif e.get("event") == "step.done" and (e["stage"], e["step"]) in open_steps:
            windows.setdefault(e["stage"], []).append({"step": e["step"], "start": open_steps.pop((e["stage"], e["step"])), "end": r["ts"]})
    return windows


def summarize(rows: list[dict[str, Any]], settle_s: float = 300.0) -> dict[str, Any]:
    """Per stage and step: node CPU/mem p50/p95/max, softirq max, memory used per pod (slope input), k3s CPU, and per-pod cgroup figures (p95 CPU cores, memory_current max,
    sock p99) over the hold window (after the settle). Everything is derived from nodeprobe samples (kind `node`)."""
    nodes = [r for r in rows if r.get("kind") == "node"]
    out: dict[str, Any] = {}
    for stage, steps in stage_windows(rows).items():
        res = []
        for w in steps:
            lo, hi = w["start"] + settle_s, w["end"]
            samples = [r["data"] for r in nodes if lo <= r["ts"] <= hi]
            figure: dict[str, Any] = {"step": w["step"], "samples": len(samples)}
            for key in ("node_cpu_busy_pct_instant", "softirq_max_cpu_pct", "k3s_cpu_cores", "mem_available_gib", "psi_cpu_some_avg10"):
                vals = [s[key] for s in samples if key in s]
                if vals:
                    figure[key] = {"p50": percentile(vals, 0.5), "p95": percentile(vals, 0.95), "max": max(vals)}
            pods: dict[str, list[dict[str, Any]]] = {}
            for s in samples:
                for name, p in (s.get("pods") or {}).items():
                    pods.setdefault(name, []).append(p)
            if pods:
                per_pod_cpu, per_pod_mem, socks = [], [], []
                for series in pods.values():
                    if len(series) > 1:
                        dt = (samples[-1]["ts"] - samples[0]["ts"]) or 1.0
                        per_pod_cpu.append((series[-1]["cpu_usage_usec"] - series[0]["cpu_usage_usec"]) / 1e6 / dt)
                    per_pod_mem.append(max(p["memory_current"] for p in series))
                    socks += [p["sock"] for p in series]
                figure["pod_cpu_cores"] = {"p50": percentile(per_pod_cpu, 0.5), "p95": percentile(per_pod_cpu, 0.95), "max": max(per_pod_cpu, default=None)}
                figure["pod_memory_current"] = {"p50": percentile(per_pod_mem, 0.5), "p95": percentile(per_pod_mem, 0.95), "max": max(per_pod_mem)}
                figure["pod_sock_p99"] = percentile(socks, 0.99)
                figure["pods_measured"] = len(pods)
            res.append(figure)
        out[stage] = res
    return out


def memory_slope_mb_per_pod(points: list[tuple[int, float]], bench_rss_per_pod_mb: float = 0.0) -> float | None:
    """Least-squares slope of (node used memory in MB) against pod count, minus the pods' own RSS: the per-pod overhead of gate G2 (<= 25 MB)."""
    n = len(points)
    if n < 2:
        return None
    mx = sum(p for p, _ in points) / n
    my = sum(m for _, m in points) / n
    den = sum((p - mx) ** 2 for p, _ in points)
    if den == 0:
        return None
    return sum((p - mx) * (m - my) for p, m in points) / den - bench_rss_per_pod_mb


def run(nats_url: str, out_path: str, scrapes: dict[str, str], interval_s: float = 15.0) -> int:      # pragma: no cover (cluster only)
    import asyncio

    import nats
    writer = JsonlWriter(out_path)

    async def main() -> None:
        nc = await nats.connect(nats_url, connect_timeout=5, max_reconnect_attempts=-1, name="c14-collector")

        async def on_node(msg: Any) -> None:
            writer.write("node", json.loads(msg.data))

        async def on_driver(msg: Any) -> None:
            writer.write("driver", json.loads(msg.data))
        latest: dict[str, dict[str, Any]] = {}

        async def on_kv(msg: Any) -> None:
            """KV puts are published on $KV.<bucket>.<key>: keep the latest probe figures per source (the gates read drops, CC errors, receiver lag)."""
            try:
                v = json.loads(msg.data)
            except ValueError:
                return
            m = v.get("metrics") or {}
            latest[msg.subject.rsplit(".", 1)[-1]] = {k: m.get(k) for k in ("bitrate_bps", "cc_errors", "tei_errors", "sync_errors", "socket_drops", "socket_drops_total", "receiver_lag_ms",
                                                                          "receiver_cpu_percent", "receiver_rss_bytes")} | {"status": v.get("status"), "id": v.get("id"), "pacer": (v.get("test_pacer") or {}).get("restarts"),
                                                                          "pacer_cpu_s": (v.get("test_pacer") or {}).get("cpu_s"), "at": v.get("published_at")}
        gaps = GapTracker()
        prefix = "si.v1.telemetry.sample."

        async def on_tel(msg: Any) -> None:
            gaps.observe(msg.subject[len(prefix):])

        async def on_guard(msg: Any) -> None:
            writer.write("guard", json.loads(msg.data))
        await nc.subscribe("$KV.SOURCE_STATE_SHADOW.>", cb=on_kv)
        await nc.subscribe(prefix + ">", cb=on_tel)
        await nc.subscribe("c14.guard.decision", cb=on_guard)
        await nc.subscribe("c14.node.sample", cb=on_node)
        await nc.subscribe("c14.driver.event", cb=on_driver)
        token = None
        try:
            token = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read().strip()
        except OSError:
            pass
        loop = asyncio.get_running_loop()
        while True:
            for name, url in scrapes.items():
                try:
                    text = await loop.run_in_executor(None, scrape, url, token if "kubernetes" in url or "6443" in url or "/metrics" in url else None)
                    if url.endswith("/metrics") or "metrics" in url:
                        rows = keep_families(text)
                        writer.write("scrape", reduce_apiserver(rows) if name == "apiserver" else rows, name)
                    else:
                        writer.write("scrape", json.loads(text), name)
                except Exception as exc:                  # noqa: BLE001
                    writer.write("scrape_error", str(exc)[:200], name)
            writer.write("probes", dict(latest))
            writer.write("gaps", gaps.snapshot())
            await asyncio.sleep(interval_s)
    asyncio.run(main())
    return 0
