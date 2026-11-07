"""Fakes for the unit tests: Kubernetes (Leases, one Secret, LiveSources), a JetStream source, a recording webhook sender."""
from __future__ import annotations

import copy
import json
import threading
from typing import Any

from notification_service.kube import Conflict, KubeError, NotFound
from notification_service.nats_source import Delivered, StreamInfo


class FakeKube:
    def __init__(self) -> None:
        self.leases: dict[tuple[str, str], dict[str, Any]] = {}
        self.secrets: dict[tuple[str, str], dict[str, Any]] = {}
        self.livesources: list[dict[str, Any]] = []
        self.rv = 100
        self.fail_secret = False
        self.lock = threading.Lock()
        self.calls: list[str] = []

    def _next(self) -> str:
        self.rv += 1
        return str(self.rv)

    def make_secret(self, ns: str, name: str, data: dict[str, str] | None = None) -> None:
        self.secrets[(ns, name)] = {"data": dict(data or {}), "rv": self._next()}

    # ---- leases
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

    # ---- livesources
    def list_livesources(self, ns: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self.livesources)

    # ---- the one secret
    def read_secret(self, ns: str, name: str) -> tuple[dict[str, str], str]:
        self.calls.append("read")
        if self.fail_secret:
            raise KubeError(500, "boom")
        s = self.secrets.get((ns, name))
        if s is None:
            raise NotFound()
        return dict(s["data"]), s["rv"]

    def replace_secret(self, ns: str, name: str, data: dict[str, str], resource_version: str) -> str:
        self.calls.append("replace")
        if self.fail_secret:
            raise KubeError(500, "boom")
        s = self.secrets.get((ns, name))
        if s is None:
            raise NotFound()
        if s["rv"] != resource_version:
            raise Conflict()
        s["data"], s["rv"] = dict(data), self._next()
        return s["rv"]


def cr(name: str, source_id: str, *, record: str | None = None, engine: str | None = None, enabled: bool = True, label: str | None = None) -> dict[str, Any]:
    ann = {}
    if record:
        ann["streaminsight.io/record"] = record
    if engine:
        ann["streaminsight.io/engine"] = engine
    return {"metadata": {"name": name, "annotations": ann}, "spec": {"sourceId": source_id, "name": label or source_id, "enabled": enabled}}


class FakeSource:
    """Implements nats_source.Source over a list: `push` appends a message, `start(from_seq)` replays everything at or after it."""

    def __init__(self, first_seq: int = 1) -> None:
        self.messages: list[Delivered] = []
        self.queue: list[Delivered] = []
        self.started_from: list[int] = []
        self.first_seq = first_seq
        self.is_connected = True
        self.fail_start = False
        self.pending_value = 0

    @property
    def connected(self) -> bool:
        return self.is_connected

    def push(self, subject: str, data: bytes, seq: int | None = None) -> int:
        seq = seq or (self.messages[-1].seq + 1 if self.messages else self.first_seq)
        d = Delivered(subject, seq, data)
        self.messages.append(d)
        self.queue.append(d)
        return seq

    def stream_info(self) -> StreamInfo:
        if self.fail_start:
            raise RuntimeError("nats down")
        return StreamInfo(self.first_seq, self.messages[-1].seq if self.messages else 0)

    def start(self, from_seq: int) -> None:
        self.started_from.append(from_seq)
        self.queue = [m for m in self.messages if m.seq >= from_seq]

    def stop(self) -> None:
        self.queue = []

    def get_batch(self, max_n: int, wait_s: float) -> list[Delivered]:
        out, self.queue = self.queue[:max_n], self.queue[max_n:]
        return out

    def pending(self) -> int:
        return len(self.queue) + self.pending_value


def recorded(alarm_id: int, ts: float, stream: str = "hbo", priority: int = 1, code: str = "CC_error", message: str = "CC discontinuity", pid: int | None = 256,
             eid: str | None = None) -> bytes:
    env = {"schema": "si.alarm.recorded", "v": 1, "id": eid or f"id-{alarm_id}-{ts!r}", "ts": ts, "source_id": stream, "producer": "alarm-service@1.0.0",
           "data": {"alarm_id": alarm_id, "origin": "legacy", "priority": priority, "code": code, "message": message, "pid": pid, "value": None}}
    return json.dumps(env, separators=(",", ":")).encode()


def health_event(ts: float, severity: str, code: str, message: str, source: str = "disk", eid: str | None = None) -> bytes:
    env = {"schema": "si.health.event", "v": 1, "id": eid or f"h-{code}-{ts!r}", "ts": ts, "source_id": "node", "producer": "legacy-bridge@1.3.0",
           "data": {"origin": "legacy", "legacy_id": 1, "severity": severity, "source": source, "code": code, "message": message}}
    return json.dumps(env, separators=(",", ":")).encode()
