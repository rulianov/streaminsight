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
        return "\n".join(out) + "\n"
