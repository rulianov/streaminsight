"""Minimal Prometheus text exposition (counters, gauges, one summary-style timing). A name may carry one label set
(`rows_total{origin="legacy"}`); the TYPE line is written once per base name."""
from __future__ import annotations

import threading


def _base(name: str) -> str:
    return name.split("{", 1)[0]


class Metrics:
    def __init__(self, prefix: str = "") -> None:
        self.prefix = prefix
        self.lock = threading.Lock()
        self.counters: dict[str, float] = {}
        self.gauges: dict[str, float] = {}
        self.timings: dict[str, list[float]] = {}        # name -> [count, sum, max]
        self.hists: dict[str, list[float]] = {}          # name -> [bucket counts..., count, sum, max]

    def inc(self, name: str, value: float = 1) -> None:
        with self.lock:
            self.counters[name] = self.counters.get(name, 0) + value

    def set(self, name: str, value: float) -> None:
        with self.lock:
            self.gauges[name] = float(value)

    def observe(self, name: str, value: float) -> None:
        with self.lock:
            t = self.timings.setdefault(name, [0.0, 0.0, 0.0])
            t[0] += 1
            t[1] += value
            t[2] = max(t[2], value)

    HIST_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0, 120.0)

    def observe_many(self, name: str, values: list[float]) -> None:
        """Histogram with fixed buckets (le), for the lag gates (p99 and max over a window)."""
        if not values:
            return
        with self.lock:
            h = self.hists.setdefault(name, [0.0] * (len(self.HIST_BUCKETS) + 3))
            n = len(self.HIST_BUCKETS)
            for v in values:
                for i, le in enumerate(self.HIST_BUCKETS):
                    if v <= le:
                        h[i] += 1
                h[n] += 1
                h[n + 1] += v
                h[n + 2] = max(h[n + 2], v)

    def render(self) -> str:
        out: list[str] = []
        typed: set[str] = set()
        with self.lock:
            for name, value in sorted(self.counters.items()):
                if _base(name) not in typed:
                    typed.add(_base(name))
                    out.append(f"# TYPE {self.prefix}{_base(name)} counter")
                out.append(f"{self.prefix}{name} {value:g}")
            for name, value in sorted(self.gauges.items()):
                if _base(name) not in typed:
                    typed.add(_base(name))
                    out.append(f"# TYPE {self.prefix}{_base(name)} gauge")
                out.append(f"{self.prefix}{name} {value:.6g}")
            for name, (count, total, peak) in sorted(self.timings.items()):
                out += [f"# TYPE {self.prefix}{name} summary", f"{self.prefix}{name}_count {count:g}",
                        f"{self.prefix}{name}_sum {total:.6g}", f"{self.prefix}{name}_max {peak:.6g}"]
            for name, h in sorted(self.hists.items()):
                n = len(self.HIST_BUCKETS)
                out.append(f"# TYPE {self.prefix}{name} histogram")
                out += [f'{self.prefix}{name}_bucket{{le="{le:g}"}} {h[i]:g}' for i, le in enumerate(self.HIST_BUCKETS)]
                out += [f'{self.prefix}{name}_bucket{{le="+Inf"}} {h[n]:g}', f"{self.prefix}{name}_count {h[n]:g}",
                        f"{self.prefix}{name}_sum {h[n + 1]:.6g}", f"{self.prefix}{name}_max {h[n + 2]:.6g}"]
        return "\n".join(out) + "\n"
