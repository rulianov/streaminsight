"""Fixture trees (/proc, /sys, cgroup) and a fake host for the collector tests."""
from __future__ import annotations

import tempfile
from collections import namedtuple
from pathlib import Path
from typing import Any

from node_agent.config import Config

Counters = namedtuple("Counters", "bytes_recv bytes_sent errin errout dropin dropout")
Stats = namedtuple("Stats", "isup speed")

SNMP = """Ip: Forwarding DefaultTTL InReceives
Ip: 1 64 100
Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors InCsumErrors IgnoredMulti MemErrors
Udp: 1000 5 17 900 12 3 2 0 0
UdpLite: InDatagrams NoPorts
UdpLite: 0 0
"""
SOFTNET = "0000a000 00000003 00000001 0 0 0 0 0 0 0 0 0 0\n00000010 00000002 00000000 0 0 0 0 0 0 0 0 0 0\n"
VMSTAT = "nr_free_pages 100\noom_kill 4\npgfault 7\n"
SOCKSTAT = "sockets: used 100\nTCP: inuse 3\nUDP: inuse 9 mem 21\nUDPLITE: inuse 0\n"
UID_A = "11111111-2222-3333-4444-555555555555"
UID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class FakeHost:
    def __init__(self) -> None:
        self.cpu = 12.5
        self.fail_memory = False

    def cpu_percent(self) -> float:
        return self.cpu

    def cpu_count(self) -> int:
        return 88

    def loadavg(self) -> list[float]:
        return [3.1, 2.9, 2.8]

    def memory(self) -> dict[str, Any]:
        if self.fail_memory:
            raise OSError("no /proc/meminfo")
        return {"total_bytes": 1000, "available_bytes": 400, "used_percent": 60.0}

    def swap(self) -> dict[str, Any]:
        return {"total_bytes": 0, "used_bytes": 0, "used_percent": 0.0}

    def boot_time(self) -> float:
        return 1_762_000_000.0

    def net_counters(self) -> dict[str, Any]:
        return {"bond0": Counters(10, 20, 1, 2, 3, 4), "eth0": Counters(1, 2, 0, 0, 0, 0), "veth123": Counters(5, 5, 0, 0, 0, 0), "lo": Counters(9, 9, 0, 0, 0, 0),
                "br-custom": Counters(7, 7, 0, 0, 0, 0)}

    def net_stats(self) -> dict[str, Any]:
        return {"bond0": Stats(True, 10000), "eth0": Stats(False, 0)}

    def disk_usage(self, path: str) -> dict[str, Any]:
        return {"total_bytes": 100, "free_bytes": 30, "used_percent": 70.0}


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def make_tree(root: Path) -> Path:
    proc, sys_, cg = root / "proc", root / "sys", root / "cgroup"
    write(proc / "net" / "snmp", SNMP)
    write(proc / "net" / "softnet_stat", SOFTNET)
    write(proc / "vmstat", VMSTAT)
    write(proc / "net" / "sockstat", SOCKSTAT)
    write(proc / "sys" / "net" / "core" / "rmem_max", "134217728\n")
    write(proc / "sys" / "net" / "core" / "rmem_default", "212992\n")
    write(proc / "sys" / "net" / "core" / "netdev_max_backlog", "1000\n")
    for nic, extras in (("bond0", (1, 2, 3)), ("eth0", (0, 0, 0)), ("veth123", (0, 0, 0))):
        for name, value in zip(("rx_missed_errors", "rx_fifo_errors", "rx_over_errors"), extras):
            write(sys_ / "class" / "net" / nic / "statistics" / name, f"{value}\n")
    (sys_ / "class" / "net" / "bond0" / "bonding").mkdir(parents=True)
    (sys_ / "class" / "net" / "eth0" / "device").mkdir(parents=True)
    (sys_ / "class" / "net" / "br-custom").mkdir(parents=True)            # virtual bridge: neither physical nor bond
    (sys_ / "class" / "net" / "veth123" / "device").mkdir(parents=True)  # (excluded by name even if it had a device link)
    return root


def pod_dir(path: Path, usage: int, mem: int, inactive: int, oom: int, pids: int) -> None:
    write(path / "cpu.stat", f"usage_usec {usage}\nuser_usec 1\nsystem_usec 1\n")
    write(path / "memory.current", f"{mem}\n")
    write(path / "memory.stat", f"anon 1\ninactive_file {inactive}\nactive_file 3\n")
    write(path / "memory.events", f"low 0\nhigh 0\nmax 0\noom 0\noom_kill {oom}\n")
    write(path / "pids.current", f"{pids}\n")


def cgroupfs_layout(cg: Path) -> None:
    pod_dir(cg / "kubepods" / "burstable" / f"pod{UID_A}", 1000, 5000, 1000, 0, 7)
    pod_dir(cg / "kubepods" / f"pod{UID_B}", 2000, 6000, 2000, 1, 9)
    pod_dir(cg / "kubepods" / "burstable" / f"pod{UID_A}" / "abc123container", 1, 1, 1, 1, 1)   # below the pod level: never read


def systemd_layout(cg: Path) -> None:
    pod_dir(cg / "kubepods.slice" / "kubepods-burstable.slice" / f"kubepods-burstable-pod{UID_A.replace('-', '_')}.slice", 1000, 5000, 1000, 0, 7)
    pod_dir(cg / "kubepods.slice" / f"kubepods-pod{UID_B.replace('-', '_')}.slice", 2000, 6000, 2000, 1, 9)
    (cg / "system.slice" / "k3s.service").mkdir(parents=True)


def make_config(root: Path, **over: Any) -> Config:
    env = {"NODE_NAME": "tsanalyzer", "NA_PROC_ROOT": str(root / "proc"), "NA_SYS_ROOT": str(root / "sys"), "NA_POD_CGROUP_ROOT": str(root / "cgroup"),
           "NA_NODE_DISKS": '[{"label":"Database","mount":"%s","display":"node:/var/lib/rancher/k3s/storage"}]' % (root / "disk"), "NA_VERSION": "1.0.0"}
    env.update({k: str(v) for k, v in over.items()})
    (root / "disk").mkdir(exist_ok=True)
    return Config.from_env(env)


def tmpdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="na-test-")).resolve()
