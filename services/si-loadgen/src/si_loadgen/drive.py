"""c14-driver: the stage runner (design sections 8 and 12). Everything that decides is pure and unit tested (ceiling, headroom, admission, step lists, the HOLD/ABORT/deadline
state machine over an injected environment); `ClusterEnv` is the thin shell that creates objects through BenchGuardKube and reads the guard's verdict from ConfigMap c14-guard.

Rules: every step = create -> wait until all bench pods are Running and the probes `running` (10 min timeout) -> 5 min settle -> hold -> record -> next. Creates are rate limited
(10/s, never above the pod ceiling). A HOLD pauses the step clock (the step resumes after the guard clears); ABORT runs teardown L1 at once and fails the stage; a stage that runs
longer than plan + 50 % is aborted by the driver itself (the reaper enforces the same deadline from outside).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from . import BENCH_LABEL, BENCH_VALUE

CEILING, CEILING_A5, INFRA_PODS = 221, 231, 6
MEM_MARGIN = 8 * 2**30      # memory-request margin of the admission rule (design value; the 2 GiB relaxation of 2026-11-11 was based on a G0 that counted completed pods and was reverted)
SETTLE_S, READY_TIMEOUT_S = 300.0, 600.0
CREATE_PER_S = 10.0
BARE_PER_S = 20.0                       # C4: the 3,000 extra bare kwok pods
CR_CAP_C4 = 2000                        # C4: the first 2,000 pods are operator pods (LiveSources), the rest are bare
ROLLOUT_NAME = "default"                # the ProbeRollout object the operator reads
ROLLOUT_TIMEOUT_S = 2700.0              # G7: 30 min per direction, plus 50 % before the driver itself gives up
HS_DEPLOYMENT = "c14-hs"                # the scratch health-service release of C4 (replicas 0 until the step holds)
LABELS = {BENCH_LABEL: BENCH_VALUE}


# ---------------------------------------------------------------------------------------------------------------------------- sizing and admission
def ceiling(a5: bool = False) -> int:
    return CEILING_A5 if a5 else CEILING


def headroom(pods_at_g0: int, a5: bool = False) -> int:
    """H = 221 - (non-terminal pods at G0) - 6 bench infrastructure pods (235 with A5)."""
    return max(0, ceiling(a5) - pods_at_g0 - INFRA_PODS)


def pod_requests(mbps: float, ring_s: float = 60.0) -> tuple[int, int]:
    """The cycle 13 model the operator uses: CPU 75m + 9m per Mb/s, memory 75 MiB + 1.06 x ring + 10 MiB tool (ring = mbps * ring_s)."""
    cpu_m = int(round(75 + 9 * mbps))
    ring = mbps * 1e6 / 8 * ring_s
    return cpu_m, int(75 * 2**20 + 1.06 * ring + 10 * 2**20)


@dataclass(frozen=True)
class NodeBudget:
    allocatable_cpu_m: int
    allocatable_mem: int
    nonbench_cpu_m: int                 # requests of everything that is not a bench pod, at G0
    nonbench_mem: int
    quota_pods: int
    quota_cpu_m: int | None = None
    quota_mem: int | None = None

    def cpu_budget_m(self) -> int:
        b = int(0.8 * (self.allocatable_cpu_m - self.nonbench_cpu_m)) - 8000
        return min(b, self.quota_cpu_m) if self.quota_cpu_m is not None else b

    def mem_budget(self) -> int:
        b = int(0.8 * (self.allocatable_mem - self.nonbench_mem)) - MEM_MARGIN
        return min(b, self.quota_mem) if self.quota_mem is not None else b


def admit(step_pods: int, mbps: float, budget: NodeBudget, pods_nonbench: int, a5: bool = False, ring_s: float = 60.0, extra_cpu_m: int = 0, extra_mem: int = 0,
          fake: bool = False) -> tuple[bool, str]:
    """The admission rule of section 8: bench requests after the step <= min(quota, 0.8 x (allocatable - non-bench requests) - 8 CPU - MEM_MARGIN (8 GiB)), and pods <= the ceiling.
    `fake`: the pods run on kwok fake nodes (stages C2-C4): they use no node pod slot or resources, so only the namespace quota (5,100) bounds them."""
    if fake:
        return (step_pods <= 5100), ("" if step_pods <= 5100 else "cp quota 5,100 pods")
    if step_pods + pods_nonbench + INFRA_PODS > ceiling(a5):
        return False, f"pod ceiling {ceiling(a5)}: {step_pods} + {pods_nonbench} + {INFRA_PODS} infra"
    if step_pods + INFRA_PODS > budget.quota_pods:           # the namespace quota counts EVERY non-terminal pod of si-c14-bench, the bench infrastructure pods included
        return False, f"quota pods {budget.quota_pods}: {step_pods} + {INFRA_PODS} infra"
    cpu, mem = pod_requests(mbps, ring_s)
    if step_pods * cpu + extra_cpu_m > budget.cpu_budget_m():
        return False, f"CPU requests {step_pods * cpu + extra_cpu_m}m > budget {budget.cpu_budget_m()}m"
    if step_pods * mem + extra_mem > budget.mem_budget():
        return False, f"memory requests {(step_pods * mem + extra_mem) / 2**30:.1f} GiB > budget {budget.mem_budget() / 2**30:.1f} GiB"
    return True, ""


def steps_for(stage: str, h: int) -> list[int]:
    """Step lists of section 8. The last entry of a density stage is the 'top' (budget limited, resolved by admission, so the list holds H as the upper bound)."""
    table = {"P": [0, 25, 50, 100, min(150, h), h], "D5": [10, 50, 100, 150, h], "D20": [10, 50, 100, h], "D50": [10, 25, 50, h],
             "S": [10, 50], "C1": [500, 1000, 2000], "C2P": [50], "C2": [2000], "C3": [1000], "C4": [2000, 5000], "R": [min(50, h)]}
    steps = table[stage]
    cap = {"C1": 2000, "C2": 2000, "C3": 1000, "C4": 5000}.get(stage)           # fake-node stages are not bound by the node's headroom
    return sorted(set(s for s in steps if s <= max(h, cap if cap is not None else h)))


def hold_seconds(stage: str, step: int, last: bool) -> float:
    """30 min per step, the top step 2 h (D50 1 h); P 10 min; S 30 min; C1 15 min; C2 30 min steady; the C2 pilot 15 min."""
    if stage == "C2P":
        return 900.0
    if stage == "C2":
        return 1800.0
    if stage in ("C3", "R"):
        return 2 * ROLLOUT_TIMEOUT_S / 1.5 + 120.0 + 2 * 60.0                      # rollout + rollback (30 min each by the gate) + tails: the plan the 50 % deadline is added to
    if stage == "C4":
        return 1200.0
    if stage == "P":
        return 600.0
    if stage == "C1":
        return 900.0
    if last and stage in ("D5", "D20"):
        return 7200.0
    if last and stage == "D50":
        return 3600.0
    return 1800.0


# ---------------------------------------------------------------------------------------------------------------------------- objects
def livesource(name: str, source_id: str, url: str, namespace: str, enabled: bool = True, position: int = 0, bitrate_bps: int = 5_000_000, labels: dict[str, str] | None = None,
               ring: str = "memory") -> dict[str, Any]:
    """A LiveSource the CRD accepts (as tests/cycle15 livesource_yaml after the D-7 fix), labelled for the bench; `interface` is empty for loopback inputs."""
    return {"apiVersion": "streaminsight.io/v1alpha1", "kind": "LiveSource", "metadata": {"name": name, "namespace": namespace, "labels": {**LABELS, **(labels or {})}},
            "spec": {"sourceId": source_id, "displayName": source_id, "url": url, "interface": "", "enabled": enabled, "expectedBitrateBps": bitrate_bps, "captureSeconds": 60,
                     "position": position, "ringBuffer": ring, "limits": {"bitrateTolerancePercent": 10, "dfMs": 50, "pcrJitterMs": 5, "pcrAccuracyAlarm": False},
                     "link": {"mode": "caller", "latencyMs": 120, "encryptionBits": 0, "ristBufferMs": 1000}}}


def loopback_url(mbps: int) -> str:
    return f"file:///opt/si-loadgen/ts/{mbps}.ts?realtime=1&mbps={mbps}"


def proberollout(namespace: str, image: str, max_percent: float = 5.0, name: str = ROLLOUT_NAME) -> dict[str, Any]:
    """The ProbeRollout the bench operator paces image changes with (stages C3 and R). Same shape as deploy/platform/crds/proberollouts.streaminsight.io.yaml; bench label so
    teardown can find it. The real object in streaminsight-ingest is never touched (BenchGuardKube refuses any other namespace)."""
    return {"apiVersion": "streaminsight.io/v1alpha1", "kind": "ProbeRollout", "metadata": {"name": name, "namespace": namespace, "labels": dict(LABELS)},
            "spec": {"image": image, "maxUnavailablePercent": max_percent, "strategy": "auto", "paused": False}}


KWOK_TAINT = "kwok.x-k8s.io/node"


def bare_pod(name: str, namespace: str, image: str = "registry.k8s.io/pause:3.10", role: str = "workload") -> dict[str, Any]:
    """Stage C4: a bare pod for kwok fake nodes only (toleration + node affinity), 1m/1Mi, never pulled (kwok does not run containers). Padding for the pod count the
    health-service LIST sees; no CR, no operator."""
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "labels": {**LABELS, "streaminsight.io/bench-role": role, "app": "c14-bare"}},
            "spec": {"priorityClassName": "si-bench", "terminationGracePeriodSeconds": 1, "automountServiceAccountToken": False, "enableServiceLinks": False,
                     "tolerations": [{"key": KWOK_TAINT, "operator": "Equal", "value": "fake", "effect": "NoSchedule"}],
                     "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
                         {"matchExpressions": [{"key": "type", "operator": "In", "values": ["kwok"]}]}]}}},
                     "containers": [{"name": "pad", "image": image, "resources": {"requests": {"cpu": "1m", "memory": "1Mi"}}}]}}


def sleep_pod(name: str, namespace: str, image: str, role: str = "workload") -> dict[str, Any]:
    """Stage P: overhead only (1m / 8Mi), bench priority class, never preempts."""
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "labels": {**LABELS, "streaminsight.io/bench-role": role, "app": "c14-sleep"}},
            "spec": {"priorityClassName": "si-bench", "terminationGracePeriodSeconds": 1, "automountServiceAccountToken": False, "enableServiceLinks": False,
                     "containers": [{"name": "sleep", "image": image, "command": ["sleep", "86400"], "resources": {"requests": {"cpu": "1m", "memory": "8Mi"}, "limits": {"memory": "32Mi"}},
                                     "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True, "runAsUser": 10001, "capabilities": {"drop": ["ALL"]}}}]}}


# ---------------------------------------------------------------------------------------------------------------------------- the stage state machine
class Env(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def set_population(self, n: int) -> None: ...
    def ready_count(self) -> int: ...
    def guard(self) -> dict[str, Any]: ...
    def record(self, event: dict[str, Any]) -> None: ...
    def teardown_l1(self, reason: str) -> None: ...


@dataclass
class StageResult:
    stage: str
    status: str = "pass"                # pass | aborted | deadline | skipped
    steps_done: list[int] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    top_admitted: int = 0
    holds: int = 0


def planned_seconds(stage: str, steps: list[int], settle_s: float = SETTLE_S) -> float:
    return sum(READY_TIMEOUT_S * 0 + settle_s + hold_seconds(stage, s, i == len(steps) - 1) for i, s in enumerate(steps))


def run_stage(stage: str, steps: list[int], mbps: float, env: Env, budget: NodeBudget, pods_nonbench: int, a5: bool = False, tick_s: float = 5.0, settle_s: float = SETTLE_S,
              ready_timeout_s: float = READY_TIMEOUT_S, holds_by_hold_secs: Callable[[str, int, bool], float] = hold_seconds, fake: bool = False, real_cap: int | None = None,
              hold_action: Callable[[int, Callable[[float, str], str | None], list[str]], str | None] | None = None) -> StageResult:
    result = StageResult(stage)
    started = env.now()
    deadline = started + 1.5 * planned_seconds(stage, steps, settle_s) + len(steps) * ready_timeout_s
    env.record({"event": "stage.start", "stage": stage, "steps": steps, "mbps": mbps, "deadline_at": deadline})

    def watch(seconds: float, label: str) -> str | None:
        """Wait `seconds` of RUN time. HOLD pauses the clock; ABORT or the deadline ends the stage. Returns None, 'aborted' or 'deadline'."""
        remaining = seconds
        while remaining > 0:
            if env.now() > deadline:
                result.reasons.append(f"stage deadline (plan + 50 %) in {label}")
                return "deadline"
            g = env.guard()
            if g.get("state") == "abort":
                result.reasons += list(g.get("reasons") or ["guard abort"])
                return "aborted"
            if g.get("state") == "hold":
                result.holds = max(result.holds, int(g.get("holds") or 0))
                env.record({"event": "stage.hold", "stage": stage, "label": label, "reasons": g.get("reasons")})
                env.sleep(tick_s)
                continue
            step = min(tick_s, remaining)
            env.sleep(step)
            remaining -= step
        return None

    for i, n in enumerate(steps):
        ok, why = admit(n if real_cap is None else min(n, real_cap), mbps, budget, pods_nonbench, a5, fake=fake)     # C1: only the enabled CRs (real_cap) have pods
        if not ok and n > 0:
            result.skipped.append((n, why))
            env.record({"event": "step.skipped", "stage": stage, "step": n, "why": why})
            break
        env.record({"event": "step.start", "stage": stage, "step": n, "t": env.now()})
        env.set_population(n)
        waited = 0.0
        while env.ready_count() < n:
            if waited >= ready_timeout_s:
                result.status, result.reasons = "aborted", [f"step {n}: only {env.ready_count()} of {n} pods ready after {ready_timeout_s:.0f} s"]
                env.teardown_l1(result.reasons[0])
                return result
            outcome = watch(tick_s, f"ramp {n}")
            if outcome:
                result.status = outcome
                env.teardown_l1("; ".join(result.reasons))
                return result
            waited += tick_s
        env.record({"event": "step.ready", "stage": stage, "step": n, "seconds": waited, "t": env.now()})
        last = i == len(steps) - 1
        if hold_action is not None:               # C3 / R / C4: what happens while the step holds (rollout + rollback, or the health-service poll) replaces the plain hold
            outcome = watch(settle_s, f"settle {n}") or hold_action(n, watch, result.reasons)
        else:
            outcome = watch(settle_s, f"settle {n}") or watch(holds_by_hold_secs(stage, n, last), f"hold {n}")
        if outcome:
            result.status = outcome
            env.teardown_l1("; ".join(result.reasons))
            return result
        result.steps_done.append(n)
        result.top_admitted = n
        env.record({"event": "step.done", "stage": stage, "step": n, "t": env.now()})
    env.set_population(0)
    if not result.steps_done and result.skipped and result.status == "pass":
        result.status = "skipped"                      # nothing ran: not a pass
    env.record({"event": "stage.end", "stage": stage, "status": result.status, "steps_done": result.steps_done, "skipped": result.skipped})
    return result


# ---------------------------------------------------------------------------------------------------------------------------- hold actions
def rollout_action(env: Any, stage: str, image_base: str, image_new: str, watch: Callable[[float, str], str | None], reasons: list[str], timeout_s: float = ROLLOUT_TIMEOUT_S,
                   poll_s: float = 15.0, quiet_s: float = 45.0, tail_s: float = 60.0, track_restarts: bool = False) -> str | None:
    """C3 / R: make sure the ProbeRollout exists at the base image, roll out to `image_new`, wait for `Complete` (updated == total), hold `tail_s`, then roll back and wait again.
    The status is written by the operator every 15 s, so a `Complete` right after the patch can be the old one: it only counts once a `Progressing` status (or fewer updated than
    total) was seen, or `quiet_s` of run time has passed (a rollout so small that it finishes between two status writes). Time only runs while the guard says run (watch).
    Records rollout.start / rollout.progress / rollout.done and the same for rollback: tests/cycle14/figures.py G7 reads them. Returns None, 'aborted' or 'deadline'."""
    env.ensure_rollout(image_base)
    for phase, image in (("rollout", image_new), ("rollback", image_base)):
        t0 = env.now()
        env.record({"event": f"{phase}.start", "stage": stage, "image": image, "t": t0})
        env.set_rollout_image(image)
        seen, elapsed, last = False, 0.0, None
        while True:
            st = env.rollout_status() or {}
            total, updated = int(st.get("total") or 0), int(st.get("updated") or 0)
            if track_restarts:
                env.restart_total()                                     # per-pod maximum, so a pod replaced during the rollout still counts its restarts (G7 R: 0)
            view = (st.get("phase"), updated, total, int(st.get("failed") or 0))
            if view != last:
                last = view
                env.record({"event": f"{phase}.progress", "stage": stage, "phase": view[0], "updated": updated, "total": total, "failed": view[3]})
            if st.get("phase") == "Progressing" or (total and updated < total):
                seen = True
            if st.get("phase") == "Complete" and total and updated == total and (seen or elapsed >= quiet_s):
                break
            if elapsed >= timeout_s:
                reasons.append(f"{phase} not complete after {timeout_s:.0f} s of run time ({st.get('phase')}, {updated}/{total})")
                env.record({"event": f"{phase}.timeout", "stage": stage, "updated": updated, "total": total})
                return "aborted"
            outcome = watch(poll_s, f"{phase} wait")
            if outcome:
                return outcome
            elapsed += poll_s
        env.record({"event": f"{phase}.done", "stage": stage, "seconds": env.now() - t0, "updated": updated, "total": total, "failed": view[3], "t": env.now()})
        outcome = watch(tail_s, f"{phase} tail")
        if outcome:
            return outcome
    if track_restarts:
        env.record({"event": "restarts", "stage": stage, "total": env.restart_total()})
    return None


def hs_action(env: Any, stage: str, seconds: float, watch: Callable[[float, str], str | None], reasons: list[str], replicas: int = 3) -> str | None:
    """C4: scale the scratch health-service to `replicas` (its 5 s LIST poll starts), hold `seconds`, scale it back to 0 (the next step's baseline). The scale events delimit
    the windows figures.py G9 compares (k3s CPU with the poll minus without)."""
    env.record({"event": "hs.scale", "stage": stage, "replicas": replicas, "t": env.now()})
    env.scale_hs(replicas)
    outcome = watch(seconds, "health-service poll")
    env.record({"event": "hs.scale", "stage": stage, "replicas": 0, "t": env.now()})
    env.scale_hs(0)
    return outcome


# ---------------------------------------------------------------------------------------------------------------------------- the cluster shell
class TokenBucket:
    def __init__(self, rate: float, burst: float, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self.rate, self.burst, self.clock, self.sleep = rate, burst, clock, sleep
        self.tokens, self.at = burst, clock()

    def take(self) -> None:
        while True:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
            self.at = now
            if self.tokens >= 1 - 1e-9:
                self.tokens = max(0.0, self.tokens - 1)
                return
            self.sleep(max(1e-4, (1 - self.tokens) / self.rate))


class ClusterEnv:                                                    # pragma: no cover (needs a cluster; exercised by tests/cycle14 on the cluster)
    def __init__(self, kube: Any, namespace: str, kind: str, mbps: int, image: str = "", publish: Callable[[dict[str, Any]], None] | None = None,
                 enabled_max: int | None = None, cr_cap: int | None = None, bare_image: str = "registry.k8s.io/pause:3.10", hs_namespace: str = "si-c14-bench") -> None:
        self.kube, self.ns, self.kind, self.mbps, self.image = kube, namespace, kind, mbps, image
        self.enabled_max = enabled_max                  # C1: only the first N CRs are enabled (1,900 disabled + up to 100 real pods)
        self.cr_cap, self.bare_image, self.hs_ns = cr_cap, bare_image, hs_namespace      # C4: pods beyond cr_cap are bare kwok pods (no CR), created at 20/s
        self.bare_bucket = TokenBucket(BARE_PER_S, 40)
        self.bucket = TokenBucket(CREATE_PER_S, 20)
        self.publish = publish or (lambda ev: print(json.dumps(ev), flush=True))
        self.target = 0

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def _names(self, n: int) -> list[str]:
        return [f"c14-{self.kind}{self.mbps}-{i:04d}" for i in range(n)]

    def set_population(self, n: int) -> None:
        from .teardown import ROLE_LABEL, WORKLOAD
        self.target = n
        bare = 0 if self.cr_cap is None else max(0, n - self.cr_cap)
        if self.cr_cap is not None:
            n = min(n, self.cr_cap)
            self._set_bare(bare)
        want = set(self._names(n))
        kind = "pods" if self.kind == "sleep" else "livesources"
        have = {o["metadata"]["name"] for o in self.kube.list(kind, self.ns, f"{ROLE_LABEL}={WORKLOAD}" if self.kind == "sleep" else "")}
        for name in sorted(want - have):
            self.bucket.take()
            if self.kind == "sleep":
                self.kube.create("pods", self.ns, sleep_pod(name, self.ns, self.image))
            else:
                idx = int(name[-4:])
                self.kube.create("livesources", self.ns, livesource(name, name, loopback_url(self.mbps), self.ns, position=idx, labels={ROLE_LABEL: WORKLOAD},
                                                                    enabled=self.enabled_max is None or idx < self.enabled_max))
        for name in sorted(have - want):
            self.bucket.take()
            self.kube.delete(kind, self.ns, name, grace_s=5)

    def _set_bare(self, n: int) -> None:
        from .teardown import ROLE_LABEL, WORKLOAD
        want = {f"c14-bare-{i:05d}" for i in range(n)}
        have = {o["metadata"]["name"] for o in self.kube.list("pods", self.ns, f"{ROLE_LABEL}={WORKLOAD},app=c14-bare")}
        for name in sorted(want - have):
            self.bare_bucket.take()
            self.kube.create("pods", self.ns, bare_pod(name, self.ns, self.bare_image))
        for name in sorted(have - want):
            self.bare_bucket.take()
            self.kube.delete("pods", self.ns, name, grace_s=1)

    # ---- C3 / R: the ProbeRollout; C4: the scratch health-service
    def ensure_rollout(self, image: str) -> None:
        from .kubeapi import KubeError
        try:
            self.kube.api.get(self.kube.api.ns_path("proberollouts", self.ns, ROLLOUT_NAME))
            self.kube.patch("proberollouts", self.ns, ROLLOUT_NAME, {"spec": {"image": image, "paused": False}})
        except KubeError as exc:
            if exc.status != 404:
                raise
            self.kube.create("proberollouts", self.ns, proberollout(self.ns, image))

    def set_rollout_image(self, image: str) -> None:
        self.kube.patch("proberollouts", self.ns, ROLLOUT_NAME, {"spec": {"image": image}})

    def rollout_status(self) -> dict[str, Any] | None:
        return (self.kube.api.get(self.kube.api.ns_path("proberollouts", self.ns, ROLLOUT_NAME)) or {}).get("status")

    def restart_total(self) -> int:
        """Sum over every probe pod seen so far of its highest container restartCount (stage R: containers of bench probes must not restart)."""
        seen = getattr(self, "_rc", None)
        if seen is None:
            seen = self._rc = {}
        for p in self.kube.list("pods", self.ns):
            name = p["metadata"]["name"]
            if name.startswith("probe-"):
                n = sum(int(c.get("restartCount") or 0) for c in (p.get("status") or {}).get("containerStatuses") or [])
                seen[name] = max(seen.get(name, 0), n)
        return sum(seen.values())

    def scale_hs(self, replicas: int) -> None:
        self.kube.patch("deployments", self.hs_ns, HS_DEPLOYMENT, {"spec": {"replicas": replicas}})

    def ready_count(self) -> int:
        if self.cr_cap is not None:
            bare_up = sum(1 for p in self.kube.list("pods", self.ns, "app=c14-bare") if (p.get("status") or {}).get("phase") == "Running")
            return self._ready_operator_pods() + bare_up
        return self._ready_operator_pods()

    def _ready_operator_pods(self) -> int:
        pods = self.kube.list("pods", self.ns)
        prefix = f"c14-{self.kind}{self.mbps}-" if self.kind == "sleep" else "probe-c14-"
        running = sum(1 for p in pods if (p.get("status") or {}).get("phase") == "Running" and p["metadata"]["name"].startswith(prefix))
        if self.kind != "sleep" and self.enabled_max is not None:
            return running + max(0, min(self.target, self.cr_cap or self.target) - self.enabled_max)      # disabled CRs have no pod: they count as ready
        return running

    def guard(self) -> dict[str, Any]:
        from .kubeapi import KubeError
        try:
            cm = self.kube.api.get(self.kube.api.ns_path("configmaps", self.ns, "c14-guard"))
        except KubeError:
            return {"state": "run"}
        data = cm.get("data") or {}
        try:
            doc = json.loads(data.get("guard") or "{}")
        except ValueError:
            doc = {}
        if data.get("state") in ("aborted", "stopped"):
            doc = {"state": "abort", "reasons": [data.get("reason") or "stopped"]}
        return doc or {"state": "run"}

    def record(self, event: dict[str, Any]) -> None:
        self.publish(event)

    def teardown_l1(self, reason: str) -> None:
        from .teardown import Teardown
        Teardown(self.kube, log=lambda *a, **k: print(json.dumps({"teardown": a, **k}), flush=True)).l1(reason)
