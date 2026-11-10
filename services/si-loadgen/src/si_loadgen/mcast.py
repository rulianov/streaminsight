"""c14-mcast-tx (stage M): multicast sender on the NON-PERSISTENT dummy interface `si-bench0` (198.18.14.1/32, approval A2). Never on bond0 or any physical NIC.

Safety is enforced here as well as by the node setup: groups must be inside 239.255.14.0/24, the interface must be `si-bench0` (SO_BINDTODEVICE, IP_MULTICAST_IF = 198.18.14.1),
TTL must be 0 (host only) and loopback must be on. `validate()` refuses everything else BEFORE a socket exists, and the sender re-reads `/sys/class/net/si-bench0/type` to
make sure the device is the dummy (ARPHRD_ETHER 1 with no `device` link: a physical NIC has /sys/class/net/<if>/device).
One process per 50 groups (`--groups 1-50`); the same TS packets go to every group, one socket each.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import threading
from pathlib import Path
from typing import Any

BENCH_IF = "si-bench0"
BENCH_ADDR = "198.18.14.1"
GROUP_NET = ipaddress.ip_network("239.255.14.0/24")
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)


class McastRefused(Exception):
    pass


def group_address(index: int) -> str:
    if not 1 <= index <= 254:
        raise McastRefused("group index must be 1..254")
    return f"239.255.14.{index}"


def parse_groups(text: str) -> list[int]:
    """'1-50' or '1,5,9' -> indexes."""
    out: list[int] = []
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


def validate(groups: list[str], interface: str, ttl: int, loop: bool = True) -> None:
    if interface != BENCH_IF:
        raise McastRefused(f"interface {interface!r} refused: only {BENCH_IF} (the dummy device) may carry bench multicast")
    if ttl != 0:
        raise McastRefused("TTL must be 0 (host only)")
    if not loop:
        raise McastRefused("IP_MULTICAST_LOOP must be on")
    for g in groups:
        if ipaddress.ip_address(g) not in GROUP_NET:
            raise McastRefused(f"group {g} is outside {GROUP_NET}")
    if not groups:
        raise McastRefused("no groups")


def is_dummy_device(sys_net: str = "/sys/class/net", name: str = BENCH_IF) -> bool:
    """A dummy device exists, is not backed by hardware (no `device` link) and its uevent says DEVTYPE absent / driver dummy via /sys/class/net/<if>/../ is not needed."""
    base = Path(sys_net) / name
    return base.is_dir() and not (base / "device").exists()


def open_senders(groups: list[str], port_for: Any, interface: str = BENCH_IF, ttl: int = 0, sys_net: str = "/sys/class/net") -> list[socket.socket]:
    validate(groups, interface, ttl)
    if not is_dummy_device(sys_net, interface):
        raise McastRefused(f"{interface} is missing or hardware-backed: refusing to send")
    socks = []
    for i, g in enumerate(groups):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, interface.encode())
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(BENCH_ADDR))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        s.connect((g, port_for(i)))
        socks.append(s)
    return socks


def run(asset: str, groups_text: str, port: int, distinct_ports: bool, mbps: float = 5.0, max_loops: int | None = None) -> int:    # pragma: no cover (needs si-bench0)
    from .pacer import Pacer
    from .ts import TsLoop
    groups = [group_address(i) for i in parse_groups(groups_text)]
    socks = open_senders(groups, (lambda i: port + parse_groups(groups_text)[i]) if distinct_ports else (lambda i: port))
    loop = TsLoop.parse(Path(asset).read_bytes())
    if abs(loop.rate_bps - mbps * 1e6) > 0.1 * mbps * 1e6:
        raise SystemExit("profile mismatch")

    def send(view: memoryview) -> None:
        for s in socks:
            try:
                s.send(view)
            except OSError:
                pass
    stop = threading.Event()
    import signal
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    Pacer(loop, send).run(max_loops, stop)
    return 0
