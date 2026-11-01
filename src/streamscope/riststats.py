"""RIST link statistics from ristreceiver JSON reports (librist 0.2.x receiver flow statistics).

librist resets its counters after every report, so each report holds the counts for one stats interval:
"missing" = gaps detected on arrival (loss before retransmission), "recovered_total" = gaps filled by
retransmission, "lost" = holes released to the output (unrecovered), "dropped_late" = packets that
arrived after their output time, "dropped_full" = packets discarded because the buffer was full.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from typing import Any

# Shared with SRT (same storage and history columns): unique/lost/retransmitted/dropped/belated.
FIELDS = {
    "received": "packetsUnique",
    "missing": "packetsLost",
    "recovered_total": "packetsRetransmitted",
    "lost": "packetsDropped",
    "dropped_late": "packetsBelated",
    "dropped_full": "packetsFull",
    "duplicates": "duplicates",
    "reordered": "reordered",
    "retries": "retries",
    "recovered_one_nack": "nack1",
    "recovered_two_nacks": "nack2",
    "recovered_three_nacks": "nack3",
    "recovered_four_nacks": "nack4",
    "recovered_more_nacks": "nack5",
}
COUNTERS = tuple(FIELDS.values())
WINDOW_S = 900
RIST_DEFAULT_BUFFER_MS = 1000
# librist defaults (ristreceiver logs "rttmin=50"): a recovery round never takes less than this.
RIST_RTT_MIN_MS = 50


def _loss_percent(lost: int, unique: int) -> float:
    return lost * 100.0 / (unique + lost) if unique + lost else 0.0


def parse_line(line: str) -> dict[str, Any] | None:
    """ristreceiver log line "<time>|<id>|[INFO] {json}" -> the receiver-stats object, if any."""
    start = line.find('{"receiver-stats"')
    if start < 0:
        return None
    try:
        return json.loads(line[start:])["receiver-stats"]["flowinstant"]
    except (ValueError, KeyError, TypeError):
        return None


class RistStats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending = dict.fromkeys(COUNTERS, 0)
        self.pending_reports = 0
        self.latest: dict[str, Any] | None = None
        self.flow_id: int | None = None
        self.totals = dict.fromkeys(COUNTERS, 0)
        self.connection = dict.fromkeys(COUNTERS, 0)
        self.history: deque[dict[str, Any]] = deque(maxlen=WINDOW_S)
        self.connected = False
        self.connected_at: float | None = None
        self.connects: deque[float] = deque(maxlen=100)
        self.summary: dict[str, Any] = {}

    def feed(self, flow: dict[str, Any]) -> None:
        stats = flow.get("stats") or {}
        alive = [p.get("stats") or {} for p in flow.get("peers") or [] if not p.get("dead")]
        with self.lock:
            if flow.get("flow_id") != self.flow_id:
                self.flow_id = flow.get("flow_id")
                self.connection = dict.fromkeys(COUNTERS, 0)
                self.connected_at = time.time()
                self.connects.append(self.connected_at)
            for key, name in FIELDS.items():
                self.pending[name] += max(int(stats.get(key) or 0), 0)
            self.pending_reports += 1
            rtts = [p["rtt"] for p in alive if p.get("rtt") is not None]
            self.latest = {
                "dead": bool(flow.get("dead")),
                "quality": stats.get("quality"),
                "buffer_ms": stats.get("avg_buffer_time"),
                "rate_mbps": (stats.get("bitrate") or 0) / 1e6,
                "rtt_ms": sum(rtts) / len(rtts) if rtts else None,
                "peers": len(alive),
                "missing_queue": stats.get("missing_queue"),
            }
            self.connected = not flow.get("dead")

    def disconnected(self) -> None:
        with self.lock:
            self._close(time.time())
            self.connected = False
            self.flow_id = None
            self.latest = None
            self.summary = {"connected": False, "rtt_ms": None, "dropped_60s": 0, "loss_percent_60s": 0.0}

    def _close(self, now: float) -> dict[str, int]:
        delta, self.pending = self.pending, dict.fromkeys(COUNTERS, 0)
        for key in COUNTERS:
            self.totals[key] += delta[key]
            self.connection[key] += delta[key]
        return delta

    def tick(self, now: float, buffer_ms: int) -> dict[str, int]:
        """Close one ~1 s interval; returns that interval's counts."""
        with self.lock:
            if not self.latest:
                self.history.append({"t": now, "connected": False, **dict.fromkeys(COUNTERS, 0)})
                return dict.fromkeys(COUNTERS, 0)
            stale = not self.pending_reports
            self.pending_reports = 0
            delta = self._close(now)
            latest = self.latest
            self.history.append({"t": now, "connected": self.connected, "stale": stale, **delta,
                                 "rtt_ms": latest["rtt_ms"], "buffer_ms": latest["buffer_ms"],
                                 "latency_ms": buffer_ms, "rate_mbps": latest["rate_mbps"],
                                 "quality": latest["quality"]})
            last = list(self.history)[-60:]
            self.summary = {"connected": self.connected, "rtt_ms": latest["rtt_ms"],
                            "quality": latest["quality"],
                            "dropped_60s": sum(row["packetsDropped"] for row in last),
                            "loss_percent_60s": round(_loss_percent(sum(r["packetsLost"] for r in last),
                                                                    sum(r["packetsUnique"] for r in last)), 3)}
            return delta

    def latest_point(self) -> dict[str, Any] | None:
        with self.lock:
            return dict(self.history[-1]) if self.history else None

    def report(self, configured_buffer_ms: int) -> dict[str, Any]:
        now = time.time()
        buffer_ms = configured_buffer_ms or RIST_DEFAULT_BUFFER_MS
        with self.lock:
            rows = list(self.history)
            latest = dict(self.latest) if self.latest else None
            totals, connection = dict(self.totals), dict(self.connection)
            connected, connected_at = self.connected, self.connected_at
            reconnects_15m = max(sum(1 for t in self.connects if t >= now - WINDOW_S) - (1 if connected else 0), 0)
        live = [row for row in rows if row.get("connected")]
        minute = [row for row in live if row["t"] >= now - 60]

        def window(items: list[dict[str, Any]]) -> dict[str, Any]:
            sums = {key: sum(row.get(key, 0) for row in items) for key in COUNTERS}
            return {**sums, "loss_percent": round(_loss_percent(sums["packetsLost"], sums["packetsUnique"]), 3),
                    "retransmit_percent": round(sums["packetsRetransmitted"] * 100.0 / sums["packetsUnique"], 3)
                    if sums["packetsUnique"] else 0.0, "seconds": len(items)}

        rtts = [row["rtt_ms"] for row in live if row.get("rtt_ms") is not None and not row.get("stale")]
        rtt = {"now": (latest or {}).get("rtt_ms"), "min": min(rtts) if rtts else None,
               "avg": sum(rtts) / len(rtts) if rtts else None, "max": max(rtts) if rtts else None}
        last_minute, last_15 = window(minute), window(live)
        # Each recovery round needs one NACK round trip, and librist never schedules them faster than rtt-min.
        round_ms = max(rtt["max"] or 0, RIST_RTT_MIN_MS)
        rounds = int(buffer_ms // round_ms)
        deepest = next((n for n in (5, 4, 3, 2, 1) if last_15[f"nack{n}"]), 0)

        reasons: list[tuple[str, str]] = []
        if not connected:
            reasons.append(("bad", "RIST link is not connected"))
        if last_minute["packetsDropped"]:
            reasons.append(("bad", f"{last_minute['packetsDropped']} packet(s) not recovered in the last 60 s: "
                                   "visible errors downstream; consider a larger RIST buffer"))
        elif last_15["packetsDropped"]:
            reasons.append(("warn", f"{last_15['packetsDropped']} unrecovered packet(s) in the last 15 min"))
        if reconnects_15m:
            reasons.append(("bad" if reconnects_15m > 1 else "warn", f"{reconnects_15m} reconnect(s) in the last 15 min"))
        if last_minute["loss_percent"] > 1:
            reasons.append(("warn", f"network loss {last_minute['loss_percent']:.2f}% before retransmission in the "
                                    "last 60 s: ARQ is recovering it, but headroom is shrinking"))
        if last_15["packetsBelated"]:
            reasons.append(("warn", f"{last_15['packetsBelated']} packet(s) arrived after their output time in the last 15 min"))
        if last_15["packetsFull"]:
            reasons.append(("warn", f"{last_15['packetsFull']} packet(s) discarded because the receive buffer was full"))
        if deepest and deepest >= rounds - 1:
            reasons.append(("warn", f"recoveries needed up to {deepest}{'+' if deepest == 5 else ''} NACK round(s), "
                                    f"close to the {rounds} that fit in the {buffer_ms} ms buffer at {round_ms:.0f} ms per round"))
        verdict = "bad" if any(level == "bad" for level, _ in reasons) else "warn" if reasons else "good"
        return {
            "available": True, "protocol": "RIST", "connected": connected, "verdict": verdict,
            "reasons": [{"level": level, "text": text} for level, text in reasons],
            "connected_s": round(now - connected_at, 1) if connected and connected_at else None,
            "reconnects_15m": reconnects_15m,
            "buffer": {"configured_ms": configured_buffer_ms or None, "effective_ms": buffer_ms,
                       "recovery_rounds": rounds, "round_ms": round_ms, "deepest_nacks_15m": deepest},
            "rtt_ms": rtt,
            "link": {"rate_mbps": (latest or {}).get("rate_mbps"), "buffer_ms": (latest or {}).get("buffer_ms"),
                     "quality": (latest or {}).get("quality"), "peers": (latest or {}).get("peers"),
                     "missing_queue": (latest or {}).get("missing_queue")},
            "last_60s": last_minute, "last_15m": last_15, "connection": connection, "since_start": totals,
        }
