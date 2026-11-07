"""Tiny Prometheus text registry: counters, gauges and fixed-bucket histograms, thread safe (design 9). No per-source labels.
Copied from source-controller (same family of services)."""
from __future__ import annotations

import bisect
import threading

Key = tuple[str, tuple[tuple[str, str], ...]]


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[Key, float] = {}
        self._help: dict[str, str] = {}
        self._hist: dict[Key, tuple[tuple[float, ...], list[int], float]] = {}

    def describe(self, name: str, text: str) -> None:
        self._help[name] = text

    @staticmethod
    def _key(name: str, labels: dict[str, str]) -> Key:
        return name, tuple(sorted((k, str(v)) for k, v in labels.items()))

    def inc(self, name: str, amount: float = 1.0, **labels: str) -> None:
        key = self._key(name, labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def set(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            self._values[self._key(name, labels)] = float(value)

    def clear(self, name: str) -> None:
        """Drop every label set of a gauge (before re-publishing a per-phase census, so vanished label values disappear)."""
        with self._lock:
            for key in [k for k in self._values if k[0] == name]:
                del self._values[key]

    def observe(self, name: str, value: float, buckets: tuple[float, ...] = (0.005, 0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30), **labels: str) -> None:
        key = self._key(name, labels)
        with self._lock:
            edges, counts, total = self._hist.get(key, (buckets, [0] * (len(buckets) + 1), 0.0))
            counts[bisect.bisect_left(edges, value)] += 1
            self._hist[key] = (edges, counts, total + value)

    def get(self, name: str, **labels: str) -> float:
        with self._lock:
            return self._values.get(self._key(name, labels), 0.0)

    def total(self, name: str) -> float:
        with self._lock:
            return sum(v for (n, _), v in self._values.items() if n == name)

    def hist_count(self, name: str, **labels: str) -> int:
        with self._lock:
            entry = self._hist.get(self._key(name, labels))
            return sum(entry[1]) if entry else 0

    def render(self) -> str:
        with self._lock:
            items = sorted(self._values.items())
            hists = sorted(self._hist.items())
        lines: list[str] = []
        seen: set[str] = set()

        def head(name: str, kind: str) -> None:
            if name not in seen:
                seen.add(name)
                if name in self._help:
                    lines.append(f"# HELP {name} {self._help[name]}")
                lines.append(f"# TYPE {name} {kind}")

        def labels_text(labels: tuple[tuple[str, str], ...], extra: str = "") -> str:
            parts = ['%s="%s"' % (k, str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")) for k, v in labels] + ([extra] if extra else [])
            return "{" + ",".join(parts) + "}" if parts else ""

        for (name, labels), value in items:
            head(name, "counter" if name.endswith("_total") else "gauge")
            lines.append(f"{name}{labels_text(labels)} {value:g}")
        for (name, labels), (edges, counts, total) in hists:
            head(name, "histogram")
            running = 0
            for edge, count in zip(edges, counts):
                running += count
                le = 'le="%g"' % edge
                lines.append(f"{name}_bucket{labels_text(labels, le)} {running}")
            inf = 'le="+Inf"'
            lines.append(f"{name}_bucket{labels_text(labels, inf)} {sum(counts)}")
            lines.append(f"{name}_sum{labels_text(labels)} {total:g}")
            lines.append(f"{name}_count{labels_text(labels)} {sum(counts)}")
        return "\n".join(lines) + "\n"
