"""Informer caches fed by the kopf event handlers (design 0, 3): LiveSources, our pods (indexed by CR), nodes, the ProbeRollout object.
All reads of the reconciler come from here; no GET per reconcile. Writers run on the event loop, readers on worker threads: every method takes
the lock and returns copies of the index containers (the objects themselves are treated as immutable)."""
from __future__ import annotations

import threading
from typing import Any

from . import consts as C
from .podview import labels, name


class Caches:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.crs: dict[str, dict[str, Any]] = {}
        self.pods: dict[str, dict[str, Any]] = {}
        self.nodes: dict[str, dict[str, Any]] = {}
        self.rollout: dict[str, Any] | None = None
        self._by_cr: dict[str, set[str]] = {}
        self.synced = {"livesources": False, "pods": False, "nodes": False}

    # ---- writers
    def upsert_cr(self, cr: dict[str, Any]) -> None:
        with self._lock:
            self.crs[name(cr)] = cr

    def delete_cr(self, cr_name: str) -> None:
        with self._lock:
            self.crs.pop(cr_name, None)

    def upsert_pod(self, pod: dict[str, Any]) -> str | None:
        """Returns the CR name the pod belongs to (None for a pod that is not ours)."""
        lab = labels(pod)
        owner = lab.get(C.L_CR)
        if lab.get(C.L_MANAGED_BY) != C.MANAGED_BY or not owner:
            return None
        with self._lock:
            self.pods[name(pod)] = pod
            self._by_cr.setdefault(owner, set()).add(name(pod))
        return owner

    def delete_pod(self, pod: dict[str, Any]) -> str | None:
        owner = labels(pod).get(C.L_CR)
        with self._lock:
            self.pods.pop(name(pod), None)
            if owner:
                self._by_cr.get(owner, set()).discard(name(pod))
                if not self._by_cr.get(owner):
                    self._by_cr.pop(owner, None)
        return owner

    def upsert_node(self, node: dict[str, Any]) -> None:
        with self._lock:
            self.nodes[name(node)] = node

    def delete_node(self, node_name: str) -> None:
        with self._lock:
            self.nodes.pop(node_name, None)

    def set_rollout(self, obj: dict[str, Any] | None) -> None:
        with self._lock:
            self.rollout = obj

    # ---- readers
    def get_cr(self, cr_name: str) -> dict[str, Any] | None:
        with self._lock:
            return self.crs.get(cr_name)

    def cr_pods(self, cr_name: str) -> list[dict[str, Any]]:
        with self._lock:
            return [self.pods[n] for n in sorted(self._by_cr.get(cr_name, ())) if n in self.pods]

    def all_pods(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.pods.values())

    def all_crs(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.crs.values())

    def cr_names(self) -> list[str]:
        with self._lock:
            return list(self.crs)

    def node(self, node_name: str) -> dict[str, Any] | None:
        with self._lock:
            return self.nodes.get(node_name)

    def listener_nodes(self, label: str) -> list[str]:
        with self._lock:
            return [n for n, obj in self.nodes.items() if labels(obj).get(label) == "true" and _ready(obj) and not (obj.get("spec") or {}).get("unschedulable")]

    def has_label_node(self, key: str, value: str) -> bool:
        with self._lock:
            return any(labels(n).get(key) == value and _ready(n) for n in self.nodes.values())

    def is_synced(self) -> bool:
        return all(self.synced.values())


def _ready(node: dict[str, Any]) -> bool:
    for cond in (node.get("status") or {}).get("conditions") or []:
        if cond.get("type") == "Ready":
            return cond.get("status") == "True"
    return True                                                    # no conditions in a minimal fake: assume ready
