from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from importlib.metadata import version
from pathlib import Path
from typing import Any, Callable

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
# A receiver's telemetry_drops is a lifetime counter; the Health page alerts only on losses in this window.
TELEMETRY_RECENT_S = 600.0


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


class TelemetryLossTracker:
    """Per input: lifetime `telemetry_drops` -> drops in the last `window_s` and the time of the last increase.

    The first sighting of an input is a baseline (a value > 0 there happened before observation: `last_at` None, not recent). A lower value than
    before means the receiver child restarted: the new value is the new child's own loss. Inputs no longer present are forgotten."""

    def __init__(self, window_s: float = 600.0) -> None:
        self.window_s = float(window_s)
        self.values: dict[str, int] = {}
        self.deltas: dict[str, deque] = {}
        self.last: dict[str, float | None] = {}
        self.lock = threading.Lock()

    def observe(self, rows: list[dict], now: float) -> dict[str, int]:
        """Feed the current receiver rows (`id`, `telemetry_drops`); returns the new losses per input since the previous call."""
        fresh: dict[str, int] = {}
        with self.lock:
            seen = set()
            for row in rows:
                key = row.get("id")
                if key is None:
                    continue
                key = str(key)
                value = int(row.get("telemetry_drops") or 0)
                seen.add(key)
                before = self.values.get(key)
                self.values[key] = value
                if before is None:
                    self.last.setdefault(key, None)
                    continue
                delta = value - before if value >= before else value
                if delta > 0:
                    self.deltas.setdefault(key, deque()).append((now, delta))
                    self.last[key] = now
                    fresh[key] = delta
            for key in [k for k in self.values if k not in seen]:
                self.values.pop(key, None)
                self.deltas.pop(key, None)
                self.last.pop(key, None)
            for items in self.deltas.values():
                while items and items[0][0] < now - self.window_s:
                    items.popleft()
        return fresh

    def recent(self, input_id: str, now: float) -> int:
        """Losses of this input in the last `window_s`."""
        with self.lock:
            return sum(delta for t, delta in self.deltas.get(str(input_id), ()) if t >= now - self.window_s)

    def last_at(self, input_id: str) -> float | None:
        """Time of the last observed increase (None: never, or only before observation started)."""
        with self.lock:
            return self.last.get(str(input_id))


CACHE_LABELS = {
    "proxy": "MP4 proxies",
    "frames": "Decoded frames",
    "alignment": "Old alignment files (unused)",
    "align": "Alignment signatures",
    "media-jobs": "Media job results",
    "index": "Frame indexes",
    "audio": "Audio",
    "pq-jobs": "PQ job results",
    "hdr": "HDR",
    ".trash": "Being deleted (cache cleaner)",
    ".catalog.sqlite": "Cache catalog",
}


def storage_spec(settings: dict[str, Any], capture_dir: Path, upload_dir: Path, cache_dir: Path) -> dict[str, Any]:
    """The categories the Health page sizes (design B.2). Nested roots belong to the most specific category, so the order does not matter."""
    database = Path(settings["database"])
    data_dir = database.parent
    pq_dir = Path(settings.get("pq_dir") or data_dir / "pq")
    files = [str(database), f"{database}-wal", f"{database}-shm"]
    categories: list[dict[str, Any]] = [
        {"key": "captures", "label": "Captures", "path": str(capture_dir), "kind": "dir"},
        {"key": "uploads", "label": "Uploads", "path": str(upload_dir), "kind": "dir"},
    ]
    for index, folder in enumerate(settings.get("media_dirs") or []):
        categories.append(
            {"key": f"media:{index}", "label": f"Media folder {Path(folder).name or folder}", "path": str(folder), "kind": "dir"}
        )
    categories += [
        {"key": "pq", "label": "PQ files", "path": str(pq_dir), "kind": "dir", "breakdown": True,
         "labels": {"references": "References", "outputs": "Outputs"}},
        {"key": "cache", "label": "Media cache", "path": str(cache_dir), "kind": "dir", "breakdown": True, "labels": CACHE_LABELS},
        {"key": "database", "label": "Database", "path": str(database), "kind": "files", "files": files, "breakdown": True,
         "names": dict(zip(files, ("main", "wal", "shm"))),
         "labels": {"main": "Main database", "wal": "Write-ahead log (WAL)", "shm": "Shared memory"}},
    ]
    if isinstance(settings.get("access_log"), str) and settings["access_log"]:
        categories.append({"key": "access_log", "label": "Access log", "path": settings["access_log"], "kind": "files",
                           "files": [settings["access_log"]]})
    categories.append({"key": "data_other", "label": "Other in data directory", "path": str(data_dir), "kind": "dir", "breakdown": True})
    for index, extra in enumerate(settings.get("storage_extra_paths") or []):
        if isinstance(extra, dict) and extra.get("path"):
            categories.append({"key": f"extra:{index}", "label": str(extra.get("label") or extra["path"]), "path": str(extra["path"]),
                               "kind": "dir", "breakdown": True})
    return {"categories": categories}


def _diskusage() -> Any:
    # Imported lazily: health-service loads this file on its own (no package) for its parity tests.
    from . import diskusage

    return diskusage


class StorageScanner:
    """Runs `diskusage.py` in a child process (nice 19, idle I/O class when `ionice` exists, killable) every `interval_s` and keeps the last result.

    A subprocess, not a thread: the walk stays off the GIL the receiver supervisors need and a hung network mount can be killed. A failed or timed
    out scan sets `state: error` and keeps the previous result."""

    def __init__(self, spec: dict[str, Any], interval_s: float = 300.0, timeout_s: float = 60.0, max_entries: int = 2_000_000,
                 first_delay_s: float = 30.0, runner: Callable[..., Any] = subprocess.run, clock: Callable[[], float] = time.time) -> None:
        self.spec = spec
        self.interval_s, self.timeout_s, self.max_entries = float(interval_s), float(timeout_s), int(max_entries)
        self.runner, self.clock = runner, clock
        self.lock = threading.Lock()
        self.result: dict[str, Any] | None = None
        self.state, self.error = "pending", ""
        self.next_at = clock() + float(first_delay_s)
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="storage-scan", daemon=True)

    def command(self) -> list[str]:
        cmd = [sys.executable, "-I", os.path.abspath(_diskusage().__file__)]
        ionice = shutil.which("ionice")
        return [ionice, "-c", "3", *cmd] if ionice else cmd

    def run_once(self) -> None:
        with self.lock:
            self.state = "scanning"
        request = json.dumps({"spec": self.spec, "deadline_s": self.timeout_s, "max_entries": self.max_entries})
        try:
            done = self.runner(self.command(), input=request, capture_output=True, text=True, timeout=self.timeout_s + 10)
            if done.returncode != 0:
                lines = (done.stderr or "").strip().splitlines()
                raise RuntimeError(lines[-1] if lines else f"exit code {done.returncode}")
            result = json.loads(done.stdout)
            with self.lock:
                self.result, self.state, self.error = result, "ok", ""
        except subprocess.TimeoutExpired:
            with self.lock:
                self.state, self.error = "error", f"disk usage scan did not finish in {self.timeout_s + 10:.0f} s"
        except (OSError, ValueError, RuntimeError) as exc:
            with self.lock:
                self.state, self.error = "error", f"disk usage scan failed: {exc}"[:300]
        finally:
            with self.lock:
                self.next_at = self.clock() + self.interval_s

    def _run(self) -> None:
        while not self.stop_event.is_set():
            wait = self.next_at - self.clock()
            if wait > 0:
                self.stop_event.wait(min(wait, 5.0))
                continue
            self.run_once()

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def report(self, partitions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        with self.lock:
            result, state, error, next_at = self.result, self.state, self.error, self.next_at
        return _diskusage().report(result, self.spec, state, error, self.interval_s, next_at, partitions or [])


def partitions() -> list[dict[str, Any]]:
    """Mount points and filesystem types (psutil); used to name the filesystem of each category."""
    try:
        found = psutil.disk_partitions(all=False)
    except (OSError, psutil.Error):
        return []
    out: list[dict[str, Any]] = []
    for p in found:
        # Cycle 31 C3: a Docker container bind-mounts single files (/etc/hosts, /etc/resolv.conf, ...): not filesystems to report.
        if os.path.isfile(p.mountpoint):
            continue
        row: dict[str, Any] = {"mount": p.mountpoint, "fstype": p.fstype}
        if p.mountpoint == "/" and p.fstype == "overlay":
            row["label"] = "container root"
        out.append(row)
    return out


class HealthSampler:
    def __init__(self, paths: dict[str, Path], store: Any = None, receivers: Callable[[], list[dict[str, Any]]] | None = None,
                 storage: StorageScanner | None = None, telemetry_window_s: float = TELEMETRY_RECENT_S) -> None:
        self.paths = paths
        self.store = store
        self.receivers = receivers
        self.storage = storage
        self.telemetry = TelemetryLossTracker(telemetry_window_s)
        self.partitions: list[dict[str, Any]] = []
        self.partitions_at = 0.0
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
        if self.storage:
            self.storage.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.storage:
            self.storage.stop()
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

    def _detect_telemetry(self, fresh: dict[str, int]) -> None:
        """TELEMETRY_LOSS per input, coalesced like the other counters (one event per input per EVENT_INTERVAL_S)."""
        codes = {f"TELEMETRY_LOSS:{key}" for key in fresh} | {
            code for code, count in self.pending.items() if code.startswith("TELEMETRY_LOSS:") and count
        }
        for code in sorted(codes):
            key = code.split(":", 1)[1]
            name = key.replace("{", "{{").replace("}", "}}")
            self._counter(
                code,
                fresh.get(key, 0),
                "warning",
                "receiver",
                f"{name}: {{count}} receiver update(s) lost; StreamInsight did not read the receiver's telemetry in time",
            )

    def observe_receivers(self, now: float) -> dict[str, int]:
        if not self.receivers:
            return {}
        return self.telemetry.observe(self.receivers(), now)

    def storage_report(self) -> dict[str, Any] | None:
        if not self.storage:
            return None
        now = time.time()
        if now - self.partitions_at > 300:
            self.partitions, self.partitions_at = partitions(), now
        return self.storage.report(self.partitions)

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
            "deployment": os.environ.get("STREAMSCOPE_DEPLOYMENT", "native"),  # cycle 31 C2
            "image": os.environ.get("STREAMSCOPE_IMAGE", ""),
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
                storage = self.storage_report()
                if storage is not None:
                    report["storage"] = storage
                fresh = self.observe_receivers(report["at"])
                with self.lock:
                    self.latest = report
                    self.history.append(sample)
                if self.store:
                    self.store.host_metric(sample)
                    self._detect(report)
                    self._detect_telemetry(fresh)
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
