"""Teardown levels L1 and L2 (design section 12), in-cluster version used by the guard, the reaper and the driver. Idempotent; every object touched must carry
`streaminsight.io/bench=c14` AND live in si-c14-bench / si-c14-cp (enforced by kubeapi.BenchGuardKube, which raises Refused otherwise). L3 (cluster-scoped objects, the
node, kwok, the namespaces themselves) is NOT here: only the main session runs it (tests/cycle14/99-cleanup.sh --level 3).

Pods are labelled `streaminsight.io/bench-role`: `workload` (probes, sleep pods, generators, kvsim, mcast sender, synthesizer, scratch services) or `infra` (bench NATS, guard,
reaper, collector, nodeprobe). L1 stops workloads and leaves the infra running so the guard keeps watching; L2 removes everything including the infra.
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable

from . import BENCH_LABEL, BENCH_NAMESPACES, BENCH_VALUE
from .kubeapi import KubeError

ROLE_LABEL = "streaminsight.io/bench-role"
WORKLOAD, INFRA = "workload", "infra"
GUARD_CM = "c14-guard"
ALLOWED_SCHEMAS = ("c14bench_metrics", "c14bench_alarms", "hs14scratch")
OPERATOR = "c14-operator"


class SchemaRefused(Exception):
    pass


def check_schema_name(name: str) -> str:
    if name not in ALLOWED_SCHEMAS or not re.fullmatch(r"[a-z0-9_]+", name):
        raise SchemaRefused(f"schema {name!r} is not on the bench allow-list {ALLOWED_SCHEMAS}")
    return name


def drop_schemas(conn: Any, names: tuple[str, ...] = ALLOWED_SCHEMAS) -> list[str]:
    """DROP SCHEMA ... CASCADE for allow-listed names only (names are checked, never interpolated unchecked)."""
    dropped = []
    for name in names:
        check_schema_name(name)
        conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        dropped.append(name)
    return dropped


class Teardown:
    def __init__(self, kube: Any, log: Callable[..., None] = lambda *a, **k: None, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time) -> None:
        self.kube, self.log, self.sleep, self.clock = kube, log, sleep, clock

    # ---------------------------------------------------------------- L1: stop the load, keep the infra
    def l1(self, reason: str = "") -> dict[str, int]:
        started = self.clock()
        result = {"scaled": 0, "pods": 0}
        for ns in BENCH_NAMESPACES:
            try:
                if ns == BENCH_NAMESPACES[0]:
                    self.kube.patch("deployments", ns, OPERATOR, {"spec": {"replicas": 0}})      # no make-before-break may start while pods go
                    result["scaled"] += 1
            except KubeError as exc:
                if exc.status != 404:
                    raise
            for dep in self.kube.list("deployments", ns, f"{ROLE_LABEL}={WORKLOAD}"):
                self.kube.patch("deployments", ns, dep["metadata"]["name"], {"spec": {"replicas": 0}})
                result["scaled"] += 1
            for cron in self.kube.list("cronjobs", ns, f"{ROLE_LABEL}={WORKLOAD}"):          # a scratch CronJob would start new Jobs after the stop
                self.kube.delete("cronjobs", ns, cron["metadata"]["name"])
                result["scaled"] += 1
            for job in self.kube.list("jobs", ns, f"{ROLE_LABEL}={WORKLOAD}"):
                self.kube.delete("jobs", ns, job["metadata"]["name"])
            result["pods"] += self.kube.delete_all("pods", ns, f"{ROLE_LABEL}={WORKLOAD}", per_second=50.0, grace_s=5)
        self.set_guard_state("aborted" if reason else "stopped", reason)
        self.log("teardown.l1", seconds=round(self.clock() - started, 1), reason=reason, **result)
        return result

    def set_guard_state(self, state: str, reason: str = "") -> None:
        try:
            self.kube.patch("configmaps", BENCH_NAMESPACES[0], GUARD_CM, {"data": {"state": state, "reason": reason[:500], "stateAt": str(self.clock())}})
        except KubeError as exc:
            if exc.status != 404:
                raise

    # ---------------------------------------------------------------- L2: data
    def l2(self, results_flushed: bool, pg_conn: Any = None) -> dict[str, Any]:
        """Needs `results_flushed`: the collector has copied the results out; without it nothing is deleted (a refusal, not an error)."""
        if not results_flushed:
            self.log("teardown.l2_refused", reason="results not flushed")
            return {"refused": "results not flushed"}
        result: dict[str, Any] = {}
        for ns in BENCH_NAMESPACES:
            result[f"livesources.{ns}"] = self.kube.delete_all("livesources", ns, per_second=100.0, grace_s=0)
            result[f"proberollouts.{ns}"] = self.kube.delete_all("proberollouts", ns, per_second=100.0, grace_s=0)
        for ns in BENCH_NAMESPACES:
            for kind in ("deployments", "statefulsets", "cronjobs", "jobs", "services", "networkpolicies", "persistentvolumeclaims", "configmaps"):
                if kind == "configmaps" and ns == BENCH_NAMESPACES[0]:
                    continue                      # c14-guard keeps the final state until L3
                result[f"{kind}.{ns}"] = self.kube.delete_all(kind, ns, per_second=100.0, grace_s=0)
            result[f"pods.{ns}"] = self.kube.delete_all("pods", ns, "", per_second=100.0, grace_s=0)
        if pg_conn is not None:
            result["schemas"] = drop_schemas(pg_conn)
        self.log("teardown.l2", **{k: v for k, v in result.items() if not isinstance(v, (dict, list))})
        return result

    # ---------------------------------------------------------------- verification
    def leftovers(self, include_infra: bool = False) -> list[str]:
        out: list[str] = []
        for ns in BENCH_NAMESPACES:
            for kind in ("pods", "livesources", "proberollouts", "deployments", "jobs", "cronjobs", "services", "persistentvolumeclaims"):
                sel = "" if include_infra else f"{ROLE_LABEL}={WORKLOAD}"
                for obj in self.kube.list(kind, ns, sel):
                    if kind == "pods" and (obj.get("status") or {}).get("phase") in ("Succeeded", "Failed") and not include_infra:
                        continue
                    if kind == "deployments" and not include_infra and int((obj.get("spec") or {}).get("replicas", 1)) == 0:
                        continue                                  # scaled to zero is a stopped workload
                    out.append(f"{kind}/{ns}/{obj['metadata']['name']}")
        return out


def l1_deadline_ok(seconds: float, pods: int) -> bool:
    """Design: L1 < 60 s for 225 pods (kwok pods < 3 min)."""
    return seconds < (180 if pods > 225 else 60)
