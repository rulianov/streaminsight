"""c14-reaper: a CronJob (every 2 min) in si-c14-bench that tears down when the guard cannot: the guard's heartbeat is older than 90 s, or the global deadline passed.
Independent of the guard process (its own Pod, its own ServiceAccount token); it only runs teardown L1 (and sets ConfigMap c14-guard state=aborted)."""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from .guard import HEARTBEAT_STALE_S, heartbeat_stale
from .teardown import ROLE_LABEL, WORKLOAD, Teardown


def decide(cm: Mapping[str, Any] | None, now: float, workload_pods: int, stale_s: float = HEARTBEAT_STALE_S) -> tuple[bool, str]:
    """-> (reap?, reason). Nothing to reap when no workload runs or the run already ended (state stopped / aborted with no pods)."""
    if cm is None:
        return False, "no c14-guard ConfigMap: nothing was set up"
    data = cm.get("data") or {}
    if workload_pods == 0:
        return False, "no workload pods"
    if data.get("state") in ("done",):
        return False, "run finished"
    try:
        deadline = float(data.get("deadline") or 0)
    except ValueError:
        deadline = 0.0
    if deadline and now > deadline:
        return True, f"global deadline passed ({deadline:.0f})"
    if data.get("state") == "aborted":
        return True, "state aborted but workload pods still exist"
    if heartbeat_stale(cm, now, stale_s):
        return True, f"guard heartbeat older than {stale_s:.0f} s"
    return False, "guard alive"


def run_once(kube: Any, now: float, log: Callable[..., None] = lambda *a, **k: None) -> dict[str, Any]:
    from .kubeapi import KubeError
    from . import BENCH_NAMESPACES
    try:
        cm = kube.api.get(kube.api.ns_path("configmaps", BENCH_NAMESPACES[0], "c14-guard"))
    except KubeError as exc:
        if exc.status == 404:
            cm = None
        else:
            raise
    pods = sum(len(kube.list("pods", ns, f"{ROLE_LABEL}={WORKLOAD}")) for ns in BENCH_NAMESPACES)
    reap, why = decide(cm, now, pods)
    log("reaper.decision", reap=reap, why=why, workload_pods=pods)
    if reap:
        Teardown(kube, log=log).l1(f"reaper: {why}")
    return {"reap": reap, "why": why, "pods": pods}


def main_json(result: dict[str, Any]) -> str:
    return json.dumps(result)
