from __future__ import annotations

import os
import platform
import sqlite3
import threading
import time
from collections import deque
from importlib.metadata import version
from pathlib import Path
from typing import Any

import psutil

EVENT_INTERVAL_S = (
    60  # counter events are aggregated so a sustained problem does not flood the log
)
# (enter, recover, consecutive samples) with hysteresis so a value hovering at the limit logs once.
THRESHOLDS = {
    "cpu": (90.0, 80.0, 3),
    "memory": (90.0, 85.0, 2),
    "swap": (50.0, 40.0, 2),
}
DISK_FREE_PERCENT = (10.0, 12.0)


def _read(path: str) -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def kernel_counters() -> dict[str, int]:
    """Host-wide Linux drop counters; empty on platforms without /proc."""
    counters: dict[str, int] = {}
    lines = [line.split() for line in _read("/proc/net/snmp").splitlines()]
    for head, values in zip(lines, lines[1:]):
        if head and head[0] == "Udp:" and values[0] == "Udp:" and values[1].isdigit():
            row = dict(zip(head[1:], values[1:]))
            counters["udp_rcvbuf_errors"] = int(row.get("RcvbufErrors", 0))
            counters["udp_in_errors"] = int(row.get("InErrors", 0))
            break
    for line in _read("/proc/vmstat").splitlines():
        if line.startswith("oom_kill "):
            counters["oom_kill"] = int(line.split()[1])
    softnet = [line.split() for line in _read("/proc/net/softnet_stat").splitlines()]
    if softnet:
        counters["softnet_dropped"] = sum(
            int(row[1], 16) for row in softnet if len(row) > 1
        )
    return counters


class HealthSampler:
    def __init__(self, paths: dict[str, Path], store: Any = None) -> None:
        self.paths = paths
        self.store = store
        self.process = psutil.Process()
        self.started = time.time()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.latest: dict[str, Any] = {}
        self.history: deque[dict[str, Any]] = deque(maxlen=180)
        self.tree: dict[int, psutil.Process] = {}
        self.counters: dict[str, int] = {}
        self.nic: dict[str, tuple[int, int]] = {}
        self.pending: dict[str, int] = {}
        self.emitted: dict[str, float] = {}
        self.active: dict[str, bool] = {}
        self.streak: dict[str, int] = {}
        self.thread = threading.Thread(
            target=self._run, name="host-health", daemon=True
        )

    def start(self) -> None:
        if self.store:
            self._service_start()
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)
        if self.store:
            self.store.event(
                "info",
                "service",
                "SERVICE_STOP",
                f"StreamInsight stopped cleanly (pid {os.getpid()})",
            )

    def _service_start(self) -> None:
        boot = psutil.boot_time()
        last_sample = self.store.last_host_sample()
        previous = self.store.last_event(("SERVICE_START", "SERVICE_STOP"))
        unclean = bool(previous and previous["code"] == "SERVICE_START")
        stamp = lambda t: time.strftime(
            "%Y-%m-%d %H:%M:%S %Z", time.localtime(t)
        )  # noqa: E731
        if last_sample and boot > last_sample:
            self.store.event(
                "critical" if unclean else "warning",
                "host",
                "HOST_REBOOT",
                f"Host booted at {stamp(boot)}; last sample before it {stamp(last_sample)}"
                + (
                    "; StreamInsight was not stopped cleanly (power loss or hard reset)"
                    if unclean
                    else ""
                ),
                timestamp=boot,
            )
        elif unclean:
            self.store.event(
                "critical",
                "service",
                "SERVICE_CRASH",
                "Previous StreamInsight run ended without a clean shutdown (crash, OOM kill or SIGKILL)"
                + (f"; last health sample {stamp(last_sample)}" if last_sample else ""),
            )
        self.store.event(
            "info",
            "service",
            "SERVICE_START",
            f"StreamInsight {version('streamscope')} started (pid {os.getpid()})",
        )

    def _event(self, severity: str, source: str, code: str, message: str) -> None:
        if self.store:
            self.store.event(severity, source, code, message)

    def _tree_usage(self, cores: int) -> tuple[float, int]:
        """CPU (% of all host cores) and RSS of the service, receivers and decoder jobs."""
        try:
            processes = [self.process, *self.process.children(recursive=True)]
        except psutil.Error:
            processes = [self.process]
        cpu, rss, alive = 0.0, 0, {}
        for proc in processes:
            proc = self.tree.get(
                proc.pid, proc
            )  # cpu_percent needs the same object between calls
            try:
                cpu += proc.cpu_percent()
                rss += proc.memory_info().rss
                alive[proc.pid] = proc
            except psutil.Error:
                continue
        self.tree = alive
        return cpu / max(cores, 1), rss

    def _counter(
        self, code: str, delta: int, severity: str, source: str, message: str
    ) -> None:
        if delta > 0:
            self.pending[code] = self.pending.get(code, 0) + delta
        count = self.pending.get(code, 0)
        if count and time.time() - self.emitted.get(code, 0) >= EVENT_INTERVAL_S:
            self._event(
                severity, source, code.split(":")[0], message.format(count=count)
            )
            self.pending[code] = 0
            self.emitted[code] = time.time()

    def _threshold(
        self,
        code: str,
        value: float,
        enter: float,
        leave: float,
        samples: int,
        severity: str,
        source: str,
        message: str,
        shown: float | None = None,
    ) -> None:
        text = message.format(value=value if shown is None else shown)
        if not self.active.get(code):
            self.streak[code] = self.streak.get(code, 0) + 1 if value >= enter else 0
            if self.streak[code] >= samples:
                self.active[code] = True
                self._event(severity, source, code.split(":")[0], text)
        elif value < leave:
            self.active[code] = False
            self.streak[code] = 0
            self._event(
                "info", source, code.split(":")[0] + "_OK", f"Recovered: {text}"
            )

    def _detect(self, report: dict[str, Any]) -> None:
        counters = kernel_counters()
        for key, (code, severity, message) in {
            "udp_rcvbuf_errors": (
                "KERNEL_UDP_DROPS",
                "critical",
                "Kernel dropped {count} UDP datagrams: socket receive buffer full (host-wide RcvbufErrors)",
            ),
            "softnet_dropped": (
                "KERNEL_BACKLOG_DROPS",
                "critical",
                "Kernel dropped {count} packets: network backlog full (softnet_stat; CPU could not keep up)",
            ),
            "oom_kill": (
                "OOM_KILL",
                "critical",
                "Kernel out-of-memory killer terminated {count} process(es)",
            ),
        }.items():
            if key in counters and key in self.counters:
                self._counter(
                    code,
                    counters[key] - self.counters[key],
                    severity,
                    "kernel",
                    message,
                )
        if "udp_in_errors" in counters and "udp_in_errors" in self.counters:
            other = (counters["udp_in_errors"] - self.counters["udp_in_errors"]) - (
                counters.get("udp_rcvbuf_errors", 0)
                - self.counters.get("udp_rcvbuf_errors", 0)
            )
            self._counter(
                "KERNEL_UDP_ERRORS",
                other,
                "warning",
                "kernel",
                "Kernel rejected {count} UDP datagrams (checksum/length errors)",
            )
        self.counters = counters
        for nic in report["interfaces"]:
            now = (nic["rx_drops"], nic["rx_errors"])
            before = self.nic.get(nic["name"])
            self.nic[nic["name"]] = now
            if before:
                self._counter(
                    f"NIC_RX_DROPS:{nic['name']}",
                    now[0] - before[0],
                    "warning",
                    "network",
                    f"{nic['name']}: {{count}} received packets dropped by the interface/driver",
                )
                self._counter(
                    f"NIC_RX_ERRORS:{nic['name']}",
                    now[1] - before[1],
                    "critical",
                    "network",
                    f"{nic['name']}: {{count}} receive errors (CRC/frame/FIFO)",
                )
            if nic["up"] is False and not self.active.get(f"NIC_DOWN:{nic['name']}"):
                self.active[f"NIC_DOWN:{nic['name']}"] = True
                self._event(
                    "critical",
                    "network",
                    "NIC_DOWN",
                    f"Interface {nic['name']} is down",
                )
            elif nic["up"] and self.active.get(f"NIC_DOWN:{nic['name']}"):
                self.active[f"NIC_DOWN:{nic['name']}"] = False
                self._event(
                    "info",
                    "network",
                    "NIC_DOWN_OK",
                    f"Interface {nic['name']} is up again",
                )
        values = {
            "cpu": report["cpu"]["percent"],
            "memory": report["memory"]["used_percent"],
            "swap": (
                report["swap"]["used_percent"] if report["swap"]["total_bytes"] else 0.0
            ),
        }
        texts = {
            "cpu": ("HIGH_CPU", "warning", "host CPU at {value:.0f}%"),
            "memory": ("HIGH_MEMORY", "critical", "host memory used {value:.0f}%"),
            "swap": (
                "SWAP_IN_USE",
                "warning",
                "swap used {value:.0f}% (memory pressure, latency risk)",
            ),
        }
        for key, (enter, leave, samples) in THRESHOLDS.items():
            code, severity, message = texts[key]
            self._threshold(
                code, values[key], enter, leave, samples, severity, "host", message
            )
        low, ok = DISK_FREE_PERCENT
        for disk in report["disks"]:
            free = 100 - disk["used_percent"]
            # Inverted: low free space enters, more free space recovers.
            self._threshold(
                f"DISK_LOW:{disk['label']}",
                -free,
                -low,
                -ok,
                1,
                "warning",
                "disk",
                f"{disk['label']} volume {disk['path']}: {{value:.0f}}% free",
                shown=free,
            )

    def collect(self) -> dict[str, Any]:
        memory, swap = psutil.virtual_memory(), psutil.swap_memory()
        disks = []
        for label, path in self.paths.items():
            target = path.resolve()
            while not target.exists() and target != target.parent:
                target = target.parent
            usage = psutil.disk_usage(str(target))
            disks.append(
                {
                    "label": label,
                    "path": str(path),
                    "total_bytes": usage.total,
                    "free_bytes": usage.free,
                    "used_percent": usage.percent,
                }
            )
        network = psutil.net_io_counters(pernic=True)
        interfaces = psutil.net_if_stats()
        now = time.time()
        cores = psutil.cpu_count() or 1
        app_cpu, app_rss = self._tree_usage(cores)
        return {
            "at": now,
            "hostname": platform.node(),
            "platform": platform.system(),
            "version": version("streamscope"),
            "uptime_s": now - psutil.boot_time(),
            "service_uptime_s": now - self.started,
            "cpu": {
                "percent": psutil.cpu_percent(),
                "cores": psutil.cpu_count(),
                "load": list(os.getloadavg()),
            },
            "memory": {
                "total_bytes": memory.total,
                "available_bytes": memory.available,
                "used_percent": memory.percent,
            },
            "swap": {
                "total_bytes": swap.total,
                "used_bytes": swap.used,
                "used_percent": swap.percent,
            },
            "process": {
                "cpu_percent": self.process.cpu_percent(),
                "rss_bytes": self.process.memory_info().rss,
                "threads": self.process.num_threads(),
                "pid": self.process.pid,
                "tree_cpu_percent": app_cpu,
                "tree_rss_bytes": app_rss,
                "tree_processes": len(self.tree),
            },
            "disks": disks,
            "interfaces": [
                {
                    "name": name,
                    "up": interfaces[name].isup if name in interfaces else None,
                    "speed_mbps": interfaces[name].speed if name in interfaces else 0,
                    "rx_bytes": item.bytes_recv,
                    "tx_bytes": item.bytes_sent,
                    "rx_errors": item.errin,
                    "rx_drops": item.dropin,
                    "tx_errors": item.errout,
                    "tx_drops": item.dropout,
                }
                for name, item in network.items()
            ],
        }

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                report = self.collect()
                sample = {
                    "t": report["at"],
                    "cpu": report["cpu"]["percent"],
                    "app_cpu": report["process"]["tree_cpu_percent"],
                    "memory": report["memory"]["used_percent"],
                    "app_memory": 100
                    * report["process"]["tree_rss_bytes"]
                    / max(report["memory"]["total_bytes"], 1),
                    "swap": report["swap"]["used_percent"],
                    "load1": report["cpu"]["load"][0],
                }
                with self.lock:
                    self.latest = report
                    self.history.append(sample)
                if self.store:
                    self.store.host_metric(sample)
                    self._detect(report)
            except (OSError, ValueError, sqlite3.Error, psutil.Error) as exc:
                with self.lock:
                    self.latest = {"error": str(exc), "at": time.time()}
            self.stop_event.wait(5)

    def report(self, range_s: float = 900) -> dict[str, Any]:
        with self.lock:
            latest = dict(self.latest)
            history = list(self.history)
        events: list[dict[str, Any]] = []
        if self.store:
            since = time.time() - range_s
            # About 360 points per chart whatever the range.
            history = self.store.host_series(since, max(5.0, range_s / 360))
            events = self.store.health_events(since)
        return {**latest, "history": history, "events": events, "range_s": range_s}
