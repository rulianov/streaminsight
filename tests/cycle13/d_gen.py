#!/usr/bin/env python3
"""Stepped-bitrate MPEG-TS generator for the cycle 13 gates (runs in the cluster, in the probe-worker image; stdlib only).

    ffmpeg ... -f mpegts - | python d_gen.py --dest 127.0.0.1:5000 --rate-file /work/rate [--mbps 20]

Real TS packets from stdin (a low-bitrate H.264 + AAC service, so the stream stays decodable and CC-correct) are forwarded in 1316-byte datagrams
(7 TS packets) paced at the rate in --rate-file (Mb/s, re-read every 0.5 s); any shortfall is padded with null packets (PID 0x1FFF), which need no
continuity counter. `echo 40 > /work/rate` steps the bitrate WITHOUT restarting the stream: no reconnect, no gap. The source bitrate seen by the
probe is the total TS rate (null packets included, as legacy's `bitrate_bps` counts them) [unverified for the probe's analyser: gate T0 checks that
the KV `metrics.bitrate_bps` follows the file within 2 %].
"""
from __future__ import annotations

import argparse
import collections
import socket
import sys
import threading
import time

TS = 188
PER_DATAGRAM = 7
NULL_PACKET = bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xff" * 184


def fill(queue: "collections.deque[bytes]", packets: int) -> bytes:
    """`packets` TS packets: real ones first, null packets for the rest."""
    out = []
    for _ in range(packets):
        out.append(queue.popleft() if queue else NULL_PACKET)
    return b"".join(out)


class Pacer:
    """Accumulates the byte budget of elapsed time at the current rate; `due()` is the number of whole datagrams that may be sent now."""

    def __init__(self, mbps: float, now: float) -> None:
        self.mbps, self.last, self.credit = mbps, now, 0.0

    def due(self, now: float, mbps: float | None = None) -> int:
        if mbps is not None:
            self.mbps = mbps
        self.credit += (now - self.last) * self.mbps * 1e6 / 8
        self.last = now
        count = int(self.credit // (TS * PER_DATAGRAM))
        self.credit -= count * TS * PER_DATAGRAM
        return count


def reader(stream, queue: "collections.deque[bytes]", limit: int = 20000) -> None:
    buffer = b""
    while True:
        chunk = stream.read(TS * 64)
        if not chunk:
            return
        buffer += chunk
        while len(buffer) >= TS:
            if buffer[0] != 0x47:
                buffer = buffer[1:]
                continue
            if len(queue) < limit:
                queue.append(buffer[:TS])
            buffer = buffer[TS:]


def read_rate(path: str, default: float) -> float:
    try:
        return max(0.1, float(open(path).read().strip()))
    except (OSError, ValueError):
        return default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", default="127.0.0.1:5000")
    parser.add_argument("--rate-file", default="/work/rate")
    parser.add_argument("--mbps", type=float, default=20.0)
    args = parser.parse_args(argv)
    host, _, port = args.dest.rpartition(":")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    queue: collections.deque[bytes] = collections.deque()
    threading.Thread(target=reader, args=(sys.stdin.buffer, queue), daemon=True).start()
    rate, checked = read_rate(args.rate_file, args.mbps), time.perf_counter()
    pacer = Pacer(rate, checked)
    sent, since = 0, checked
    while True:
        now = time.perf_counter()
        if now - since >= 10:                                  # visible in the pod log: separates a generator problem from a probe problem
            print(f"gen target {rate:.2f} Mb/s achieved {sent * 1316 * 8 / (now - since) / 1e6:.2f} Mb/s queue {len(queue)}", file=sys.stderr, flush=True)
            sent, since = 0, now
        if now - checked >= 0.5:
            rate, checked = read_rate(args.rate_file, rate), now
        for _ in range(pacer.due(now, rate)):
            sock.sendto(fill(queue, PER_DATAGRAM), (host, int(port)))
            sent += 1
        time.sleep(0.004)


if __name__ == "__main__":
    sys.exit(main())
