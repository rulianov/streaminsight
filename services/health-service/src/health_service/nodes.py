"""NODE_STATE values: validation (poison goes to the dead letter, design 4.1) and the in-memory latest-per-node cache every replica keeps from its KV
watch. Contract: node-agent/api/events/node-state.kv.schema.json (si.node.state v1 / si.node.pods v1). Tolerant reader: unknown fields are ignored and a
missing `.pods` key is fine (N-1 node-agent)."""
from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

MAX_VALUE = 256 * 1024
RAW_KEEP = 64 * 1024


class Invalid(ValueError):
    pass


def _reject_constant(name: str) -> Any:
    raise Invalid(f"non-finite number {name}")


def _number(v: Any, what: str, minimum: float | None = None) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise Invalid(f"{what} must be a finite number")
    if minimum is not None and v < minimum:
        raise Invalid(f"{what} must not be negative")
    return v


def parse(raw: bytes) -> dict[str, Any]:
    """bytes -> validated si.node.state or si.node.pods value. Raises Invalid (never anything else)."""
    if len(raw) > MAX_VALUE:
        raise Invalid(f"value is {len(raw)} bytes, above {MAX_VALUE}")
    try:
        doc = json.loads(raw, parse_constant=_reject_constant)
    except Invalid:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise Invalid(f"bad JSON: {str(exc)[:80]}") from None
    if not isinstance(doc, dict):
        raise Invalid("not a JSON object")
    schema = doc.get("schema")
    if schema not in ("si.node.state", "si.node.pods") or doc.get("v") != 1:
        raise Invalid("wrong schema or version")
    if not isinstance(doc.get("node"), str) or not doc["node"]:
        raise Invalid("node must be a non-empty string")
    _number(doc.get("at"), "at", 0)
    if isinstance(doc.get("seq"), bool) or not isinstance(doc.get("seq"), int):
        raise Invalid("seq must be an integer")
    if schema == "si.node.pods":
        pods = doc.get("pods")
        if not isinstance(pods, dict):
            raise Invalid("pods must be an object")
        for uid, row in pods.items():
            if not isinstance(row, list) or len(row) < 5:
                raise Invalid(f"pod {uid}: expected 5 values")
            for v in row[:5]:
                if v is not None:
                    _number(v, f"pod {uid} value", 0)
        return doc
    kernel = doc.get("kernel")
    if not isinstance(kernel, dict) or not isinstance(doc.get("interfaces"), list):
        raise Invalid("kernel and interfaces are required")
    for name, v in (kernel.get("udp") or {}).items():
        _number(v, f"kernel.udp.{name}", 0)
    for name, v in (kernel.get("softnet") or {}).items():
        _number(v, f"kernel.softnet.{name}", 0)
    if kernel.get("oom_kill") is not None:
        _number(kernel["oom_kill"], "kernel.oom_kill", 0)
    for nic in doc["interfaces"]:
        if not isinstance(nic, dict) or not isinstance(nic.get("name"), str):
            raise Invalid("interface without a name")
        for key in ("rx_bytes", "tx_bytes", "rx_errors", "rx_drops", "tx_errors", "tx_drops"):
            _number(nic.get(key), f"interface {nic['name']}.{key}", 0)
    for section, keys in (("cpu", ("percent",)), ("memory", ("used_percent",)), ("swap", ("used_percent",))):
        sec = doc.get(section)
        if sec is not None:
            if not isinstance(sec, dict):
                raise Invalid(f"{section} must be an object or null")
            for key in keys:
                _number(sec.get(key), f"{section}.{key}", 0)
    for disk in doc.get("disks") or []:
        if not isinstance(disk, dict) or not isinstance(disk.get("label"), str):
            raise Invalid("disk without a label")
        _number(disk.get("used_percent"), "disk.used_percent", 0)
    return doc


@dataclass
class Entry:
    value: dict[str, Any]
    received: float


@dataclass
class BadValue:
    kind: str
    key: str
    error: str
    raw: bytes


class NodeCache:
    """Latest `si.node.state` per node key and the last two `si.node.pods` samples (for CPU deltas), filled by the KV watch."""

    def __init__(self, clock: Callable[[], float] = time.time, max_bad: int = 200) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self.state: dict[str, Entry] = {}
        self.pods: dict[str, deque[Entry]] = {}
        self.bad: deque[BadValue] = deque(maxlen=max_bad)
        self.bad_total = 0
        self.synced = False

    def on_entry(self, key: str, raw: bytes | None) -> None:
        """`raw` None = the key was deleted or expired (TTL 60 s: the agent is gone)."""
        is_pods = key.endswith(".pods")
        if raw is None:
            with self._lock:
                (self.pods if is_pods else self.state).pop(key[:-5] if is_pods else key, None)
            return
        try:
            value = parse(raw)
        except Invalid as exc:
            with self._lock:
                self.bad.append(BadValue("node_state", key, str(exc), raw[:RAW_KEEP]))
                self.bad_total += 1
            return
        if (value["schema"] == "si.node.pods") != is_pods:
            with self._lock:
                self.bad.append(BadValue("node_state", key, "schema does not match the key", raw[:RAW_KEEP]))
                self.bad_total += 1
            return
        entry = Entry(value, self.clock())
        with self._lock:
            if is_pods:
                q = self.pods.setdefault(key[:-5], deque(maxlen=2))
                if q and value["seq"] <= q[-1].value["seq"] and value["at"] <= q[-1].value["at"]:
                    return
                q.append(entry)
            else:
                old = self.state.get(key)
                if old and value["seq"] <= old.value["seq"] and value["at"] <= old.value["at"]:
                    return                                         # a replayed or older value (watch re-sync) never goes backwards
                self.state[key] = entry

    def take_bad(self) -> list[BadValue]:
        with self._lock:
            out = list(self.bad)
            self.bad.clear()
            return out

    def nodes(self) -> dict[str, Entry]:
        """node NAME -> latest entry."""
        with self._lock:
            return {e.value["node"]: e for e in self.state.values()}

    def get(self, node: str) -> Entry | None:
        return self.nodes().get(node)

    def pods_for(self, node: str) -> list[Entry]:
        with self._lock:
            for key, e in self.state.items():
                if e.value["node"] == node:
                    return list(self.pods.get(key, ()))
        return []


def pod_accounting(samples: list[Entry], pod_info: dict[str, dict[str, Any]], namespaces: tuple[str, ...], cores: int) -> dict[str, Any]:
    """Per-pod and tree totals from the last two `si.node.pods` samples. CPU of the tree = sum of usage_usec deltas of the pods of the app namespaces,
    in % of ALL host cores (legacy `_tree_usage` definition); working set = memory_current - inactive_file (the kubelet's definition); processes =
    sum of pids_current (tasks, not just processes: deviation S)."""
    out: dict[str, Any] = {"cpu_percent": 0.0, "working_set_bytes": 0, "processes": 0, "pods": {}}
    if not samples:
        return out
    cur = samples[-1].value
    prev = samples[-2].value if len(samples) > 1 else None
    dt_s = (cur["at"] - prev["at"]) if prev else 0.0
    total_cores = 0.0
    for uid, row in cur["pods"].items():
        info = pod_info.get(uid)
        if info is None or info["namespace"] not in namespaces:
            continue
        usage, mem, inactive, _oom, pids = (list(row) + [None] * 5)[:5]
        cpu_cores = 0.0
        if prev and dt_s > 0 and uid in prev["pods"] and usage is not None and prev["pods"][uid][0] is not None and usage >= prev["pods"][uid][0]:
            cpu_cores = (usage - prev["pods"][uid][0]) / (dt_s * 1e6)
        ws = max((mem or 0) - (inactive or 0), 0)
        total_cores += cpu_cores
        out["working_set_bytes"] += ws
        out["processes"] += pids or 0
        out["pods"][uid] = {"namespace": info["namespace"], "name": info["name"], "cpu_cores": cpu_cores, "working_set_bytes": ws, "pids": pids or 0,
                            "oom_kill": row[3]}
    out["cpu_percent"] = 100.0 * total_cores / max(cores or 1, 1)
    return out
