"""Fakes for the unit tests: Kubernetes (Leases, pods, nodes, LiveSources), a recording event publisher, a stub HTTP caller for the owners."""
from __future__ import annotations

import copy
import json
import threading
from typing import Any

from health_service.httpc import Unavailable
from health_service.kube import Conflict, NotFound


class FakeKube:
    def __init__(self) -> None:
        self.leases: dict[tuple[str, str], dict[str, Any]] = {}
        self.livesources: list[dict[str, Any]] = []
        self.pods: dict[str, list[dict[str, Any]]] = {}
        self.nodes: list[dict[str, Any]] = []
        self.rv = 100
        self.lock = threading.Lock()

    def _next(self) -> str:
        self.rv += 1
        return str(self.rv)

    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None:
        with self.lock:
            lease = self.leases.get((ns, name))
            return copy.deepcopy(lease) if lease else None

    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            name = body["metadata"]["name"]
            if (ns, name) in self.leases:
                raise Conflict("exists")
            lease = copy.deepcopy(body)
            lease["metadata"]["resourceVersion"] = self._next()
            self.leases[(ns, name)] = lease
            return copy.deepcopy(lease)

    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cur = self.leases.get((ns, name))
            if cur is None:
                raise NotFound()
            if body["metadata"].get("resourceVersion") != cur["metadata"]["resourceVersion"]:
                raise Conflict()
            lease = copy.deepcopy(body)
            lease["metadata"]["resourceVersion"] = self._next()
            self.leases[(ns, name)] = lease
            return copy.deepcopy(lease)

    def list_livesources(self, ns: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self.livesources)

    def list_pods(self, ns: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self.pods.get(ns, []))

    def list_nodes(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.nodes)


class FakePublisher:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.fail = False
        self.seen_ids: set[str] = set()

    def publish(self, subject: str, msg_id: str, data: bytes) -> None:
        if self.fail:
            raise OSError("nats down")
        if msg_id in self.seen_ids:                                 # JetStream dedupe by Nats-Msg-Id
            return
        self.seen_ids.add(msg_id)
        self.sent.append((subject, msg_id, json.loads(data)))

    def close(self) -> None:
        pass


class Owners:
    """Stub for httpc.request: routes (method, base, path-prefix) -> (status, body) or a callable; `Unavailable` for a down owner."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str, str], Any] = {}
        self.calls: list[tuple[str, str, str, Any]] = []

    def __call__(self, method: str, base: str, path: str, body: bytes | None = None, timeout: float = 5.0, content_type: str = "application/json"):
        payload = json.loads(body) if body else None
        self.calls.append((method, base, path, payload))
        for (m, b, p), result in self.routes.items():
            if m == method and b == base and path.startswith(p):
                result = result(payload) if callable(result) else result
                if result is None:
                    raise Unavailable("down")
                status, doc = result
                return status, {}, json.dumps(doc).encode()
        raise Unavailable("no route")


def cr(name: str, source_id: str, *, record: str | None = None, engine: str | None = None, enabled: bool = True, position: int | None = None,
       status: dict[str, Any] | None = None) -> dict[str, Any]:
    ann = {}
    if record:
        ann["streaminsight.io/record"] = record
    if engine:
        ann["streaminsight.io/engine"] = engine
    spec: dict[str, Any] = {"sourceId": source_id, "displayName": source_id, "url": "srt://x:1", "enabled": enabled}
    if position is not None:
        spec["position"] = position
    out: dict[str, Any] = {"metadata": {"name": name, "annotations": ann}, "spec": spec}
    if status:
        out["status"] = status
    return out


def node_value(node: str = "tsanalyzer", at: float = 1_762_700_000.0, seq: int = 1, *, cpu: float = 10.0, mem: float = 20.0, swap: float = 0.0, swap_total: int = 0,
               boot: float = 1_762_000_000.0, udp_rcvbuf: int = 0, udp_in: int = 0, softnet_dropped: int = 0, oom: int = 0, nics: list[dict[str, Any]] | None = None,
               disks: list[dict[str, Any]] | None = None, rmem_max: int = 134217728, cores: int = 88) -> dict[str, Any]:
    return {"schema": "si.node.state", "v": 1, "node": node, "agent": "node-agent@1.0.0", "seq": seq, "at": at, "boot_time": boot, "hostname": node, "platform": "Linux",
            "cpu": {"percent": cpu, "cores": cores, "load": [1.0, 1.1, 1.2]},
            "memory": {"total_bytes": 1000, "available_bytes": 500, "used_percent": mem},
            "swap": {"total_bytes": swap_total, "used_bytes": 0, "used_percent": swap}, "uptime_s": at - boot,
            "kernel": {"udp": {"RcvbufErrors": udp_rcvbuf, "InErrors": udp_in}, "softnet": {"processed": 5, "dropped": softnet_dropped, "time_squeeze": 0}, "oom_kill": oom},
            "net_core": {"rmem_max": rmem_max, "rmem_default": 212992, "netdev_max_backlog": 1000}, "sockstat_udp": {"inuse": 0, "mem_pages": 0},
            "interfaces": nics if nics is not None else [], "ipv4": [{"name": "bond0", "address": "203.0.113.28"}],
            "disks": disks if disks is not None else [], "errors": []}


def nic(name: str = "bond0", up: bool = True, rx_drops: int = 0, rx_errors: int = 0) -> dict[str, Any]:
    return {"name": name, "up": up, "speed_mbps": 10000, "rx_bytes": 1, "tx_bytes": 2, "rx_errors": rx_errors, "rx_drops": rx_drops, "tx_errors": 0, "tx_drops": 0}


def disk(label: str = "Database", used: float = 50.0, path: str = "node:/var/lib/rancher/k3s/storage") -> dict[str, Any]:
    return {"label": label, "path": path, "total_bytes": 100, "free_bytes": int(100 - used), "used_percent": used}


def node_obj(name: str, ready: bool = True, labels: dict[str, str] | None = None) -> dict[str, Any]:
    return {"metadata": {"name": name, "labels": labels or {}}, "spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}}


def pod_obj(uid: str, name: str, ns: str = "streaminsight-staging", restarts: int = 0, reason: str | None = None, exit_code: int = 0, node: str = "tsanalyzer",
            probe: bool = False) -> dict[str, Any]:
    status: dict[str, Any] = {"phase": "Running", "containerStatuses": [{"restartCount": restarts}]}
    if reason:
        status["containerStatuses"][0]["lastState"] = {"terminated": {"reason": reason, "exitCode": exit_code, "finishedAt": "2026-11-09T10:00:00Z"}}
    labels = {"app.kubernetes.io/name": "probe-worker" if probe else name}
    return {"metadata": {"uid": uid, "name": name, "namespace": ns, "labels": labels}, "spec": {"nodeName": node}, "status": status}
