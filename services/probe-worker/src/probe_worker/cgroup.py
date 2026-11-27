"""cgroup v2 memory counters of this container (1.1.0, docs/design/cycle13-source-controller.md 4.3).

The operator sizes a pod from the container working set exactly as the kubelet defines it: `memory.current - inactive_file`. Reading it here
(2 s resolution, no metrics-server) lets the safety trigger fire before the limit; `oom_kill` lets the operator see an OOM kill whose
container restart it might otherwise only learn about from the pod status. Every field is null when the file is missing (cgroup v1,
tests, a container without its own cgroup namespace): the operator then falls back to metrics.k8s.io.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

ROOT = Path("/sys/fs/cgroup")


def _number(text: str) -> int | None:
    text = text.strip()
    return int(text) if text.isdigit() else None            # "max" (no limit) -> None


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def _keyed(text: str | None, key: str) -> int | None:
    for line in (text or "").splitlines():
        name, _, value = line.partition(" ")
        if name == key:
            return _number(value)
    return None


def read(root: Path | str = ROOT) -> dict[str, Any]:
    """{memory_current, inactive_file, memory_max, oom_kill} in bytes / count; null for anything unreadable."""
    base = Path(root)
    current, limit = _read(base / "memory.current"), _read(base / "memory.max")
    return {
        "memory_current": _number(current) if current is not None else None,
        "inactive_file": _keyed(_read(base / "memory.stat"), "inactive_file"),
        "memory_max": _number(limit) if limit is not None else None,
        "oom_kill": _keyed(_read(base / "memory.events"), "oom_kill"),
    }
