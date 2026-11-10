"""c14-nodeprobe: node and cgroup measures from /proc and /sys (hostPID + hostNetwork, read-only hostPath of the cgroup tree and the k3s datastore directory), every 5 s, published to the
bench NATS as one JSON document per sample. No SYS_PTRACE and no mount of the host root: everything read here is world-readable (/proc/stat, meminfo, pressure, net/*, <pid>/stat).

All parsers take TEXT (testable, no host access); `NodeSampler` keeps the previous counters to turn them into rates. The host mounts are read only; nothing is written.
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from typing import Any, Callable

CLK_TCK = 100.0


def parse_stat(text: str) -> tuple[dict[str, int], dict[int, dict[str, int]]]:
    """/proc/stat -> (total cpu jiffies by field, per-cpu). Fields: user nice system idle iowait irq softirq steal."""
    names = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")
    total: dict[str, int] = {}
    per: dict[int, dict[str, int]] = {}
    for line in text.splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        values = dict(zip(names, (int(x) for x in parts[1:9])))
        if parts[0] == "cpu":
            total = values
        else:
            per[int(parts[0][3:])] = values
    return total, per


def busy_pct(prev: dict[str, int], cur: dict[str, int]) -> float:
    d = {k: cur[k] - prev[k] for k in cur}
    total = sum(d.values())
    idle = d["idle"] + d["iowait"]
    return 100.0 * (total - idle) / total if total > 0 else 0.0


def softirq_share_pct(prev: dict[int, dict[str, int]], cur: dict[int, dict[str, int]]) -> tuple[float, int]:
    """(max over CPUs of softirq jiffies / all jiffies in the interval, that cpu). The 'softirq share on any one CPU' of the guard table."""
    best, cpu = 0.0, -1
    for n, now in cur.items():
        if n not in prev:
            continue
        d = {k: now[k] - prev[n][k] for k in now}
        total = sum(d.values())
        share = 100.0 * d["softirq"] / total if total > 0 else 0.0
        if share > best:
            best, cpu = share, n
    return best, cpu


def softirq_cores(prev: dict[str, int], cur: dict[str, int], ncpu: int) -> float:
    """Whole-node softirq time in CPU cores over the interval: softirq jiffies / all jiffies x number of CPUs (stage M: socket-lookup cost per 50 sockets)."""
    d = {k: cur[k] - prev[k] for k in cur}
    total = sum(d.values())
    return ncpu * d["softirq"] / total if total > 0 else 0.0


def parse_pressure(text: str) -> dict[str, float]:
    """/proc/pressure/* -> {"some_avg10": x, "full_avg10": y, ...}"""
    out: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        for kv in parts[1:]:
            k, _, v = kv.partition("=")
            if k.startswith("avg") or k == "total":
                out[f"{parts[0]}_{k}"] = float(v)
    return out


def parse_meminfo(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        fields = rest.split()
        if fields:
            out[name] = int(fields[0]) * (1024 if len(fields) > 1 and fields[1].lower() == "kb" else 1)
    return out


def parse_snmp_udp(text: str) -> dict[str, int]:
    lines = [l for l in text.splitlines() if l.startswith("Udp:")]
    if len(lines) < 2:
        return {}
    return dict(zip(lines[0].split()[1:], (int(x) for x in lines[1].split()[1:])))


BENCH_GROUP_SUFFIX = "0EFFEF"          # 239.255.14.x as /proc prints it (host byte order hex): xx0EFFEF


def parse_proc_udp(text: str) -> list[tuple[str, int, int, int]]:
    """/proc/net/udp (and udp6) -> [(local address hex, local port, inode, drops)]; the drops column is the socket's own receive-buffer drop counter."""
    out = []
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 13:
            continue
        addr, _, port = cols[1].rpartition(":")
        try:
            out.append((addr, int(port, 16), int(cols[9]), int(cols[12])))
        except ValueError:
            continue
    return out


def parse_port_ranges(text: str) -> list[range]:
    """'5000-5300,6000' -> [range(5000, 5301), range(6000, 6001)]"""
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if part:
            lo, _, hi = part.partition("-")
            out.append(range(int(lo), int(hi or lo) + 1))
    return out


def is_bench_udp_socket(addr: str, port: int, bench_ports: list[range]) -> bool:
    """A socket is the bench's own when it is bound to a bench group (239.255.14.0/24) or to a port reserved for the bench (stage M, INADDR_ANY runs)."""
    return (len(addr) == 8 and addr.upper().endswith(BENCH_GROUP_SUFFIX)) or any(port in r for r in bench_ports)


def parse_softnet(text: str) -> dict[str, int]:
    """/proc/net/softnet_stat: hex columns per CPU: processed, dropped, time_squeeze. Summed over CPUs."""
    processed = dropped = squeeze = 0
    for line in text.splitlines():
        cols = line.split()
        if len(cols) >= 3:
            processed += int(cols[0], 16)
            dropped += int(cols[1], 16)
            squeeze += int(cols[2], 16)
    return {"processed": processed, "dropped": dropped, "time_squeeze": squeeze}


def count_nfs_mounts(mountinfo: str) -> int:
    n = 0
    for line in mountinfo.splitlines():
        if " - nfs" in line:
            n += 1
    return n


def parse_cgroup_stat(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        k, _, v = line.partition(" ")
        if v.strip().isdigit():
            out[k] = int(v)
    return out


def parse_smaps_rollup_pss(text: str) -> int:
    for line in text.splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1]) * 1024
    return 0


def proc_cpu_seconds(stat_text: str) -> float:
    """utime + stime of one /proc/<pid>/stat (the command name may contain spaces and parentheses)."""
    rest = stat_text[stat_text.rindex(")") + 2:].split()
    return (int(rest[11]) + int(rest[12])) / CLK_TCK


def _read(path: str) -> str:
    try:
        with open(path) as handle:
            return handle.read()
    except OSError:
        return ""


class NodeSampler:
    """One `sample()` call = one document. `proc` and `sys_cgroup` are the (host) mount points; `clock` is injectable."""

    def __init__(self, proc: str = "/proc", cgroup_root: str = "/sys/fs/cgroup", root_fs: str = "/", db_dir: str = "/var/lib/rancher/k3s/server/db",
                 clock: Callable[[], float] = time.time, k3s_comm: str = "k3s-server", bench_udp_ports: str = "5000-5300") -> None:
        self.proc, self.cgroup_root, self.root_fs, self.db_dir, self.clock, self.k3s_comm = proc, cgroup_root, root_fs, db_dir, clock, k3s_comm
        self.bench_ports = parse_port_ranges(bench_udp_ports)
        self._udp_drops: dict[int, int] = {}              # socket inode -> its last drops figure (bench sockets only)
        self._bench_drops_total = 0
        self._prev: dict[str, Any] | None = None
        self._cpu_hist: deque[tuple[float, float]] = deque()
        self._k3s_hist: deque[tuple[float, float]] = deque()
        self._k3s_pid: int | None = None
        self._db_base: int | None = None

    def _bench_udp_drops(self) -> int:
        """Cumulative drops of the bench's OWN UDP sockets (monotonic: a closed socket keeps what it had counted): the guard subtracts it from the node's UDP errors, so only drops of
        sockets that are not the bench's (the real receivers) are 'over baseline'. Needs the host network namespace (hostNetwork) to see the host's sockets."""
        seen: dict[int, int] = {}
        for name in ("udp", "udp6"):
            for addr, port, inode, drops in parse_proc_udp(_read(f"{self.proc}/net/{name}")):
                if is_bench_udp_socket(addr, port, self.bench_ports):
                    seen[inode] = drops
        for inode, drops in seen.items():
            self._bench_drops_total += max(0, drops - self._udp_drops.get(inode, 0))
        self._udp_drops = seen
        return self._bench_drops_total

    def find_k3s(self) -> int | None:
        try:
            for name in os.listdir(self.proc):
                if name.isdigit():
                    comm = _read(f"{self.proc}/{name}/comm").strip()
                    if comm in (self.k3s_comm, "k3s"):
                        return int(name)
        except OSError:
            pass
        return None

    def sample(self) -> dict[str, Any]:
        now = self.clock()
        total, per = parse_stat(_read(f"{self.proc}/stat"))
        out: dict[str, Any] = {"ts": now}
        if self._prev:
            busy = busy_pct(self._prev["total"], total)
            share, cpu = softirq_share_pct(self._prev["per"], per)
            self._cpu_hist.append((now, busy))
            while self._cpu_hist and now - self._cpu_hist[0][0] > 60:
                self._cpu_hist.popleft()
            out["node_cpu_busy_pct"] = sum(v for _, v in self._cpu_hist) / len(self._cpu_hist)        # 60 s average (guard table)
            out["node_cpu_busy_pct_instant"] = busy
            out["softirq_max_cpu_pct"], out["softirq_cpu"] = share, cpu
            out["softirq_cores"] = softirq_cores(self._prev["total"], total, max(1, len(per)))
        mem = parse_meminfo(_read(f"{self.proc}/meminfo"))
        if "MemAvailable" in mem:
            out["mem_available_gib"] = mem["MemAvailable"] / 2**30
            out["mem_total_gib"] = mem.get("MemTotal", 0) / 2**30
        for res in ("cpu", "memory", "io"):
            p = parse_pressure(_read(f"{self.proc}/pressure/{res}"))
            if p:
                key = {"cpu": "psi_cpu_some_avg10", "memory": "psi_mem_full_avg10", "io": "psi_io_some_avg10"}[res]
                out[key] = p.get({"cpu": "some_avg10", "memory": "full_avg10", "io": "some_avg10"}[res], 0.0)
        try:
            st = os.statvfs(self.root_fs)
            out["rootfs_free_gb"] = st.f_bavail * st.f_frsize / 1e9
            out["rootfs_free_pct"] = 100.0 * st.f_bavail / max(1, st.f_blocks)
        except OSError:
            pass
        udp = parse_snmp_udp(_read(f"{self.proc}/net/snmp"))
        out["udp_in_datagrams"] = udp.get("InDatagrams", 0)
        out["udp_rcvbuf_errors"] = udp.get("RcvbufErrors", 0)
        out["udp_in_errors"] = udp.get("InErrors", 0)
        out["udp_bench_drops_total"] = self._bench_udp_drops()
        out.update({f"softnet_{k}": v for k, v in parse_softnet(_read(f"{self.proc}/net/softnet_stat")).items()})
        out["nfs_mounts"] = count_nfs_mounts(_read(f"{self.proc}/self/mountinfo"))
        # k3s server CPU (2 min average) and the datastore
        pid = self._k3s_pid or self.find_k3s()
        if pid:
            self._k3s_pid = pid
            text = _read(f"{self.proc}/{pid}/stat")
            if text:
                cpu_s = proc_cpu_seconds(text)
                self._k3s_hist.append((now, cpu_s))
                while len(self._k3s_hist) > 1 and now - self._k3s_hist[0][0] > 120:
                    self._k3s_hist.popleft()
                t0, c0 = self._k3s_hist[0]
                if now > t0:
                    out["k3s_cpu_cores"] = (cpu_s - c0) / (now - t0)
                out["k3s_rss_bytes"] = int(_read(f"{self.proc}/{pid}/statm").split()[1] or 0) * 4096 if _read(f"{self.proc}/{pid}/statm") else 0
            else:
                self._k3s_pid = None
        size = 0
        for name in ("state.db", "state.db-wal", "state.db-shm"):
            try:
                size += os.stat(f"{self.db_dir}/{name}").st_size
            except OSError:
                pass
        if size:
            if self._db_base is None:
                self._db_base = size
            out["kine_bytes"] = size
            out["kine_growth_gib"] = (size - self._db_base) / 2**30
        self._prev = {"total": total, "per": per}
        return out


def pod_cgroups(cgroup_root: str, uid: str) -> list[str]:
    """Directories of one pod under kubepods.slice (cgroup v2, systemd driver: the uid has dashes turned into underscores)."""
    u = uid.replace("-", "_")
    found: list[str] = []
    base = f"{cgroup_root}/kubepods.slice"
    for qos in ("", "kubepods-burstable.slice", "kubepods-besteffort.slice"):
        d = f"{base}/{qos}" if qos else base
        try:
            for name in os.listdir(d):
                if u in name and name.endswith(".slice"):
                    found.append(f"{d}/{name}")
        except OSError:
            pass
    return found


def pod_cgroup_sample(dirs: list[str]) -> dict[str, Any]:
    """Sum over the cgroup directories of one pod (pod level slice): memory.current, memory.peak, memory.stat (anon, file, sock, kernel), cpu.stat usage and throttling."""
    out: dict[str, Any] = {"memory_current": 0, "memory_peak": 0, "anon": 0, "file": 0, "sock": 0, "kernel": 0, "cpu_usage_usec": 0, "nr_throttled": 0, "throttled_usec": 0}
    for d in dirs:
        for key, fname in (("memory_current", "memory.current"), ("memory_peak", "memory.peak")):
            text = _read(f"{d}/{fname}").strip()
            out[key] += int(text) if text.isdigit() else 0
        stat = parse_cgroup_stat(_read(f"{d}/memory.stat"))
        for k in ("anon", "file", "sock", "kernel"):
            out[k] += stat.get(k, 0)
        cpu = parse_cgroup_stat(_read(f"{d}/cpu.stat"))
        out["cpu_usage_usec"] += cpu.get("usage_usec", 0)
        out["nr_throttled"] += cpu.get("nr_throttled", 0)
        out["throttled_usec"] += cpu.get("throttled_usec", 0)
    return out


def run(nats_url: str, interval_s: float = 5.0, subject: str = "c14.node.sample") -> int:                       # pragma: no cover (needs a host and NATS)
    import asyncio

    import nats

    async def main() -> None:
        nc = await nats.connect(nats_url, connect_timeout=5, max_reconnect_attempts=-1, name="c14-nodeprobe")
        sampler = NodeSampler(proc=os.environ.get("C14_PROC", "/proc"), cgroup_root=os.environ.get("C14_CGROUP", "/sys/fs/cgroup"),
                              root_fs=os.environ.get("C14_ROOTFS", "/"), db_dir=os.environ.get("C14_DBDIR", "/var/lib/rancher/k3s/server/db"),
                              bench_udp_ports=os.environ.get("C14_BENCH_UDP_PORTS", "5000-5300"))
        from .kubeapi import KubeApi
        from . import BENCH_NAMESPACES
        api = KubeApi()
        while True:
            doc = sampler.sample()
            pods = {}
            try:
                for ns in BENCH_NAMESPACES[:1]:
                    for pod in api.list("pods", ns, "streaminsight.io/bench=c14"):
                        uid = pod["metadata"]["uid"]
                        dirs = pod_cgroups(sampler.cgroup_root, uid)
                        if dirs:
                            pods[pod["metadata"]["name"]] = pod_cgroup_sample(dirs)
            except Exception:                                       # noqa: BLE001  (a failed pod list must not stop node samples)
                pass
            doc["pods"] = pods
            await nc.publish(subject, json.dumps(doc, separators=(",", ":")).encode())
            await asyncio.sleep(interval_s)
    asyncio.run(main())
    return 0
