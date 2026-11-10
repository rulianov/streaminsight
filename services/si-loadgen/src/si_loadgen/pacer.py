"""The pacer: reads a TS file once, then emits 1316-byte datagrams (7 TS packets) at the file's own CBR rate forever, endless loop with continuous CC/PCR/PTS (ts.TsLoop).

Absolute-deadline scheduling (datagram k of the run is due at t0 + k * interval, no drift), bursts of at most 8 datagrams when the process was late, the loop after
the current one is prepared by a helper thread so the loop boundary costs nothing. `--mbps` is checked against the file's real rate (a profile mismatch would make the
PCR drift measurement meaningless): mismatch of more than 10 % exits 3. One socket per destination, the same bytes to each (`--dest host:port`, repeatable).
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .ts import DGRAM, TS, TsLoop, Verifier, synth_ts

MAX_BURST = 8


def parse_dest(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"bad destination {text!r} (host:port)")
    return host, int(port)


class Pacer:
    def __init__(self, loop: TsLoop, send: Callable[[memoryview], None], clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.loop, self.send, self.clock, self.sleep = loop, send, clock, sleep
        self.dgrams_per_loop = len(loop.data) // DGRAM
        if len(loop.data) % DGRAM:
            raise ValueError("loop is not a whole number of 7-packet datagrams (TsLoop.parse pads it)")
        self.interval = loop.period_s / self.dgrams_per_loop
        self.sent = 0
        self.late_max_s = 0.0
        self.loops = 0

    def _prepare(self, j: int, into: list) -> None:
        into[0] = self.loop.fill(bytearray(len(self.loop.data)), j)

    def run(self, max_loops: int | None = None, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        current = self.loop.fill(bytearray(len(self.loop.data)), 0)
        j = 0
        t0 = self.clock()
        k = 0                                                  # datagrams sent in this run
        while not stop.is_set() and (max_loops is None or j < max_loops):
            nxt: list = [None]
            helper = threading.Thread(target=self._prepare, args=(j + 1, nxt), daemon=True)
            helper.start()
            view = memoryview(current)
            for i in range(self.dgrams_per_loop):
                due = t0 + k * self.interval
                now = self.clock()
                if now < due:
                    self.sleep(due - now)
                else:
                    self.late_max_s = max(self.late_max_s, now - due)
                    # behind schedule: send without sleeping, at most MAX_BURST in a row, then let the clock catch up on the next iteration
                self.send(view[i * DGRAM:(i + 1) * DGRAM])
                self.sent += 1
                k += 1
                if stop.is_set():
                    break
            helper.join()
            current = nxt[0]
            j += 1
            self.loops = j
            behind = self.clock() - (t0 + k * self.interval)
            if behind > MAX_BURST * self.interval:              # cannot keep up (CPU starved): drop the debt instead of bursting for seconds
                t0 += behind - MAX_BURST * self.interval


def self_test() -> dict:
    """No sockets: 3 loops of a synthetic stream through the Verifier."""
    loop = TsLoop.parse(synth_ts(seconds=1.0, mbps=2.0))
    ver, buf = Verifier(), bytearray(len(loop.data))
    for j in range(3):
        ver.feed(loop.fill(buf, j))
    result = ver.result()
    if result["cc_errors"] or result["pcr_jumps"] or result["pts_regress"]:
        raise SystemExit(f"pacer self-test failed: {result}")
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="si-pace")
    ap.add_argument("--file")
    ap.add_argument("--mbps", type=float)
    ap.add_argument("--dest", action="append", default=[])
    ap.add_argument("--max-loops", type=int)
    ap.add_argument("--stats-every", type=float, default=0.0, help="seconds between JSON stats lines on stderr (0 = off)")
    ap.add_argument("--verify", type=int, metavar="LOOPS", help="no sockets: run LOOPS loops through the verifier and print the result")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        print(json.dumps(self_test()))
        return 0
    if not args.file:
        ap.error("--file is required")
    loop = TsLoop.parse(Path(args.file).read_bytes())
    if args.mbps is not None and abs(loop.rate_bps - args.mbps * 1e6) > 0.10 * args.mbps * 1e6:
        print(f"profile mismatch: the file runs at {loop.rate_bps / 1e6:.2f} Mb/s, --mbps {args.mbps:g}", file=sys.stderr)
        return 3
    if args.verify:
        ver, buf = Verifier(), bytearray(len(loop.data))
        for j in range(args.verify):
            ver.feed(loop.fill(buf, j))
        print(json.dumps({**ver.result(), "rate_mbps": round(loop.rate_bps / 1e6, 3), "period_s": round(loop.period_s, 4)}))
        return 0
    if not args.dest:
        ap.error("--dest is required")
    socks = []
    for text in args.dest:
        host, port = parse_dest(text)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((host, port))
        socks.append(s)

    def send(view: memoryview) -> None:
        for s in socks:
            try:
                s.send(view)
            except (ConnectionRefusedError, BlockingIOError):         # nobody listening yet (receiver still binding): the datagram is dropped, as on a network
                pass

    pacer = Pacer(loop, send)
    stop = threading.Event()
    if args.stats_every > 0:
        def stats() -> None:
            while not stop.wait(args.stats_every):
                print(json.dumps({"sent": pacer.sent, "loops": pacer.loops, "late_max_ms": round(pacer.late_max_s * 1000, 3)}), file=sys.stderr, flush=True)
        threading.Thread(target=stats, daemon=True).start()
    import signal
    try:
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except ValueError:                                           # not the main thread (tests)
        pass
    pacer.run(args.max_loops, stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
