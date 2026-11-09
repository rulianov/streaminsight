"""Read-only view of the cluster for every replica: Pods of the app namespaces, Nodes and LiveSources (design 2, 4.1). Filled by a poller thread
(deviation D3: a LIST every HS_KUBE_POLL_S, like notification-service's CR poller, instead of a watch informer; the Role keeps `watch` for the cycle 14
scale run). Pods are reduced to the few fields used so the cache stays small."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from .log import log

A_ENGINE = "streaminsight.io/engine"
A_RECORD = "streaminsight.io/record"
PROBE_NAME = "probe-worker"


def summarize_pod(pod: dict[str, Any]) -> dict[str, Any]:
    meta, spec, status = pod.get("metadata") or {}, pod.get("spec") or {}, pod.get("status") or {}
    restarts, reason, exit_code, finished = 0, None, 0, ""
    for cs in (status.get("containerStatuses") or []):
        restarts += int(cs.get("restartCount") or 0)
        term = ((cs.get("lastState") or {}).get("terminated")) or {}
        if term and str(term.get("finishedAt") or "") >= finished:
            finished, reason, exit_code = str(term.get("finishedAt") or ""), term.get("reason"), int(term.get("exitCode") or 0)
    labels = meta.get("labels") or {}
    return {"uid": meta.get("uid"), "name": meta.get("name"), "namespace": meta.get("namespace"), "node": spec.get("nodeName"), "labels": labels,
            "phase": status.get("phase"), "restarts": restarts, "reason": reason, "exit_code": exit_code,
            "probe": labels.get("app.kubernetes.io/name") == PROBE_NAME}


def summarize_node(node: dict[str, Any]) -> dict[str, Any]:
    meta, status = node.get("metadata") or {}, node.get("status") or {}
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in (status.get("conditions") or []))
    return {"name": meta.get("name"), "labels": meta.get("labels") or {}, "ready": ready, "unschedulable": bool((node.get("spec") or {}).get("unschedulable"))}


class KubeCache:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self.pods: dict[str, dict[str, Any]] = {}
        self.nodes: dict[str, dict[str, Any]] = {}
        self.crs: dict[str, dict[str, Any]] = {}
        self.pods_at = self.nodes_at = self.crs_at = 0.0

    def set_pods(self, pods: list[dict[str, Any]]) -> None:
        with self._lock:
            self.pods = {p["uid"]: p for p in (summarize_pod(x) for x in pods) if p["uid"]}
            self.pods_at = self.clock()

    def set_nodes(self, nodes: list[dict[str, Any]]) -> None:
        with self._lock:
            self.nodes = {n["name"]: n for n in (summarize_node(x) for x in nodes) if n["name"]}
            self.nodes_at = self.clock()

    def set_crs(self, crs: list[dict[str, Any]]) -> None:
        with self._lock:
            self.crs = {c["metadata"]["name"]: c for c in crs}
            self.crs_at = self.clock()

    def synced(self) -> bool:
        return bool(self.pods_at and self.nodes_at and self.crs_at)

    def pod_info(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return dict(self.pods)

    def node_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(self.nodes.values(), key=lambda n: n["name"])

    def cr_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.crs.values())

    def cr_by_name(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return dict(self.crs)


class KubePoller(threading.Thread):
    def __init__(self, kube: Any, cache: KubeCache, app_namespaces: tuple[str, ...], ingest_namespace: str, interval: float = 5.0) -> None:
        super().__init__(name="kube-poll", daemon=True)
        self.kube, self.cache, self.app_namespaces, self.ingest_namespace, self.interval = kube, cache, app_namespaces, ingest_namespace, interval
        self.halt = threading.Event()

    def once(self) -> None:
        for what, fn in (("pods", self._pods), ("nodes", self._nodes), ("livesources", self._crs)):
            try:
                fn()
            except Exception as exc:                               # noqa: BLE001  (the cache keeps its last good copy; /readyz stays true after the first sync)
                log("kube.list_failed", level="warning", what=what, error=type(exc).__name__)

    def _pods(self) -> None:
        pods: list[dict[str, Any]] = []
        for ns in self.app_namespaces:
            pods.extend(self.kube.list_pods(ns))
        self.cache.set_pods(pods)

    def _nodes(self) -> None:
        self.cache.set_nodes(self.kube.list_nodes())

    def _crs(self) -> None:
        self.cache.set_crs(self.kube.list_livesources(self.ingest_namespace))

    def run(self) -> None:
        while not self.halt.is_set():
            self.once()
            self.halt.wait(self.interval)

    def stop(self) -> None:
        self.halt.set()
