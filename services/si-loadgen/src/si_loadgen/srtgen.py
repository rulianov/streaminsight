"""c14-gen-srt-<k> (stage S): one pacer process fanning out to N local UDP ports and N `srt-live-transmit udp://127.0.0.1:60xx srt://:90xx?mode=listener` processes.

`srt-live-transmit` serves ONE caller per listener, so a generator needs one listener per probe. Pure command builders here (tested); `run()` spawns and supervises them.
At most 100 sources overall (4 generators of 25 listeners); the guard and the quota bound everything else.
"""
from __future__ import annotations

import subprocess
import sys
import time
from typing import Any

MAX_LISTENERS_PER_POD = 25
UDP_BASE, SRT_BASE = 6000, 9000
LATENCY_MS = 120


def ports(count: int) -> list[tuple[int, int]]:
    """[(udp_port, srt_port)] for the listeners of one generator pod."""
    if not 1 <= count <= MAX_LISTENERS_PER_POD:
        raise ValueError(f"1..{MAX_LISTENERS_PER_POD} listeners per generator pod")
    return [(UDP_BASE + i, SRT_BASE + i) for i in range(count)]


def srt_command(udp_port: int, srt_port: int, srt_tool: str = "srt-live-transmit") -> list[str]:
    return [srt_tool, f"udp://127.0.0.1:{udp_port}", f"srt://:{srt_port}?mode=listener&latency={LATENCY_MS}", "-s:0", "-pf:json"]


def pacer_command(asset: str, mbps: float, udp_ports: list[int], python: str = sys.executable) -> list[str]:
    cmd = [python, "-m", "si_loadgen", "pace", "--file", asset, "--mbps", f"{mbps:g}"]
    for p in udp_ports:
        cmd += ["--dest", f"127.0.0.1:{p}"]
    return cmd


def service_ports(count: int) -> list[dict[str, Any]]:
    """The ClusterIP Service ports of one generator pod (one UDP port per SRT listener)."""
    return [{"name": f"srt{i}", "port": srt, "targetPort": srt, "protocol": "UDP"} for i, (_, srt) in enumerate(ports(count))]


def run(asset: str, mbps: float, count: int) -> int:                                  # pragma: no cover (spawns real processes)
    pairs = ports(count)
    procs = [subprocess.Popen(srt_command(u, s)) for u, s in pairs]
    pace = subprocess.Popen(pacer_command(asset, mbps, [u for u, _ in pairs]))
    try:
        while True:
            for i, p in enumerate(procs):
                if p.poll() is not None:                         # a listener ended (its caller left): serve the next caller
                    procs[i] = subprocess.Popen(srt_command(*pairs[i]))
            if pace.poll() is not None:
                return 1
            time.sleep(1)
    finally:
        for p in procs + [pace]:
            p.terminate()
