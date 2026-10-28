from __future__ import annotations

import math
from collections import deque
from typing import Any

PCR_WRAP = (1 << 33) * 300
DRIFT_WINDOW_S = 30.0


def _linear_residuals(xs: list[float], ys: list[float]) -> tuple[list[float], float]:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    return [y - (my + slope * (x - mx)) for x, y in zip(xs, ys)], slope


class NetworkStats:
    """Per-window IP delivery metrics: IAT jitter, MDI (DF/MLR), RTP jitter/loss, PCR jitter and accuracy."""

    def __init__(self) -> None:
        self.arrivals: list[tuple[float, int]] = []
        self.pcrs: list[tuple[float, int, int]] = []
        self.last_arrival: float | None = None
        self.iat_max_total = 0.0
        self.rtp_transit: float | None = None
        self.rtp_jitter = 0.0
        self.rtp_last_ts: int | None = None
        # (arrival, unwrapped PCR seconds) for the long-term clock model
        self.clock: deque[tuple[float, float]] = deque()
        self.clock_base: tuple[int, float] | None = None
        self.last_raw_pcr: int | None = None

    def on_datagram(self, arrival: float, ts_bytes: int) -> None:
        self.arrivals.append((arrival, ts_bytes))

    def on_rtp(self, arrival: float, rtp_ts: int) -> None:
        # RFC 3550 interarrival jitter in 90 kHz units.
        transit = arrival * 90000 - rtp_ts
        if self.rtp_transit is not None and rtp_ts != self.rtp_last_ts:
            delta = abs(transit - self.rtp_transit)
            if delta < 90000 * 10:
                self.rtp_jitter += (delta - self.rtp_jitter) / 16
        self.rtp_transit, self.rtp_last_ts = transit, rtp_ts

    def on_pcr(self, arrival: float, pcr: int, packet: int) -> None:
        self.pcrs.append((arrival, pcr, packet))
        if self.last_raw_pcr is not None:
            step = (pcr - self.last_raw_pcr) % PCR_WRAP
            if step == 0 or step > 27_000_000:
                self.clock.clear()
                self.clock_base = None
        self.last_raw_pcr = pcr
        if self.clock_base is None:
            self.clock_base = (pcr, 0.0)
        elapsed = ((pcr - self.clock_base[0]) % PCR_WRAP) / 27_000_000
        self.clock.append((arrival, elapsed))
        while self.clock and arrival - self.clock[0][0] > DRIFT_WINDOW_S:
            self.clock.popleft()

    def close_window(self) -> dict[str, Any]:
        arrivals, pcrs = self.arrivals, self.pcrs
        self.arrivals, self.pcrs = [], []
        out: dict[str, Any] = {"datagrams": len(arrivals), "rtp_jitter_ms": round(self.rtp_jitter / 90, 3)}
        if self.last_arrival is not None and arrivals:
            arrivals = [(self.last_arrival, 0)] + arrivals
        if arrivals:
            self.last_arrival = arrivals[-1][0]
        if len(arrivals) >= 3:
            iats = [(b[0] - a[0]) * 1000 for a, b in zip(arrivals, arrivals[1:])]
            mean = sum(iats) / len(iats)
            self.iat_max_total = max(self.iat_max_total, max(iats))
            out.update({"iat_mean_ms": round(mean, 3), "iat_min_ms": round(min(iats), 3), "iat_max_ms": round(max(iats), 3),
                        "iat_jitter_ms": round(math.sqrt(sum((v - mean) ** 2 for v in iats) / len(iats)), 3)})
            # RFC 4445 Delay Factor: virtual buffer drained at the measured media rate.
            t0 = arrivals[1][0]
            duration = arrivals[-1][0] - t0
            payload = sum(b for _, b in arrivals[2:])
            if duration > 0 and payload:
                rate = payload / duration
                received, high, low = 0, -math.inf, math.inf
                for t, size in arrivals[1:]:
                    drained = rate * (t - t0)
                    low = min(low, received - drained)
                    received += size
                    high = max(high, received - drained)
                out["df_ms"] = round((high - low) / rate * 1000, 3)
        segment = self._continuous(pcrs)
        if len(self.clock) >= 8 and self.clock[-1][1] - self.clock[0][1] >= 5:
            # Long-term fit: arrival time vs PCR time gives clock drift; residuals in this window give PCR_OJ.
            clock_s = [c for _, c in self.clock]
            arrivals_s = [a - self.clock[0][0] for a, _ in self.clock]
            n = len(clock_s)
            mx, my = sum(clock_s) / n, sum(arrivals_s) / n
            sxx = sum((x - mx) ** 2 for x in clock_s)
            slope = sum((x - mx) * (y - my) for x, y in zip(clock_s, arrivals_s)) / sxx if sxx else 1.0
            window_start = pcrs[0][0] if pcrs else math.inf
            residual = [y - (my + slope * (x - mx)) for (a, _), x, y in zip(self.clock, clock_s, arrivals_s) if a >= window_start]
            if len(residual) >= 2:
                out["pcr_oj_ms"] = round((max(residual) - min(residual)) * 1000, 3)
            out["pcr_drift_ppm"] = round((slope - 1) * 1e6, 2)
            out["drift_window_s"] = round(self.clock[-1][1] - self.clock[0][1], 1)
        if len(segment) >= 4:
            clock = [((p - segment[0][1]) % PCR_WRAP) / 27_000_000 for _, p, _ in segment]
            packets = [float(k - segment[0][2]) for _, _, k in segment]
            if packets[-1] > packets[0]:
                errors, _ = _linear_residuals(packets, clock)
                out["pcr_ac_ns"] = round(max(abs(e) for e in errors) * 1e9, 1)
        return out

    @staticmethod
    def _continuous(pcrs: list[tuple[float, int, int]]) -> list[tuple[float, int, int]]:
        start = 0
        for i in range(1, len(pcrs)):
            step = (pcrs[i][1] - pcrs[i - 1][1]) % PCR_WRAP
            if step == 0 or step > 27_000_000:
                start = i
        return pcrs[start:]
