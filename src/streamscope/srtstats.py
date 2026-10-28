"""SRT link statistics from srt-live-transmit JSON reports (libsrt counters).

Run with "-f" so every report carries cumulative counters for the current connection; per-second
values are derived here, so the report frequency does not affect the numbers.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

COUNTERS = ("packets", "packetsUnique", "packetsLost", "packetsDropped", "packetsRetransmitted", "packetsBelated",
            "bytes", "bytesLost", "bytesDropped")
WINDOW_S = 900
SRT_DEFAULT_LATENCY_MS = 120
# Haivision SRT deployment guidance: latency as a multiple of RTT for the worst expected loss rate.
RTT_MULTIPLIERS = ((1.0, 3), (3.0, 4), (7.0, 6), (10.0, 8), (float("inf"), 10))


def rtt_multiplier(loss_percent: float) -> int:
    return next(multiplier for limit, multiplier in RTT_MULTIPLIERS if loss_percent <= limit)


def _loss_percent(lost: int, unique: int) -> float:
    return lost * 100.0 / (unique + lost) if unique + lost else 0.0


class SrtStats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.latest: dict[str, Any] | None = None
        self.fresh = False
        self.sid: int | None = None
        self.previous = dict.fromkeys(COUNTERS, 0)
        self.totals = dict.fromkeys(COUNTERS, 0)
        self.connection = dict.fromkeys(COUNTERS, 0)
        self.history: deque[dict[str, Any]] = deque(maxlen=WINDOW_S)
        self.connected = False
        self.connected_at: float | None = None
        self.connects: deque[float] = deque(maxlen=100)
        self.summary: dict[str, Any] = {}

    def feed(self, report: dict[str, Any]) -> None:
        recv = report.get("recv") or {}
        with self.lock:
            restarted = self.latest is not None and recv.get("packets", 0) < (self.latest.get("recv") or {}).get("packets", 0)
            if report.get("sid") != self.sid or restarted:
                self.sid = report.get("sid")
                self.previous = dict.fromkeys(COUNTERS, 0)
                self.connection = dict.fromkeys(COUNTERS, 0)
                self.connected_at = time.time()
                self.connects.append(self.connected_at)
            self.latest, self.fresh, self.connected = report, True, True

    def disconnected(self) -> None:
        with self.lock:
            if self.latest:
                recv = self.latest.get("recv") or {}
                for key in COUNTERS:
                    delta = max(int(recv.get(key, 0)) - self.previous[key], 0)
                    self.totals[key] += delta
                    self.connection[key] += delta
            self.connected = False
            self.sid = None
            self.latest = None
            self.previous = dict.fromkeys(COUNTERS, 0)
            self.summary = {"connected": False, "rtt_ms": None, "dropped_60s": 0, "loss_percent_60s": 0.0}

    def tick(self, now: float) -> dict[str, int]:
        """Close one ~1 s interval; returns that interval's counter deltas."""
        with self.lock:
            if not self.latest:
                self.history.append({"t": now, "connected": False, **dict.fromkeys(COUNTERS, 0)})
                return dict.fromkeys(COUNTERS, 0)
            recv, link = self.latest.get("recv") or {}, self.latest.get("link") or {}
            current = {key: int(recv.get(key, 0)) for key in COUNTERS}
            delta = {key: max(current[key] - self.previous[key], 0) for key in COUNTERS}
            self.previous = current
            for key in COUNTERS:
                self.totals[key] += delta[key]
                self.connection[key] += delta[key]
            self.history.append({"t": now, "connected": True, "stale": not self.fresh, **delta,
                                 "rtt_ms": link.get("rtt"), "bandwidth_mbps": link.get("bandwidth"),
                                 "rate_mbps": recv.get("mbitRate"), "buffer_ms": recv.get("msBuf"),
                                 "latency_ms": recv.get("msTsbPdDelay")})
            self.fresh = False
            last = list(self.history)[-60:]
            self.summary = {"connected": True, "rtt_ms": link.get("rtt"),
                            "dropped_60s": sum(row["packetsDropped"] for row in last),
                            "loss_percent_60s": round(_loss_percent(sum(r["packetsLost"] for r in last),
                                                                    sum(r["packetsUnique"] for r in last)), 3)}
            return delta

    def latest_point(self) -> dict[str, Any] | None:
        with self.lock:
            return dict(self.history[-1]) if self.history else None

    def report(self, configured_latency_ms: int) -> dict[str, Any]:
        now = time.time()
        with self.lock:
            rows = list(self.history)
            latest = self.latest
            totals, connection = dict(self.totals), dict(self.connection)
            connected, connected_at = self.connected, self.connected_at
            reconnects_15m = max(sum(1 for t in self.connects if t >= now - WINDOW_S) - (1 if connected else 0), 0)
        live = [row for row in rows if row.get("connected")]
        minute = [row for row in live if row["t"] >= now - 60]

        def window(items: list[dict[str, Any]]) -> dict[str, Any]:
            sums = {key: sum(row[key] for row in items) for key in COUNTERS}
            return {**sums, "loss_percent": round(_loss_percent(sums["packetsLost"], sums["packetsUnique"]), 3),
                    "retransmit_percent": round(sums["packetsRetransmitted"] * 100.0 / sums["packetsUnique"], 3)
                    if sums["packetsUnique"] else 0.0, "seconds": len(items)}

        rtts = [row["rtt_ms"] for row in live if row.get("rtt_ms") is not None and not row.get("stale")]
        rtt = {"now": (latest or {}).get("link", {}).get("rtt"), "min": min(rtts) if rtts else None,
               "avg": sum(rtts) / len(rtts) if rtts else None, "max": max(rtts) if rtts else None}
        worst_minute_loss = max((_loss_percent(sum(r["packetsLost"] for r in live[i:i + 60]),
                                               sum(r["packetsUnique"] for r in live[i:i + 60]))
                                 for i in range(0, max(len(live) - 59, 1), 10)), default=0.0)
        multiplier = rtt_multiplier(worst_minute_loss)
        recommended = max(round(multiplier * (rtt["avg"] or 0)), SRT_DEFAULT_LATENCY_MS)
        recv = (latest or {}).get("recv") or {}
        negotiated = recv.get("msTsbPdDelay")
        last_minute, last_15 = window(minute), window(live)

        reasons: list[tuple[str, str]] = []
        if not connected:
            reasons.append(("bad", "SRT link is not connected"))
        if last_minute["packetsDropped"]:
            reasons.append(("bad", f"{last_minute['packetsDropped']} packet(s) not recovered in the last 60 s "
                                   "(arrived after the latency window): visible errors downstream"))
        elif last_15["packetsDropped"]:
            reasons.append(("warn", f"{last_15['packetsDropped']} unrecovered packet(s) in the last 15 min"))
        if reconnects_15m:
            reasons.append(("bad" if reconnects_15m > 1 else "warn", f"{reconnects_15m} reconnect(s) in the last 15 min"))
        if last_minute["loss_percent"] > 1:
            reasons.append(("warn", f"network loss {last_minute['loss_percent']:.2f}% before retransmission in the last "
                                    "60 s: ARQ is recovering it, but headroom is shrinking"))
        if last_15["packetsBelated"]:
            reasons.append(("warn", f"{last_15['packetsBelated']} retransmission(s) arrived too late in the last 15 min"))
        if negotiated and rtt["avg"] and negotiated < recommended:
            reasons.append(("warn", f"latency {negotiated} ms is below the recommended {recommended} ms "
                                    f"({multiplier}× average RTT {rtt['avg']:.1f} ms for {worst_minute_loss:.2f}% worst-minute loss)"))
        verdict = "bad" if any(level == "bad" for level, _ in reasons) else "warn" if reasons else "good"
        return {
            "available": True, "connected": connected, "verdict": verdict,
            "reasons": [{"level": level, "text": text} for level, text in reasons],
            "connected_s": round(now - connected_at, 1) if connected and connected_at else None,
            "reconnects_15m": reconnects_15m,
            "latency": {"configured_ms": configured_latency_ms or None, "negotiated_ms": negotiated,
                        "recommended_ms": recommended, "rtt_multiplier": multiplier,
                        "worst_minute_loss_percent": round(worst_minute_loss, 3)},
            "rtt_ms": rtt,
            "link": {"bandwidth_mbps": (latest or {}).get("link", {}).get("bandwidth"),
                     "rate_mbps": recv.get("mbitRate"), "buffer_ms": recv.get("msBuf"),
                     "buffer_bytes_free": recv.get("byteAvailBuf")},
            "last_60s": last_minute, "last_15m": last_15, "connection": connection, "since_start": totals,
            "history": [{key: row.get(key) for key in ("t", "connected", "rtt_ms", "buffer_ms", "latency_ms", "rate_mbps",
                                                        "packetsLost", "packetsRetransmitted", "packetsDropped", "packetsBelated")}
                        for row in rows],
        }
