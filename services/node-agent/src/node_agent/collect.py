"""One sample of the node (design 3.2). The agent does no arithmetic beyond what legacy `collect()` did (psutil's `cpu_percent()` between calls):
counters are published raw, health-service computes deltas and rates. A group that cannot be read goes into `errors[]` and the rest is still
published (a partial sample is better than none).

Every path comes from an injectable root (`proc_root`, `sys_root`, `cgroup_root`) so the unit tests run on fixture trees; the process reads the real
/proc and /sys of the HOST network namespace because the pod is hostNetwork."""
from __future__ import annotations

import os
import platform
import re
import time
from pathlib import Path
from typing import Any, Callable, Protocol

from .config import Config
from .legacy_vendored import network_interfaces

POD_DIR = re.compile(r"(?:^|[-_.])pod([0-9a-f]{8}[-_][0-9a-f]{4}[-_][0-9a-f]{4}[-_][0-9a-f]{4}[-_][0-9a-f]{12})(?:\.slice)?$")
MAX_SCAN_DEPTH = 4


class Host(Protocol):
    def cpu_percent(self) -> float: ...
    def cpu_count(self) -> int | None: ...
    def loadavg(self) -> list[float]: ...
    def memory(self) -> dict[str, Any]: ...
    def swap(self) -> dict[str, Any]: ...
    def boot_time(self) -> float: ...
    def net_counters(self) -> dict[str, Any]: ...
    def net_stats(self) -> dict[str, Any]: ...
    def disk_usage(self, path: str) -> dict[str, Any]: ...


class PsutilHost:
    """The real host values through psutil (pinned to legacy's version)."""

    def __init__(self) -> None:
        import psutil
        self.p = psutil
        self.p.cpu_percent()                                       # prime: the first call always answers 0.0

    def cpu_percent(self) -> float:
        return self.p.cpu_percent()

    def cpu_count(self) -> int | None:
        return self.p.cpu_count()

    def loadavg(self) -> list[float]:
        return list(os.getloadavg())

    def memory(self) -> dict[str, Any]:
        m = self.p.virtual_memory()
        return {"total_bytes": m.total, "available_bytes": m.available, "used_percent": m.percent}

    def swap(self) -> dict[str, Any]:
        s = self.p.swap_memory()
        return {"total_bytes": s.total, "used_bytes": s.used, "used_percent": s.percent}

    def boot_time(self) -> float:
        return self.p.boot_time()

    def net_counters(self) -> dict[str, Any]:
        return self.p.net_io_counters(pernic=True)

    def net_stats(self) -> dict[str, Any]:
        return self.p.net_if_stats()

    def disk_usage(self, path: str) -> dict[str, Any]:
        u = self.p.disk_usage(path)
        return {"total_bytes": u.total, "free_bytes": u.free, "used_percent": u.percent}


def _text(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def _int(text: str, default: int | None = None) -> int | None:
    try:
        return int(text.strip())
    except ValueError:
        return default


def parse_udp(snmp: str) -> dict[str, int]:
    """Every numeric `Udp:` column of /proc/net/snmp (legacy used RcvbufErrors and InErrors; the rest is additive)."""
    lines = [line.split() for line in snmp.splitlines()]
    for head, values in zip(lines, lines[1:]):
        if head and head[0] == "Udp:" and values[0] == "Udp:" and len(values) > 1 and values[1].isdigit():
            return {name: int(v) for name, v in zip(head[1:], values[1:]) if v.isdigit()}
    return {}


def parse_softnet(text: str) -> dict[str, int]:
    rows = [line.split() for line in text.splitlines() if line.strip()]
    out = {"processed": 0, "dropped": 0, "time_squeeze": 0}
    for row in rows:
        try:
            out["processed"] += int(row[0], 16)
            out["dropped"] += int(row[1], 16) if len(row) > 1 else 0
            out["time_squeeze"] += int(row[2], 16) if len(row) > 2 else 0
        except ValueError:
            continue
    return out


def parse_oom_kill(vmstat: str) -> int | None:
    for line in vmstat.splitlines():
        if line.startswith("oom_kill "):
            return int(line.split()[1])
    return None


def parse_sockstat_udp(text: str) -> dict[str, int]:
    for line in text.splitlines():
        if line.startswith("UDP:"):
            parts = line.split()
            kv = dict(zip(parts[1::2], parts[2::2]))
            return {"inuse": int(kv.get("inuse", 0)), "mem_pages": int(kv.get("mem", 0))}
    return {"inuse": 0, "mem_pages": 0}


def uid_of(dirname: str) -> str | None:
    m = POD_DIR.search(dirname)
    return m.group(1).replace("_", "-") if m else None


def _cpu_usage_usec(text: str) -> int | None:
    for line in text.splitlines():
        if line.startswith("usage_usec "):
            return int(line.split()[1])
    return None


def _kv_value(text: str, key: str) -> int | None:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == key and parts[1].isdigit():
            return int(parts[1])
    return None


def scan_pods(root: Path, limit: int) -> tuple[dict[str, list[int | None]], int]:
    """Pod-level cgroup v2 files of every pod directory below `root`, keyed by pod UID. Layout agnostic (cgroupfs `kubepods/burstable/pod<uid>`,
    systemd `kubepods-burstable-pod<uid>.slice` inside `kubepods.slice`): walk at most MAX_SCAN_DEPTH levels and never descend into a pod directory
    (containers below it are not read: pod totals only). Returns (uid -> [cpu_usage_usec, memory_current, inactive_file, oom_kill, pids_current], truncated)."""
    pods: dict[str, list[int | None]] = {}
    truncated = 0

    def walk(path: Path, depth: int) -> None:
        nonlocal truncated
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            uid = uid_of(entry.name)
            if uid is not None:
                if len(pods) >= limit:
                    truncated += 1
                    continue
                d = Path(entry.path)
                pods[uid] = [_cpu_usage_usec(_text(d / "cpu.stat")), _int(_text(d / "memory.current")),
                             _kv_value(_text(d / "memory.stat"), "inactive_file"), _kv_value(_text(d / "memory.events"), "oom_kill"),
                             _int(_text(d / "pids.current"))]
            elif depth < MAX_SCAN_DEPTH:
                walk(Path(entry.path), depth + 1)
    walk(root, 1)
    return pods, truncated


class Collector:
    def __init__(self, cfg: Config, host: Host | None = None, clock: Callable[[], float] = time.time,
                 interfaces: Callable[[], list[dict[str, str]]] = network_interfaces) -> None:
        self.cfg = cfg
        self.host = host or PsutilHost()
        self.clock = clock
        self.interfaces = interfaces
        self.proc, self.sys = Path(cfg.proc_root), Path(cfg.sys_root)
        self.include = re.compile(cfg.nic_include) if cfg.nic_include else None
        self.exclude = re.compile(cfg.nic_exclude) if cfg.nic_exclude else None

    # ------------------------------------------------------------------ NIC filter (design 3.3)
    def nic_wanted(self, name: str) -> bool:
        if self.exclude and self.exclude.search(name):
            return False
        if self.include and self.include.search(name):
            return True
        base = self.sys / "class" / "net" / name
        return (base / "device").exists() or (base / "bonding").exists() or (self.proc / "net" / "vlan" / name).exists()

    def _nic_extra(self, name: str) -> dict[str, int]:
        stats = self.sys / "class" / "net" / name / "statistics"
        return {key: _int(_text(stats / key), 0) or 0 for key in ("rx_missed_errors", "rx_fifo_errors", "rx_over_errors")}

    def interfaces_block(self) -> list[dict[str, Any]]:
        counters, stats = self.host.net_counters(), self.host.net_stats()
        out = []
        for name in sorted(counters):
            if not self.nic_wanted(name):
                continue
            c = counters[name]
            st = stats.get(name)
            out.append({"name": name, "up": st.isup if st else None, "speed_mbps": st.speed if st else 0, "rx_bytes": c.bytes_recv,
                        "tx_bytes": c.bytes_sent, "rx_errors": c.errin, "rx_drops": c.dropin, "tx_errors": c.errout, "tx_drops": c.dropout,
                        **self._nic_extra(name)})
        return out

    # ------------------------------------------------------------------ groups
    def disks_block(self) -> list[dict[str, Any]]:
        out = []
        for label, mount, display in self.cfg.node_disks:
            target = Path(mount)
            while not target.exists() and target != target.parent:
                target = target.parent
            u = self.host.disk_usage(str(target))
            out.append({"label": label, "path": display, "total_bytes": u["total_bytes"], "free_bytes": u["free_bytes"], "used_percent": u["used_percent"]})
        return out

    def sample(self, seq: int) -> dict[str, Any]:
        """The `si.node.state` v1 value (schema api/events/node-state.kv.schema.json)."""
        now = self.clock()
        errors: list[str] = []
        doc: dict[str, Any] = {"schema": "si.node.state", "v": 1, "node": self.cfg.node_name, "agent": f"node-agent@{self.cfg.version}", "seq": seq,
                               "at": now, "hostname": platform.node(), "platform": platform.system()}

        def group(name: str, fn: Callable[[], Any]) -> Any:
            try:
                return fn()
            except Exception as exc:                               # noqa: BLE001
                errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
                return None
        boot = group("host", self.host.boot_time)
        cpu = group("host", lambda: {"percent": self.host.cpu_percent(), "cores": self.host.cpu_count(), "load": self.host.loadavg()})
        memory, swap = group("host", self.host.memory), group("host", self.host.swap)
        doc["boot_time"] = boot
        doc["cpu"], doc["memory"], doc["swap"] = cpu, memory, swap
        doc["uptime_s"] = (now - boot) if boot else None
        udp = group("kernel", lambda: parse_udp(_text(self.proc / "net" / "snmp")))
        soft = group("kernel", lambda: parse_softnet(_text(self.proc / "net" / "softnet_stat")))
        oom = group("kernel", lambda: parse_oom_kill(_text(self.proc / "vmstat")))
        doc["kernel"] = {"udp": udp or {}, "softnet": soft or {"processed": 0, "dropped": 0, "time_squeeze": 0}, "oom_kill": oom}
        net_core = {}
        for key in ("rmem_max", "rmem_default", "netdev_max_backlog"):
            v = _int(_text(self.proc / "sys" / "net" / "core" / key))
            if v is not None:
                net_core[key] = v
        doc["net_core"] = net_core
        doc["sockstat_udp"] = group("sockstat", lambda: parse_sockstat_udp(_text(self.proc / "net" / "sockstat"))) or {"inuse": 0, "mem_pages": 0}
        doc["interfaces"] = group("interfaces", self.interfaces_block) or []
        doc["ipv4"] = group("ipv4", self.interfaces) or []
        doc["disks"] = group("disks", self.disks_block) or []
        doc["errors"] = errors
        return doc

    def pods_sample(self, seq: int) -> dict[str, Any]:
        pods, truncated = scan_pods(Path(self.cfg.cgroup_root), self.cfg.max_pods)
        return {"schema": "si.node.pods", "v": 1, "node": self.cfg.node_name, "at": self.clock(), "seq": seq, "truncated": truncated, "pods": pods}
