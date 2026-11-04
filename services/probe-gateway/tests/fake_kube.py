"""Minimal in-memory LiveSource list/watch (same interface as k8s.Kube)."""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Iterator

from probe_gateway.k8s import Gone


class FakeKube:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.rv = 0
        self.objects: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[int, str, dict[str, Any]]] = []
        self.epoch = 0

    def put(self, source_id: str, ns: str = "streaminsight-ingest", engine: str | None = "probe", enabled: bool = True) -> dict[str, Any]:
        from probe_gateway.crmap import cr_name
        name = cr_name(source_id)
        with self.lock:
            self.rv += 1
            existed = name in self.objects
            annotations = {"streaminsight.io/engine": engine} if engine else {}
            obj = {"apiVersion": "streaminsight.io/v1alpha1", "kind": "LiveSource",
                   "metadata": {"name": name, "namespace": ns, "resourceVersion": str(self.rv), "annotations": annotations},
                   "spec": {"sourceId": source_id, "displayName": source_id, "url": "udp://239.1.1.1:5000", "enabled": enabled}}
            self.objects[name] = obj
            self.events.append((self.rv, "MODIFIED" if existed else "ADDED", copy.deepcopy(obj)))
            return copy.deepcopy(obj)

    def remove(self, source_id: str) -> None:
        from probe_gateway.crmap import cr_name
        with self.lock:
            obj = self.objects.pop(cr_name(source_id))
            self.rv += 1
            obj["metadata"]["resourceVersion"] = str(self.rv)
            self.events.append((self.rv, "DELETED", copy.deepcopy(obj)))

    def list_livesources(self, ns: str) -> tuple[list[dict[str, Any]], str]:
        with self.lock:
            return [copy.deepcopy(o) for o in self.objects.values()], str(self.rv)

    def watch_livesources(self, ns: str, resource_version: str, timeout_s: float) -> Iterator[tuple[str, dict[str, Any]]]:
        cursor, deadline, epoch = int(resource_version), time.monotonic() + timeout_s, self.epoch
        while time.monotonic() < deadline:
            if epoch != self.epoch:
                raise Gone()
            with self.lock:
                pending = [(rv, k, o) for rv, k, o in self.events if rv > cursor]
            for rv, kind, obj in pending:
                cursor = rv
                yield kind, copy.deepcopy(obj)
            if not pending:
                yield "BOOKMARK", {"metadata": {"resourceVersion": str(self.rv)}}
                time.sleep(0.01)
