"""The legacy-shaped `/api/health` pieces (design 7.1), built from the node sample, the pod accounting and the composed streams. Keys and JSON types
equal the monolith's `HealthSampler.collect()` / `MonitorManager.health()` at every level; value-semantics changes (marked S in the design) are listed in
archive/cycles-0-25:docs/cycle15-implementation.md. Pure functions plus two small samplers (own process, PVC disks)."""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

NIC_KEYS = ("name", "up", "speed_mbps", "rx_bytes", "tx_bytes", "rx_errors", "rx_drops", "tx_errors", "tx_drops")
HEALTH_RANGE_MIN, HEALTH_RANGE_MAX, HEALTH_RANGE_DEFAULT = 300.0, 30 * 86400.0, 900.0


def clamp_range(raw: str | None) -> float:
    """`min(max(float(query.get("range") or 900), 300), 30 * 86400)` of app.py (a non-numeric value is a ValueError -> HTTP 400, as legacy)."""
    return min(max(float(raw or HEALTH_RANGE_DEFAULT), HEALTH_RANGE_MIN), HEALTH_RANGE_MAX)


class ProcessInfo:
    """`process{cpu_percent, rss_bytes, threads, pid}` of the ANSWERING health-service process (psutil, as legacy did for its own process)."""

    def __init__(self) -> None:
        import psutil
        self.p = psutil.Process()
        self.p.cpu_percent()
        self.started = time.time()

    def read(self) -> dict[str, Any]:
        return {"cpu_percent": self.p.cpu_percent(), "rss_bytes": self.p.memory_info().rss, "threads": self.p.num_threads(), "pid": self.p.pid}


class DiskPoller(threading.Thread):
    """statvfs of the mounted PVCs every `interval` s (cheap; an NFS `statfs` round trip). A hanging mount blocks only this thread: the last values stay."""

    def __init__(self, disks: tuple[dict[str, str], ...], interval: float = 5.0, usage: Callable[[str], Any] | None = None) -> None:
        super().__init__(name="disk-poll", daemon=True)
        self.disks, self.interval = disks, interval
        self._usage = usage
        self.values: list[dict[str, Any]] = []
        self.halt = threading.Event()

    def once(self) -> None:
        usage = self._usage
        if usage is None:
            import psutil
            usage = psutil.disk_usage
        out = []
        for d in self.disks:
            try:
                u = usage(d["mount"])
            except OSError:
                continue
            out.append({"label": d["label"], "path": d["logical"], "total_bytes": u.total, "free_bytes": u.free, "used_percent": u.percent})
        self.values = out

    def run(self) -> None:
        while not self.halt.is_set():
            try:
                self.once()
            except Exception:                                      # noqa: BLE001
                pass
            self.halt.wait(self.interval)


def host_failed(value: dict[str, Any]) -> bool:
    return value.get("cpu") is None or value.get("memory") is None or value.get("swap") is None


def build_report(value: dict[str, Any], tree: dict[str, Any], pvc_disks: list[dict[str, Any]], proc: dict[str, Any], product: str,
                 service_uptime_s: float) -> dict[str, Any]:
    """The `latest` dict of `HealthSampler`. On a failed host group legacy replaced the whole report with `{"error": ..., "at": ...}`."""
    if host_failed(value):
        return {"error": "; ".join(value.get("errors") or ["host sample unavailable"]), "at": value["at"]}
    cores = (value.get("cpu") or {}).get("cores") or 1
    return {
        "at": value["at"],
        "hostname": value.get("hostname", ""),
        "platform": value.get("platform", ""),
        "version": product,
        "deployment": os.environ.get("STREAMSCOPE_DEPLOYMENT", "kubernetes"),   # the monolith reports how it is installed (0.21)
        "image": os.environ.get("STREAMSCOPE_IMAGE", ""),
        "uptime_s": value.get("uptime_s") if value.get("uptime_s") is not None else value["at"] - (value.get("boot_time") or value["at"]),
        "service_uptime_s": service_uptime_s,
        "cpu": {"percent": value["cpu"]["percent"], "cores": value["cpu"].get("cores"), "load": value["cpu"].get("load", [])},
        "memory": {k: value["memory"][k] for k in ("total_bytes", "available_bytes", "used_percent")},
        "swap": {k: value["swap"][k] for k in ("total_bytes", "used_bytes", "used_percent")},
        "process": {**proc, "tree_cpu_percent": tree["cpu_percent"], "tree_rss_bytes": tree["working_set_bytes"], "tree_processes": tree["processes"]},
        "disks": [dict(d) for d in value.get("disks", [])] + [dict(d) for d in pvc_disks],
        "interfaces": [{k: n.get(k) for k in NIC_KEYS} for n in value.get("interfaces", [])],
    }


def history_sample(report: dict[str, Any]) -> dict[str, Any]:
    """The `sample` dict `HealthSampler._run` stored in `host_metrics` (t, cpu, app_cpu, memory, app_memory, swap, load1)."""
    return {"t": report["at"], "cpu": report["cpu"]["percent"], "app_cpu": report["process"]["tree_cpu_percent"], "memory": report["memory"]["used_percent"],
            "app_memory": 100 * report["process"]["tree_rss_bytes"] / max(report["memory"]["total_bytes"], 1), "swap": report["swap"]["used_percent"],
            "load1": report["cpu"]["load"][0] if report["cpu"]["load"] else 0.0}


def receivers(items: list[dict[str, Any]], restarts: Callable[[dict[str, Any]], int] = lambda item: item.get("receiver_restarts", 0),
              age: Callable[[dict[str, Any]], Any] = lambda item: item.get("snapshot_age_s"), telemetry: Any = None,
              now: float | None = None) -> list[dict[str, Any]]:
    """`MonitorManager.health()["receivers"]` over the composed (public) streams: one per enabled stream. With a `TelemetryLossTracker` the rows
    carry `telemetry_drops_recent` and `telemetry_drops_last_at` after `telemetry_drops` (cycle 19), as the monolith."""
    out = []
    for item in items:
        if not item.get("enabled", True):
            continue
        row = {
            "id": item["id"], "status": item["status"], "pid": item.get("receiver_pid"), "cpu_percent": item.get("receiver_cpu_percent"),
            "rss_bytes": item.get("receiver_rss_bytes"), "lag_ms": (item.get("metrics") or {}).get("receiver_lag_ms"),
            "sample_interval_s": (item.get("metrics") or {}).get("sample_interval_s"), "socket_drops": item.get("socket_drops_total", 0),
            "restarts": restarts(item), "telemetry_drops": item.get("telemetry_drops", 0)}
        if telemetry is not None:
            row["telemetry_drops_recent"] = telemetry.recent(item["id"], now if now is not None else time.time())
            row["telemetry_drops_last_at"] = telemetry.last_at(item["id"])
        row.update({"telemetry_error": item.get("telemetry_error", ""), "snapshot_age_s": age(item)})
        out.append(row)
    return out


def inputs(items: list[dict[str, Any]], now: float, running_analyses: int) -> dict[str, Any]:
    """`MonitorManager.health()["inputs"]` over the composed streams (`running_analyses` = ts-analysis running count; deviation S until cycle 16)."""
    enabled = [i for i in items if i.get("enabled", True)]
    live = [i for i in enabled if i.get("status") == "running" and now - (i.get("last_packet_at") or 0) < 3]
    return {
        "configured": len(items), "enabled": len(enabled), "live": len(live),
        "recording": sum(bool(i.get("recording")) for i in items), "armed": sum(bool(i.get("trigger")) for i in items),
        "bitrate_bps": sum((i.get("metrics") or {}).get("bitrate_bps", 0) for i in items),
        "socket_drops_total": sum(i.get("socket_drops_total", 0) for i in items),
        "socket_drops_recent": sum((i.get("metrics") or {}).get("socket_drops", 0) for i in items),
        "reconnects": sum(i.get("reconnects", 0) for i in items), "running_analyses": running_analyses,
    }


def v1_receivers(rows: list[dict[str, Any]], pods: dict[str, Any], cache_pods: dict[str, dict[str, Any]], now: float,
                 telemetry: Any = None) -> list[dict[str, Any]]:
    """`/v1/health` receivers: the legacy fields plus pod, node, phase, reason, conditions and the pod's cgroup totals (design 7.2)."""
    out = []
    by_name = {p["name"]: p for p in cache_pods.values()}
    for row in rows:
        if not row["enabled"]:
            continue
        item, full = row["public"], row["full"]
        base = receivers([item], telemetry=telemetry, now=now)[0] if "status" in item else {}
        pod_name = row.get("pod_name") or full.get("pod")
        pod = by_name.get(pod_name) if pod_name else None
        acct = pods.get(pod["uid"]) if pod else None
        base.update(pod=pod_name, node=row.get("node_name") or full.get("node"), phase=row.get("phase"), reason=row.get("reason"),
                    conditions=row.get("conditions", []), pod_cpu_cores=acct["cpu_cores"] if acct else None,
                    pod_working_set_bytes=acct["working_set_bytes"] if acct else None, container_restarts=row.get("container_restarts"),
                    receiver_restarts=full.get("receiver_restarts", 0))
        if full.get("published_at") and row["kind"] == "probe":
            base["snapshot_age_s"] = max(0.0, now - float(full["published_at"]))
        out.append(base)
    return out

