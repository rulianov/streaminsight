"""Read-only helpers on a Pod dict as the API returns it (informer cache entries). No I/O."""
from __future__ import annotations

import calendar
import time
from typing import Any

from . import consts as C
from .model import Resources
from .quantity import cpu_millis, memory_bytes


def parse_time(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return float(calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return None


def iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def name(obj: dict[str, Any]) -> str:
    return obj["metadata"]["name"]


def uid(obj: dict[str, Any]) -> str:
    return obj["metadata"].get("uid", "")


def annotations(obj: dict[str, Any]) -> dict[str, str]:
    return obj["metadata"].get("annotations") or {}


def labels(obj: dict[str, Any]) -> dict[str, str]:
    return obj["metadata"].get("labels") or {}


def is_terminating(pod: dict[str, Any]) -> bool:
    return bool(pod["metadata"].get("deletionTimestamp"))


def phase(pod: dict[str, Any]) -> str:
    return (pod.get("status") or {}).get("phase", "Pending")


def is_terminal(pod: dict[str, Any]) -> bool:
    """Failed / Succeeded (evicted, node lost, shutdown): a bare pod never comes back, the operator recreates it."""
    return phase(pod) in ("Failed", "Succeeded")


def is_active(pod: dict[str, Any]) -> bool:
    return annotations(pod).get(C.A_ACTIVE, "true") == "true"


def container(pod: dict[str, Any], cname: str = C.CONTAINER) -> dict[str, Any]:
    for item in pod["spec"].get("containers", []):
        if item["name"] == cname:
            return item
    return pod["spec"]["containers"][0]


def container_status(pod: dict[str, Any], cname: str = C.CONTAINER) -> dict[str, Any]:
    items = (pod.get("status") or {}).get("containerStatuses") or []
    for item in items:
        if item.get("name") == cname:
            return item
    return items[0] if items else {}


def resources_of(block: dict[str, Any] | None) -> Resources | None:
    if not block:
        return None
    requests, limits = block.get("requests") or {}, block.get("limits") or {}
    if "cpu" not in requests or "memory" not in requests or "memory" not in limits:
        return None
    return Resources(cpu_millis(requests["cpu"]), memory_bytes(requests["memory"]), memory_bytes(limits["memory"]))


def spec_resources(pod: dict[str, Any]) -> Resources | None:
    return resources_of(container(pod).get("resources"))


def applied_resources(pod: dict[str, Any]) -> Resources | None:
    """What the kubelet reports as actually applied (status.containerStatuses[].resources, stable since Kubernetes 1.35)."""
    return resources_of(container_status(pod).get("resources"))


def condition(pod: dict[str, Any], ctype: str) -> dict[str, Any] | None:
    for item in (pod.get("status") or {}).get("conditions") or []:
        if item.get("type") == ctype:
            return item
    return None


def resize_state(pod: dict[str, Any]) -> tuple[str, str]:
    """('none' | 'inprogress' | 'deferred' | 'infeasible' | 'error', kubelet message). Conditions PodResizePending / PodResizeInProgress."""
    pending = condition(pod, "PodResizePending")
    if pending and pending.get("status") == "True":
        reason = (pending.get("reason") or "").lower()
        return ("infeasible" if reason == "infeasible" else "deferred"), pending.get("message", "")
    progress = condition(pod, "PodResizeInProgress")
    if progress and progress.get("status") == "True":
        return ("error" if (progress.get("reason") or "").lower() == "error" else "inprogress"), progress.get("message", "")
    return "none", ""


def restart_count(pod: dict[str, Any]) -> int:
    return int(container_status(pod).get("restartCount", 0))


def last_terminated(pod: dict[str, Any]) -> dict[str, Any]:
    return (container_status(pod).get("lastState") or {}).get("terminated") or {}


def is_oom_exit(terminated: dict[str, Any]) -> bool:
    """The kubelet reports an OOM kill of a container with `memory.oom.group` as reason Error / exit 137, not OOMKilled (F-T4)."""
    return terminated.get("reason") == "OOMKilled" or terminated.get("exitCode") == 137


def running_since(pod: dict[str, Any]) -> float | None:
    running = (container_status(pod).get("state") or {}).get("running") or {}
    return parse_time(running.get("startedAt"))


def created_at(pod: dict[str, Any]) -> float:
    return parse_time(pod["metadata"].get("creationTimestamp")) or 0.0


def started_at(pod: dict[str, Any]) -> float | None:
    """Latest container start (a restart resets the ring), else the pod start."""
    return running_since(pod) or parse_time((pod.get("status") or {}).get("startTime"))


def container_running(pod: dict[str, Any]) -> bool:
    return bool((container_status(pod).get("state") or {}).get("running"))


def waiting_reason(pod: dict[str, Any]) -> str:
    return ((container_status(pod).get("state") or {}).get("waiting") or {}).get("reason", "")


def unschedulable_message(pod: dict[str, Any]) -> str | None:
    cond = condition(pod, "PodScheduled")
    if cond and cond.get("status") == "False" and cond.get("reason") == "Unschedulable":
        return cond.get("message", "unschedulable")
    return None
