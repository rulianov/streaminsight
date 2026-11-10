"""Test doubles: a controllable clock, a Kubernetes API that behaves like the pieces the operator uses (including a tiny kubelet for in-place
resize), a NATS messenger, and builders for LiveSources. Same method names as source_controller.kube.Kube."""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any

from source_controller import log as sc_log
from source_controller import podview as pv
from source_controller.caches import Caches
from source_controller.config import Config
from source_controller.events import Recorder
from source_controller.kube import Conflict, Invalid, NotFound
from source_controller.kvcache import KvCache
from source_controller.metrics import Metrics
from source_controller.podspec import PodBuilder, Templates
from source_controller.quantity import cpu_millis, fmt_mem, memory_bytes
from source_controller.reconciler import Reconciler
from source_controller.sizer import Sizer

sc_log.QUIET = True
NS = "streaminsight-ingest"
IMAGE = "example.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker:1.1.0-abc1234"
ROOT = Path(__file__).resolve().parents[3]
import os
TEMPLATE_DIR = Path(os.environ.get("SC_TEMPLATE_DIR") or (ROOT / "deploy" / "probe-worker"))
if not (TEMPLATE_DIR / "pod-template.yaml").exists():                        # inside the image: templates/ next to tests/
    TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
T0 = 1_800_000_000.0


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def merge(target: dict[str, Any], patch: dict[str, Any]) -> None:
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


class FakeKube:
    """Zero-latency API server + kubelet. `resize_mode`: apply | defer | infeasible | inprogress | error | unsupported."""

    def __init__(self, caches: Caches, clock: Clock) -> None:
        self.caches, self.clock = caches, clock
        self.pods: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, Any]] = []
        self.resize_mode = "apply"
        self.leases: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.uid_seq = 0
        self.rv = 0
        self.fail_create: Exception | None = None

    # ---- bookkeeping
    def _touch(self, pod: dict[str, Any]) -> dict[str, Any]:
        self.rv += 1
        pod["metadata"]["resourceVersion"] = str(self.rv)
        self.caches.upsert_pod(copy.deepcopy(pod))
        return copy.deepcopy(pod)

    def writes(self, verb: str | None = None) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if verb is None or c[0] == verb]

    # ---- pods
    def create_pod(self, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.fail_create:
            raise self.fail_create
        name = body["metadata"]["name"]
        if name in self.pods:
            raise Conflict("AlreadyExists")
        self.calls.append(("create_pod", name, None))
        pod = copy.deepcopy(body)
        self.uid_seq += 1
        pod["metadata"].update({"uid": f"uid-{self.uid_seq}", "creationTimestamp": pv.iso(self.clock.now), "namespace": ns})
        pod["status"] = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/1 nodes are available"}]}
        self.pods[name] = pod
        return self._touch(pod)

    def delete_pod(self, ns: str, name: str, uid: str | None = None, grace_s: int | None = None) -> None:
        pod = self.pods.get(name)
        if pod is None:
            return
        if uid and pod["metadata"]["uid"] != uid:
            raise Conflict("uid precondition")
        self.calls.append(("delete_pod", name, None))
        del self.pods[name]
        self.caches.delete_pod(pod)

    def patch_pod(self, ns: str, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        if name not in self.pods:
            raise NotFound()
        self.calls.append(("patch_pod", name, patch))
        merge(self.pods[name], patch)
        return self._touch(self.pods[name])

    def resize_pod(self, ns: str, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        if self.resize_mode == "unsupported":
            raise NotFound("the server could not find the requested resource")
        pod = self.pods.get(name)
        if pod is None:
            raise NotFound()
        self.calls.append(("resize_pod", name, patch))
        main = pv.container(pod)
        for item in patch["spec"]["containers"]:
            merge(main.setdefault("resources", {}), item["resources"])
        status = pod.setdefault("status", {})
        conds = [c for c in status.get("conditions", []) if c["type"] not in ("PodResizePending", "PodResizeInProgress")]
        status["conditions"] = conds
        mode = self.resize_mode
        has_requests = any("requests" in item["resources"] for item in patch["spec"]["containers"])
        if mode == "defer-requests":
            mode = "defer"
        if mode in ("defer", "infeasible") and not has_requests:
            mode = "apply"                                 # a limit-only change needs no scheduler capacity; a request increase on a full node is deferred
        if mode == "inprogress-limits":                    # a limit decrease with usage above the new limit stays in progress
            only_limits = all(set(item["resources"]) == {"limits"} for item in patch["spec"]["containers"])
            lowered = only_limits and memory_bytes(pv.container(pod)["resources"]["limits"]["memory"]) < memory_bytes(
                status["containerStatuses"][0]["resources"]["limits"]["memory"])
            mode = "inprogress" if lowered else "apply"
        applied = (status.get("containerStatuses") or [{}])[0].get("resources")
        if mode in ("defer", "infeasible", "inprogress") and applied == main.get("resources"):
            mode = "apply"                                  # nothing pending any more (for example a revert to the allocated values)
        if mode == "apply":
            self.kubelet_sync(name)
        elif mode == "defer":
            conds.append({"type": "PodResizePending", "status": "True", "reason": "Deferred", "message": "Node didn't have enough capacity: memory, requested: 1, used: 2, capacity: 3"})
        elif mode == "infeasible":
            conds.append({"type": "PodResizePending", "status": "True", "reason": "Infeasible", "message": "Node didn't have enough capacity"})
        elif mode == "inprogress":
            conds.append({"type": "PodResizeInProgress", "status": "True"})
        elif mode == "error":
            conds.append({"type": "PodResizeInProgress", "status": "True", "reason": "Error", "message": "cgroup write failed"})
        return self._touch(pod)

    # ---- kubelet
    def kubelet_run(self, name: str, node: str = "tsanalyzer") -> None:
        pod = self.pods[name]
        pod["spec"]["nodeName"] = node
        res = pod["spec"]["containers"][0].get("resources")
        pod["status"] = {"phase": "Running", "startTime": pv.iso(self.clock.now), "conditions": [{"type": "PodScheduled", "status": "True"}],
                         "containerStatuses": [{"name": "probe", "restartCount": 0, "ready": True, "resources": copy.deepcopy(res),
                                                "state": {"running": {"startedAt": pv.iso(self.clock.now)}}}]}
        self._touch(pod)

    def kubelet_sync(self, name: str) -> None:
        pod = self.pods[name]
        status = pod["status"]
        if "containerStatuses" not in status:
            return
        status["conditions"] = [c for c in status.get("conditions", []) if c["type"] not in ("PodResizePending", "PodResizeInProgress")]
        status["containerStatuses"][0]["resources"] = copy.deepcopy(pod["spec"]["containers"][0]["resources"])
        self._touch(pod)

    def kubelet_oom(self, name: str, exit_code: int = 137) -> None:
        pod = self.pods[name]
        cs = pod["status"]["containerStatuses"][0]
        cs["restartCount"] += 1
        cs["lastState"] = {"terminated": {"exitCode": exit_code, "reason": "Error", "finishedAt": pv.iso(self.clock.now)}}
        cs["state"] = {"running": {"startedAt": pv.iso(self.clock.now)}}
        self._touch(pod)

    def kill(self, name: str, phase: str = "Failed") -> None:
        self.pods[name]["status"]["phase"] = phase
        self._touch(self.pods[name])

    # ---- status / events / leases
    def patch_livesource_status(self, ns: str, name: str, status: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("patch_status", name, status))
        cr = copy.deepcopy(self.caches.get_cr(name))
        merge(cr.setdefault("status", {}), status)
        self.caches.upsert_cr(cr)
        return cr

    def patch_rollout_status(self, ns: str, name: str, status: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("patch_rollout_status", name, status))
        return {}

    def create_event(self, ns: str, body: dict[str, Any]) -> None:
        self.events.append(body)

    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None:
        return copy.deepcopy(self.leases.get(name))

    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        if body["metadata"]["name"] in self.leases:
            raise Conflict()
        self.rv += 1
        body = copy.deepcopy(body)
        body["metadata"]["resourceVersion"] = str(self.rv)
        self.leases[body["metadata"]["name"]] = body
        return copy.deepcopy(body)

    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        current = self.leases.get(name)
        if current is None:
            raise NotFound()
        if body["metadata"].get("resourceVersion") != current["metadata"]["resourceVersion"]:
            raise Conflict()
        self.rv += 1
        body = copy.deepcopy(body)
        body["metadata"]["resourceVersion"] = str(self.rv)
        self.leases[name] = body
        return copy.deepcopy(body)

    def list_pod_metrics(self, ns: str) -> list[dict[str, Any]]:
        return []


class FakeMessenger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool, int]] = []
        self.ok = True

    def set_active(self, pod_uid: str, active: bool, epoch: int) -> bool:
        self.calls.append((pod_uid, active, epoch))
        return self.ok


def livesource(name: str = "ls-la-0123456789", source_id: str = "la", url: str = "srt://203.0.113.5:9000", interface: str = "", mode: str = "caller",
               expected: int = 0, seconds: int = 60, enabled: bool = True, engine: str = "probe", record: str | None = None, shadow: str | None = None,
               position: int = 1, **spec_extra: Any) -> dict[str, Any]:
    annotations = {"streaminsight.io/engine": engine}
    if record is not None:
        annotations["streaminsight.io/record"] = record
    if shadow is not None:
        annotations["streaminsight.io/shadow"] = shadow
    spec = {"sourceId": source_id, "displayName": source_id.upper(), "url": url, "interface": interface, "enabled": enabled, "expectedBitrateBps": expected,
            "captureSeconds": seconds, "position": position,
            "limits": {"bitrateTolerancePercent": 15.0, "dfMs": 50.0, "pcrJitterMs": 25.0, "pcrAccuracyAlarm": True},
            "link": {"mode": mode, "latencyMs": 0, "encryptionBits": 0, "ristBufferMs": 0}}
    spec.update(spec_extra)
    return {"apiVersion": "streaminsight.io/v1alpha1", "kind": "LiveSource",
            "metadata": {"name": name, "namespace": NS, "uid": f"cr-{name}", "generation": 1, "annotations": annotations, "labels": {}}, "spec": spec}


class Rig:
    """One Reconciler over fakes. `step(cr)` reconciles once and lets the kubelet start any pod that is scheduled-pending."""

    def __init__(self, cfg: Config | None = None, **cfg_over: Any) -> None:
        self.clock = Clock()
        self.cfg = (cfg or Config(default_image=IMAGE, template_dir=str(TEMPLATE_DIR))).with_(**cfg_over)
        self.caches = Caches()
        self.kube = FakeKube(self.caches, self.clock)
        self.sizer = Sizer(self.cfg, self.clock)
        self.kv = KvCache(self.clock)
        self.messenger = FakeMessenger()
        self.metrics = Metrics()
        self.builder = PodBuilder(Templates(self.cfg.template_dir), self.cfg.model, NS, True, test_inputs=self.cfg.test_inputs)
        self.events = Recorder(self.kube, NS, "test", self.cfg.events_per_cr_s, 1000, self.metrics, self.clock)
        self.rec = self.new_reconciler()
        for node in ("tsanalyzer",):
            self.caches.upsert_node({"metadata": {"name": node, "labels": {"streaminsight.io/multicast": "true", "streaminsight.io/if-media": "bond0",
                                                                               "streaminsight.io/listener": "true"}},
                                     "status": {"allocatable": {"memory": "64320868Ki"}, "addresses": [{"type": "InternalIP", "address": "192.0.2.105"}]}})

    def new_reconciler(self) -> Reconciler:
        return Reconciler(self.cfg, self.kube, self.caches, self.sizer, self.kv, self.messenger, self.builder, self.metrics, self.events,
                          clock=self.clock, mono=self.clock)

    def add(self, cr: dict[str, Any]) -> str:
        self.caches.upsert_cr(cr)
        return cr["metadata"]["name"]

    def edit(self, name: str, mutate) -> None:
        cr = copy.deepcopy(self.caches.get_cr(name))
        mutate(cr)
        cr["metadata"]["generation"] += 1
        self.caches.upsert_cr(cr)

    def pods(self, name: str) -> list[dict[str, Any]]:
        return [p for p in self.caches.cr_pods(name)]

    def start_pending(self) -> None:
        for name, pod in list(self.kube.pods.items()):
            if pod["status"].get("phase") == "Pending" and "containerStatuses" not in pod["status"]:
                self.kube.kubelet_run(name)

    def kv_state(self, cr: str, pod: dict[str, Any], status: str = "running", bitrate: float | None = None, ws: int | None = None,
                 oom: int | None = None, recording: bool = False, shadow: bool = True) -> None:
        value: dict[str, Any] = {"pod_uid": pv.uid(pod), "status": status, "engine_hint": "probe", "published_at": self.clock.now, "recording": recording or None,
                                 "active": pv.is_active(pod), "metrics": {}}
        if bitrate is not None:
            value["metrics"]["bitrate_bps"] = bitrate
        if ws is not None or oom is not None:
            value["cgroup"] = {"memory_current": ws, "inactive_file": 0, "memory_max": None, "oom_kill": oom}
        self.kv.put(shadow, cr, value)
        from source_controller.sizer import Observation
        current = [p for p in self.caches.cr_pods(cr) if pv.uid(p) == pv.uid(pod)]
        ps = self.rec._ps(current[0]) if current and pv.is_active(current[0]) else None
        self.sizer.observe(cr, Observation.parse(shadow, value), ps, self.clock.now)

    def step(self, name: str, start: bool = True) -> float | None:
        delay = self.rec.reconcile(name)
        if start:
            self.start_pending()
        return delay

    def settle(self, name: str, rounds: int = 6) -> None:
        for _ in range(rounds):
            self.step(name)
            self.clock.advance(1)
