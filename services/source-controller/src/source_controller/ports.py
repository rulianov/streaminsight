"""listener-host port allocation (plan 8.4, design 3): lowest free port of the node's range, uniqueness per node:port.

State is rebuilt from the pods' `streaminsight.io/listen-port` annotation and node (spec.nodeName, else the nodeSelector hostname), so a
restarted operator or a new leader allocates nothing twice. The pod declares the port as a `containerPort` (hostNetwork makes it a hostPort),
so the scheduler's NodePorts filter refuses a clash even if this in-memory map were wrong.
"""
from __future__ import annotations

import threading
from typing import Any, Iterable, Mapping

from . import consts as C
from .podview import annotations


def pod_listen(pod: Mapping[str, Any]) -> tuple[str, int] | None:
    port = annotations(pod).get(C.A_LISTEN_PORT)               # type: ignore[arg-type]
    node = (pod.get("spec") or {}).get("nodeName") or ((pod.get("spec") or {}).get("nodeSelector") or {}).get("kubernetes.io/hostname")
    return (node, int(port)) if port and node and port.isdigit() else None


def _locked(fn):
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper


class PortAllocator:
    def __init__(self, low: int, high: int) -> None:
        self.low, self.high = low, high
        self.by_cr: dict[str, tuple[str, int]] = {}
        self.used: dict[str, set[int]] = {}
        self._lock = threading.RLock()                      # 8 reconcile threads allocate concurrently

    @_locked
    def rebuild(self, pods: Iterable[Mapping[str, Any]]) -> None:
        self.by_cr, self.used = {}, {}
        for pod in pods:
            listen = pod_listen(pod)
            cr = (pod["metadata"].get("labels") or {}).get(C.L_CR)
            if listen and cr:
                self._take(cr, *listen)

    def _take(self, cr: str, node: str, port: int) -> None:
        self.by_cr[cr] = (node, port)
        self.used.setdefault(node, set()).add(port)

    @_locked
    def current(self, cr: str) -> tuple[str, int] | None:
        return self.by_cr.get(cr)

    @_locked
    def release(self, cr: str) -> None:
        old = self.by_cr.pop(cr, None)
        if old:
            self.used.get(old[0], set()).discard(old[1])

    @_locked
    def allocate(self, cr: str, nodes: Iterable[str]) -> tuple[str, int] | None:
        """Keep an existing allocation; else the candidate node with the fewest ports in use (ties by name) and its lowest free port."""
        if cr in self.by_cr:
            return self.by_cr[cr]
        best: tuple[int, str] | None = None
        for node in sorted(nodes):
            used = self.used.get(node, set())
            if len(used) < self.high - self.low + 1 and (best is None or len(used) < best[0]):
                best = (len(used), node)
        if best is None:
            return None
        node = best[1]
        used = self.used.setdefault(node, set())
        port = next(p for p in range(self.low, self.high + 1) if p not in used)
        self._take(cr, node, port)
        return node, port
