"""The reconcile function (design 3, 4): level-triggered, per LiveSource, from the informer caches only.

    reconcile(cr_name) -> seconds until the CR must be looked at again (None = only on the next event)

It runs on a worker thread (the official client blocks), at most once per CR at a time (WorkQueue). Everything it needs to survive a crash
is on the pod (annotations) or in the pod spec; nothing is persisted on the CR except `status`, and that only when the computed value differs.

Per CR, first matching row of design 3:
    no pod, wanted                  -> create (create limiter)
    pod, not wanted                 -> delete (flip-back grace and recordings only when only the shadow was switched off)
    pod terminated / evicted        -> delete, then create
    template-hash differs           -> replace now (spec edit): make-before-break (cni, multicast-host) or break-before-make (listener-host)
    image / template differs        -> replace when ProbeRollout grants a slot
    only position differs           -> patch the pod annotation, no restart
    restart with exit 137 / oom_kill, or a sizing trigger -> write the intent on the pod, then resize in place (limit first, then requests)
    two pods                        -> finish the make-before-break: promote the ready one, stand the other down, delete it
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from . import consts as C
from . import contentcheck
from . import podview as pv
from .caches import Caches
from .config import Config
from .events import Recorder
from .kube import Conflict, Invalid, Kube, KubeError, NotFound
from .kvcache import KvCache
from .limiter import TokenBucket
from .log import log
from .metrics import Metrics
from .model import Resources, basis_mbps, desired_resources
from .podspec import PodBuilder, Refused, classify, pod_name, slot_of, spec_json, template_hash, with_port
from .ports import PortAllocator
from .quantity import GIB, MIB, fmt_cpu, fmt_mem, memory_bytes
from .rollout import RolloutGate
from .sizer import Decision, PodSizeState, Sizer
from .statusbuild import Cond, conditions, merge_diff, quantize_measured

URGENT = ("safety-grow", "oom")
GROWS = ("model-grow", "safety-grow", "oom")


def _position(cr: dict[str, Any]) -> float:
    pos = (cr.get("spec") or {}).get("position")
    return float(pos) if isinstance(pos, (int, float)) and not isinstance(pos, bool) else 1e18


class Messenger(Protocol):
    def set_active(self, pod_uid: str, active: bool, epoch: int) -> bool: ...


@dataclass
class Work:
    """Everything one reconcile learned, for the status."""
    key: str
    delay: float | None = None
    reason: str = ""
    resized: Cond | None = None
    memory: Cond | None = None
    config: Cond = (C.C_CONFIG, "True", "Valid", "")
    unschedulable: str | None = None
    notes: list[str] = field(default_factory=list)

    def later(self, seconds: float) -> None:
        seconds = max(0.2, seconds)
        self.delay = seconds if self.delay is None else min(self.delay, seconds)

    def say(self, text: str) -> None:
        if not self.reason:
            self.reason = text


@dataclass
class Ctx:
    name: str
    cr: dict[str, Any]
    spec: dict[str, Any]
    engine: str
    record_req: str
    record: bool
    shadow: bool
    enabled: bool
    cls: str | None
    want: bool
    image: str
    version: str
    hash: str
    restart_at: str = ""                  # the CR's streaminsight.io/restart-at (empty = none requested)
    content: dict[str, Any] | None = None  # 2.4.0: picture and sound checks wanted on this source
    over_limit: bool = False              # ... but the trial limit is reached
    expected: str | None = None            # 2.4.0: the saved expected content, as the pod annotation


def unschedulable_class(status: dict[str, Any]) -> str:
    """Fixed label set for si_sources_unschedulable (no scheduler text as a label: cardinality). The message stays in the CR."""
    for cond in status.get("conditions") or []:
        if cond.get("type") == C.C_CONFIG and cond.get("reason") == "NoMulticastNode":
            return "NoMulticastNode"
    text = (status.get("reason") or "").lower()
    if "insufficient cpu" in text:
        return "InsufficientCPU"
    if "insufficient memory" in text:
        return "InsufficientMemory"
    return "Other"


class Reconciler:
    def __init__(self, cfg: Config, kube: Kube, caches: Caches, sizer: Sizer, kv: KvCache, messenger: Messenger, builder: PodBuilder,
                 metrics: Metrics, events: Recorder, clock: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic) -> None:
        self.cfg, self.kube, self.caches, self.sizer, self.kv, self.messenger = cfg, kube, caches, sizer, kv, messenger
        self.builder, self.metrics, self.events, self.clock = builder, metrics, events, clock
        self.gate = RolloutGate(cfg.rollout_max_unavailable_percent)
        self.ports = PortAllocator(cfg.listener_port_lo, cfg.listener_port_hi)
        self.limiters = {"create": TokenBucket(cfg.rate_create, cfg.rate_create_burst, mono),
                         "delete": TokenBucket(cfg.rate_delete, cfg.rate_delete_burst, mono),
                         "resize": TokenBucket(cfg.rate_resize, cfg.rate_resize_burst, mono),
                         "urgent": TokenBucket(cfg.rate_resize_urgent, cfg.rate_resize_urgent * 2, mono),
                         "status": TokenBucket(cfg.rate_status, cfg.rate_status_burst, mono)}
        self.resize_unsupported = False
        self.infeasible_until: dict[str, float] = {}
        self.resize_errors: dict[str, tuple[int, float]] = {}
        self.resize_started: dict[str, float] = {}
        self.inprogress_since: dict[str, float] = {}
        self.deferred_since: dict[str, float] = {}
        self.replace_backoff: dict[str, float] = {}
        self.unwanted_since: dict[str, float] = {}
        self.ports_ready = False
        self.shrink_hold: dict[str, tuple[float, str]] = {}          # pod uid -> (until, message): a reverted limit shrink is not retried for 6 h
        self.foreign_attempts: dict[str, int] = {}
        self.carry: dict[str, tuple[int, str, int, float]] = {}      # break-before-make: sizing of the deleted pod, for its successor
        self._describe()

    def _describe(self) -> None:
        m = self.metrics
        for name, text in (("si_sources", "LiveSources by phase and class"), ("si_pod_actions_total", "pod create/delete/replace actions"),
                           ("si_pod_resize_total", "resize patches by trigger, direction and result"), ("si_resize_pending", "pods whose resize the kubelet defers"),
                           ("si_probe_oom_total", "OOM kills of probe containers seen by the operator"), ("si_api_writes_total", "API writes by resource and verb"),
                           ("si_limiter_wait_seconds", "last wait suggested by a limiter"), ("si_resize_latency_seconds", "resize patch to applied")):
            m.describe(name, text)

    # ================================================================== entry point
    def reconcile(self, key: str) -> float | None:
        started = time.perf_counter()
        try:
            return self._reconcile(key)
        finally:
            self.metrics.observe("si_reconcile_duration_seconds", time.perf_counter() - started)

    def _reconcile(self, key: str) -> float | None:
        cr = self.caches.get_cr(key)
        if cr is None:
            self._cr_gone(key)
            return None
        w = Work(key)
        if not self.ports_ready:
            self.ports.rebuild(self.caches.all_pods())
            self.ports_ready = True
        ctx = self._ctx(cr, w)
        pods = self.caches.cr_pods(key)
        for pod in pods:                                        # dead bare pods never come back
            if pv.is_terminal(pod) and not pv.is_terminating(pod):
                self._delete(ctx, pod, w, "terminated")
        live = [p for p in pods if not pv.is_terminating(p) and not pv.is_terminal(p)]
        if not ctx.want:
            self._unwanted(ctx, live, w)
        else:
            self.unwanted_since.pop(key, None)
            if not live:
                self.gate.release(key)
                self._create(ctx, None, True, pods, w)
            elif len(live) == 1:
                self._single(ctx, live[0], pods, w)
            else:
                self._replacement(ctx, live, pods, w)
        self._write_status(ctx, self.caches.cr_pods(key), w)
        return w.delay

    def _cr_gone(self, key: str) -> None:
        """The owner reference lets the garbage collector delete the pods; only the in-memory state needs cleaning."""
        self.ports.release(key)
        self.sizer.forget(key)
        self.kv.forget_cr(key)
        self.gate.release(key)
        self.unwanted_since.pop(key, None)
        self.replace_backoff.pop(key, None)

    # ================================================================== context
    def _ctx(self, cr: dict[str, Any], w: Work) -> Ctx:
        spec, meta = cr["spec"], cr["metadata"]
        ann = pv.annotations(cr)
        engine = ann.get(C.A_ENGINE, "legacy")
        record_req = ann.get(C.A_RECORD, "legacy")
        shadow_text = ann.get(C.A_SHADOW)
        shadow = self.cfg.shadow_default if shadow_text not in ("true", "false") else shadow_text == "true"
        enabled = spec.get("enabled", True) is not False
        record = record_req == "probe" and engine == "probe"
        if record_req == "probe" and engine != "probe":
            w.config = (C.C_CONFIG, "False", "RecordNeedsEngineProbe", "streaminsight.io/record=probe needs streaminsight.io/engine=probe; treated as record=legacy")
        cls: str | None = None
        try:
            cls = classify(spec, self.cfg.test_inputs)
            pod_name(meta["name"], 1)
        except Refused as exc:
            w.config = (C.C_CONFIG, "False", exc.reason, str(exc))
        want = enabled and cls is not None and (engine == "probe" or shadow)
        if cls == C.CLASS_MULTICAST and want and not self.caches.has_label_node("streaminsight.io/if-media", spec.get("interface", "")):
            # on EVERY pass, not only when the pod is created (cluster test F-13): the condition must stay visible while the pod is Unschedulable
            w.config = (C.C_CONFIG, "False", "NoMulticastNode", f"no ready node labelled streaminsight.io/if-media={spec.get('interface')} and streaminsight.io/multicast=true")
        image = self.image()
        version = image.rsplit(":", 1)[-1] if ":" in image.rsplit("/", 1)[-1] else "unknown"
        content = contentcheck.wanted(cr) if record and want else None   # a shadow probe's state is not used
        expected = contentcheck.expected(cr) if record and want else None
        over_limit = content is not None and meta["name"] not in self._content_admitted()
        if over_limit:
            w.later(30.0)                                                # a slot may become free
        return Ctx(meta["name"], cr, spec, engine, record_req, record, shadow, enabled, cls, want, image, version,
                   template_hash(spec, cls or "", record), ann.get(C.A_RESTART_AT) or "", content, over_limit, expected)

    # ------------------------------------------------------------------ picture and sound checks (2.4.0)
    def _content_admitted(self) -> set[str]:
        full = contentcheck.limit_reason(self.cfg.content_check_limit)
        candidates = []
        for cr in sorted(self.caches.all_crs(), key=lambda c: (_position(c), pv.name(c))):
            ann = pv.annotations(cr)
            if (cr.get("spec") or {}).get("enabled", True) is False or ann.get(C.A_ENGINE) != "probe" or ann.get(C.A_RECORD) != "probe" \
                    or contentcheck.wanted(cr) is None:
                continue
            name = pv.name(cr)
            candidates.append((name, any(contentcheck.holds_slot(pv.annotations(p).get(C.A_CONTENT), full)
                                         for p in self.caches.cr_pods(name))))
        return contentcheck.admit(candidates, self.cfg.content_check_limit)

    def _content_annotation(self, ctx: Ctx, pod: dict[str, Any] | None) -> str | None:
        if ctx.content is None:
            return None
        blocked = contentcheck.limit_reason(self.cfg.content_check_limit) if ctx.over_limit else None
        if blocked is None and pod is not None and pv.resize_state(pod)[0] in ("deferred", "infeasible"):
            blocked = contentcheck.NO_MEMORY
        return contentcheck.annotation(ctx.content, self.cfg.content_check_timezone, blocked)

    def _sizing_spec(self, ctx: Ctx) -> dict[str, Any]:
        """The spec as the model sees it: a checked source needs more memory and CPU (in-place resize, no new pod)."""
        return {**ctx.spec, "contentCheck": True} if ctx.content is not None and not ctx.over_limit else ctx.spec

    def image(self) -> str:
        rollout = self.caches.rollout
        return ((rollout or {}).get("spec") or {}).get("image") or self.cfg.default_image

    # ================================================================== unwanted
    def _unwanted(self, ctx: Ctx, live: list[dict[str, Any]], w: Work) -> None:
        if not live:
            self.ports.release(ctx.name)
            self.unwanted_since.pop(ctx.name, None)
            w.say("input disabled" if not ctx.enabled else "engine=legacy and no shadow: no probe pod")
            return
        graceful = ctx.enabled and ctx.cls is not None and not ctx.shadow and ctx.engine != "probe"     # flipped back, shadow off
        if graceful:
            since = self.unwanted_since.setdefault(ctx.name, self.clock())
            waited = self.clock() - since
            recording = self.kv.recording(ctx.name)
            if waited < self.cfg.flip_back_grace_s or (recording and waited < self.cfg.flip_back_max_wait_s):
                w.say("flip back: probe pod kept until the grace period ends" + (" and the recording stops" if recording else ""))
                w.later(min(30.0, max(1.0, self.cfg.flip_back_grace_s - waited)) if not recording else 30.0)
                return
        for pod in live:
            self._delete(ctx, pod, w, "not wanted")
        w.say("input disabled" if not ctx.enabled else "engine=legacy and no shadow: pod removed")

    # ================================================================== create
    def _sizing_for_new(self, ctx: Ctx, old: dict[str, Any] | None) -> tuple[int, str, int]:
        """(mbps, basis, limit_floor_bytes). A replacement inherits the sizing of the pod it replaces, unless the spec's own bitrate changed."""
        model = self.cfg.model
        if old is not None:
            oann = pv.annotations(old)
            try:
                old_spec = json.loads(oann.get(C.A_SPEC, "{}"))
            except ValueError:
                old_spec = {}
            if oann.get(C.A_SIZED_BPS, "").isdigit() and old_spec.get("expectedBitrateBps") == ctx.spec.get("expectedBitrateBps"):
                return int(oann[C.A_SIZED_BPS]) // 1_000_000, oann.get(C.A_SIZED_BASIS, "measured"), int(oann.get(C.A_LIMIT_FLOOR, "0") or 0)
        carried = self.carry.get(ctx.name)
        if carried and self.clock() - carried[3] < 600:
            return carried[0], carried[1], carried[2]
        measured = ((ctx.cr.get("status") or {}).get("measured") or {}).get("peakBitrateBps")
        mbps, basis = basis_mbps(ctx.spec, measured, self.kv.legacy_bitrate(ctx.name), model)
        return mbps, basis, 0

    def _cap(self, node_name: str | None) -> int:
        cap = self.cfg.max_memory_limit
        node = self.caches.node(node_name) if node_name else None
        if node:
            alloc = ((node.get("status") or {}).get("allocatable") or {}).get("memory")
            if alloc:
                cap = min(cap, int(memory_bytes(alloc) * self.cfg.max_node_fraction))
        return cap

    def _create(self, ctx: Ctx, old: dict[str, Any] | None, active: bool, all_pods: list[dict[str, Any]], w: Work, cause: str = "create") -> bool:
        now = self.clock()
        if old is None:
            self.replace_backoff.pop(ctx.name, None)          # no probe to keep: the pause after a failed replacement does not apply
        elif ctx.name in self.replace_backoff and self.replace_backoff[ctx.name] > now:
            w.later(self.replace_backoff[ctx.name] - now)
            w.say("replacement failed recently; backing off")
            return False
        listen = None
        if ctx.cls == C.CLASS_LISTENER:
            listen = self.ports.allocate(ctx.name, self.caches.listener_nodes(self.cfg.listener_label))
            if listen is None:
                w.unschedulable = f"no ready node labelled {self.cfg.listener_label}=true with a free port"
                w.config = (C.C_CONFIG, "False", "NoListenerNode", w.unschedulable)
                w.later(30.0)
                return False
        elif ctx.cls == C.CLASS_MULTICAST and not self.caches.has_label_node("streaminsight.io/if-media", ctx.spec.get("interface", "")):
            w.config = (C.C_CONFIG, "False", "NoMulticastNode", f"no ready node labelled streaminsight.io/if-media={ctx.spec.get('interface')} and streaminsight.io/multicast=true")
            w.say(w.config[3])                                                     # still created: the scheduler reports Unschedulable with its own message
        taken = {pv.name(p) for p in all_pods}
        slot = 0 if pod_name(ctx.name, 0) not in taken else 1
        if pod_name(ctx.name, slot) in taken:
            w.later(1.0)                                                           # both names busy (a terminating pod): wait for the GC
            return False
        mbps, basis, floor = self._sizing_for_new(ctx, old)
        resources, _ = desired_resources(self._sizing_spec(ctx), mbps, floor, self.cfg.model, cap_limit=self._cap(None))
        extra: dict[str, str] = {}
        content = self._content_annotation(ctx, None)
        if content:
            extra[C.A_CONTENT] = content
        if ctx.expected:
            extra[C.A_EXPECTED] = ctx.expected
        if floor:
            extra[C.A_LIMIT_FLOOR] = str(floor)
        if ctx.restart_at:
            extra[C.A_RESTART_HANDLED_AT] = ctx.restart_at                # this pod satisfies the request: no replacement loop
        if old is not None:
            for k in (C.A_LAST_GROW, C.A_LAST_SHRINK, C.A_PIN, C.A_LAST_RESIZE):
                if k in pv.annotations(old):
                    extra[k] = pv.annotations(old)[k]
        try:
            pod = self.builder.render(ctx.cr, image=ctx.image, version=ctx.version, resources=resources, sized_mbps=mbps, basis=basis,
                                      active=active, record=ctx.record, slot=slot, listen=listen, extra_annotations=extra)
        except Refused as exc:
            w.config = (C.C_CONFIG, "False", "Unsupported", str(exc))
            return False
        if not self.limiters["create"].try_acquire():
            self.metrics.set("si_limiter_wait_seconds", self.limiters["create"].wait_time(), limiter="create")
            w.later(self.limiters["create"].wait_time())
            return False
        try:
            created = self.kube.create_pod(self.cfg.namespace, pod)
        except Conflict:
            # AlreadyExists: either our own pod that the watch has not delivered yet (deterministic names make this idempotent), or a pod we do
            # not manage under the same name (a cycle 12 fixture pod: it is never adopted, `99-cleanup.sh` removes it first)
            name = pod["metadata"]["name"]
            w.config = (C.C_CONFIG, "False", "ForeignPod", f"a pod named {name} exists that source-controller does not manage; it is not adopted")
            w.say(w.config[3])
            n = self.foreign_attempts[ctx.name] = self.foreign_attempts.get(ctx.name, 0) + 1
            w.later(min(self.cfg.resync_s, 5.0 * 2 ** min(n - 1, 10)))      # back off to the resync interval instead of a 5 s hot loop (test F-3)
            return False
        except Invalid as exc:
            w.config = (C.C_CONFIG, "False", "PodRejected", str(exc)[:300])
            w.later(60.0)
            return False
        self.metrics.inc("si_api_writes_total", resource="pods", verb="create")
        self.metrics.inc("si_pod_actions_total", action="replace" if old is not None else "create")
        self.foreign_attempts.pop(ctx.name, None)
        self.caches.upsert_pod(created)
        self.events.emit(ctx.cr, "Replaced" if old is not None else "Created",
                         f"pod {pv.name(created)} ({ctx.cls}, {mbps} Mb/s {basis})" + (f", replacing {pv.name(old)} ({cause})" if old else ""))
        log("pod.created", cr=ctx.name, pod=pv.name(created), cls=ctx.cls, mbps=mbps, basis=basis, active=active, cause=cause)
        w.later(self.cfg.resize_settle_s)
        return True

    def _delete(self, ctx: Ctx, pod: dict[str, Any], w: Work, why: str) -> bool:
        if not self.limiters["delete"].try_acquire():
            w.later(self.limiters["delete"].wait_time())
            return False
        try:
            self.kube.delete_pod(self.cfg.namespace, pv.name(pod), uid=pv.uid(pod))
        except KubeError as exc:
            if exc.status != 409:
                raise
        self.metrics.inc("si_api_writes_total", resource="pods", verb="delete")
        self.metrics.inc("si_pod_actions_total", action="delete")
        log("pod.deleted", cr=ctx.name, pod=pv.name(pod), why=why)
        w.later(1.0)
        return True

    # ================================================================== one live pod
    def _single(self, ctx: Ctx, pod: dict[str, Any], all_pods: list[dict[str, Any]], w: Work) -> None:
        ann = pv.annotations(pod)
        if ann.get(C.A_TEMPLATE_HASH) != ctx.hash:
            self._start_replace(ctx, pod, all_pods, "spec", w)
            return
        if ctx.restart_at and ann.get(C.A_RESTART_HANDLED_AT) != ctx.restart_at:
            self._start_replace(ctx, pod, all_pods, "restart", w)        # cycle 16a: counters reset = a fresh probe process
            return
        if pv.container(pod).get("image") != ctx.image or ann.get(C.A_TEMPLATE_REV) != self.builder.templates.rev:
            granted, why = self._rollout_slot(ctx)
            if granted:
                self._start_replace(ctx, pod, all_pods, "image", w)
                return
            w.say(f"image update waiting: {why}")
            w.later(5.0)
        else:
            self.gate.release(ctx.name)
        if not pv.is_active(pod):                               # the old pod went away mid-replacement: this one must answer commands
            self._ensure_active(ctx, pod, w)
        pod = self._sync_spec_annotation(ctx, pod, w)
        decision = self._decide(ctx, pod, w)
        if decision is not None:
            pod = self._write_intent(ctx, pod, decision, w)
        elif ann.get(C.A_MODEL_VERSION) != self.cfg.model.version and self._desired(ctx, pod)[0] != pv.spec_resources(pod):
            pod = self._write_intent(ctx, pod, Decision("refit", self._sized(pod), None), w)
        self._actuate(ctx, pod, all_pods, w)
        self._watch_pod(ctx, pod, w)

    def _ensure_active(self, ctx: Ctx, pod: dict[str, Any], w: Work) -> None:
        if not self.kv.is_running(ctx.name, pv.uid(pod), self.cfg.sizing_kv_stale_s):
            w.later(2.0)
            return
        if self.messenger.set_active(pv.uid(pod), True, int(self.clock() * 1000)):
            self._patch_annotations(pod, {C.A_ACTIVE: "true"})
        else:
            w.later(2.0)

    def _rollout_slot(self, ctx: Ctx) -> tuple[bool, str]:
        crs = self.caches.all_crs()
        selector = ((self.caches.rollout or {}).get("spec") or {}).get("canarySelector")
        pending = 0
        if selector:
            for other in crs:
                if self.gate.selects(selector, other):
                    pods = [p for p in self.caches.cr_pods(pv.name(other)) if not pv.is_terminating(p)]
                    if any(pv.container(p).get("image") != self.image() for p in pods):
                        pending += 1
        return self.gate.request(ctx.name, max(1, len(crs)), self.caches.rollout, self.gate.selects(selector, ctx.cr), pending)

    def _expected_spec_json(self, ctx: Ctx, pod: dict[str, Any]) -> str:
        spec = dict(ctx.spec)
        if ctx.cls == C.CLASS_LISTENER:
            port = pv.annotations(pod).get(C.A_LISTEN_PORT)
            if port and port.isdigit():
                spec["url"] = with_port(spec["url"], int(port))
        return spec_json(spec)

    def _sync_spec_annotation(self, ctx: Ctx, pod: dict[str, Any], w: Work) -> dict[str, Any]:
        """Only `position` can differ here (the hash covers the rest): patch the annotation in place, the probe reads the spec once.
        The content and expected annotations (2.4.0) are patched the same way; the probe follows their files."""
        ann = pv.annotations(pod)
        want = {C.A_SPEC: self._expected_spec_json(ctx, pod), C.A_SPEC_GENERATION: str(ctx.cr["metadata"].get("generation", 1)),
                C.A_CONTENT: self._content_annotation(ctx, pod), C.A_EXPECTED: ctx.expected}
        if all(ann.get(k) == v for k, v in want.items()):
            return pod
        return self._patch_annotations(pod, want)

    def _patch_annotations(self, pod: dict[str, Any], values: dict[str, str | None]) -> dict[str, Any]:
        updated = self.kube.patch_pod(self.cfg.namespace, pv.name(pod), {"metadata": {"annotations": values}})
        self.metrics.inc("si_api_writes_total", resource="pods", verb="patch")
        self.caches.upsert_pod(updated)
        return updated

    # ------------------------------------------------------------------ replace
    def _start_replace(self, ctx: Ctx, old: dict[str, Any], all_pods: list[dict[str, Any]], cause: str, w: Work) -> None:
        if ctx.cls == C.CLASS_LISTENER:                         # break-before-make: the port is exclusive
            oann = pv.annotations(old)
            if oann.get(C.A_SIZED_BPS, "").isdigit():
                self.carry[ctx.name] = (int(oann[C.A_SIZED_BPS]) // 1_000_000, oann.get(C.A_SIZED_BASIS, "measured"),
                                        int(oann.get(C.A_LIMIT_FLOOR, "0") or 0), self.clock())
            if self._delete(ctx, old, w, f"replace ({cause})"):
                self.metrics.inc("si_pod_actions_total", action="replace")
                self.events.emit(ctx.cr, "Replaced", f"pod {pv.name(old)} deleted ({cause}); the new pod is created once it is gone")
            return
        self._create(ctx, old, False, all_pods, w, cause)

    # ------------------------------------------------------------------ two pods: make-before-break
    def _replacement(self, ctx: Ctx, live: list[dict[str, Any]], all_pods: list[dict[str, Any]], w: Work) -> None:
        image_ok = lambda p: pv.container(p).get("image") == ctx.image and pv.annotations(p).get(C.A_TEMPLATE_REV) == self.builder.templates.rev
        restart_ok = lambda p: not ctx.restart_at or pv.annotations(p).get(C.A_RESTART_HANDLED_AT) == ctx.restart_at
        fits = [p for p in live if pv.annotations(p).get(C.A_TEMPLATE_HASH) == ctx.hash and image_ok(p) and restart_ok(p)]
        if not fits:
            # the spec changed again mid-replacement: drop the newest inactive pod, the single-pod path deals with the rest
            victims = sorted((p for p in live if not pv.is_active(p)), key=pv.created_at, reverse=True) or sorted(live, key=pv.created_at, reverse=True)
            self._delete(ctx, victims[0], w, "superseded replacement")
            return
        # the pod that takes over: an inactive one that fits the target (a replacement in progress), else the newest fitting one
        inactive = sorted((p for p in fits if not pv.is_active(p)), key=pv.created_at)
        new = inactive[0] if inactive else sorted(fits, key=pv.created_at)[-1]
        olds = [p for p in live if p is not new]
        old = sorted(olds, key=lambda p: (not pv.is_active(p), pv.created_at(p)))[0]
        for extra in olds:
            if extra is not old:
                self._delete(ctx, extra, w, "extra pod")
        self.gate.granted.add(ctx.name)                          # a restarted leader re-registers the slot it finds in use
        self._promote(ctx, new, old, w)

    def _promote(self, ctx: Ctx, new: dict[str, Any], old: dict[str, Any], w: Work) -> None:
        now = self.clock()
        cr = ctx.name
        intent = pv.annotations(new).get(C.A_ACTIVE) == "true"          # durable: set before the verbs, so a crash resumes here
        old_dead = pv.is_terminal(old)
        if not intent:
            if not old_dead and not self.kv.is_running(cr, pv.uid(new), self.cfg.sizing_kv_stale_s):
                self._wait_for_new(ctx, new, w)
                return
            new = self._patch_annotations(new, {C.A_ACTIVE: "true"})
        epoch = int(now * 1000)
        if not self.messenger.set_active(pv.uid(new), True, epoch):
            w.say("replacement: could not reach NATS to activate the new pod; retrying")
            w.later(2.0)
            return
        if not old_dead and not self.messenger.set_active(pv.uid(old), False, epoch + 1):
            log("replace.old_not_told", level="warning", cr=cr, pod=pv.name(old))        # the delete below ends it anyway
        try:
            self._patch_annotations(old, {C.A_ACTIVE: "false"})
        except KubeError:
            pass
        self._delete(ctx, old, w, "replaced")
        self.metrics.inc("si_pod_actions_total", action="replace")
        self.events.emit(ctx.cr, "Replaced", f"{pv.name(new)} is active; {pv.name(old)} deleted")
        self.gate.release(cr)
        w.later(1.0)

    def _wait_for_new(self, ctx: Ctx, new: dict[str, Any], w: Work) -> None:
        now = self.clock()
        since = pv.running_since(new)
        limit = (since + self.cfg.replace_ready_timeout_s) if since else (pv.created_at(new) + self.cfg.replace_pending_timeout_s)
        w.say("replacement: waiting for the new pod to report running")
        if now < limit:
            w.later(min(limit - now, 2.0))
            return
        self.replace_backoff[ctx.name] = now + self.cfg.replace_backoff_s
        self._delete(ctx, new, w, "replacement did not become ready")
        w.say(f"replacement of {ctx.name} did not report running in time; kept the old pod")
        self.gate.release(ctx.name)
        self.metrics.inc("si_reconcile_errors_total", kind="replace_timeout")

    # ================================================================== sizing
    def _sized(self, pod: dict[str, Any]) -> int:
        text = pv.annotations(pod).get(C.A_SIZED_BPS, "")
        return int(text) // 1_000_000 if text.isdigit() else 0

    def _ps(self, pod: dict[str, Any]) -> PodSizeState | None:
        res = pv.spec_resources(pod)
        if res is None:
            return None
        ann = pv.annotations(pod)
        last = ann.get(C.A_LAST_RESIZE, "0:")
        at, _, reason = last.partition(":")
        pin_at, _, pin_mbps = ann.get(C.A_PIN, "0:0").partition(":")
        num = lambda s: float(s) if s.replace(".", "", 1).isdigit() else 0.0
        return PodSizeState(uid=pv.uid(pod), sized_mbps=self._sized(pod), limit=res.limit, started_at=pv.started_at(pod) or pv.created_at(pod),
                            last_grow_at=num(ann.get(C.A_LAST_GROW, "0")), last_shrink_at=num(ann.get(C.A_LAST_SHRINK, "0")),
                            last_resize_at=num(at), last_resize_reason=reason, pinned_until=num(pin_at), pinned_mbps=int(num(pin_mbps)))

    def _decide(self, ctx: Ctx, pod: dict[str, Any], w: Work) -> Decision | None:
        ps = self._ps(pod)
        if ps is None or not ps.sized_mbps:
            return None
        ann = pv.annotations(pod)
        restarts = pv.restart_count(pod)
        handled = int(ann.get(C.A_RESTARTS_HANDLED, "0") or 0)
        oom: Decision | None = None
        if restarts > handled:
            terminated = pv.last_terminated(pod)
            if pv.is_oom_exit(terminated):
                oom = self.sizer.decide_oom(ctx.name, ps, f"container restart {restarts} (exit {terminated.get('exitCode')})")
        elif self.sizer.oom_kill_increased(ctx.name):
            oom = self.sizer.decide_oom(ctx.name, ps, "oom_kill increased in the container cgroup")
        if oom is not None:
            self.sizer.ack_oom(ctx.name)
            self.metrics.inc("si_probe_oom_total")
            self.events.emit(ctx.cr, "OOM", f"probe {oom.note}; raising the memory limit")
            return oom
        if restarts > handled:
            self._patch_annotations(pod, {C.A_RESTARTS_HANDLED: str(restarts)})
        decision = self.sizer.decide(ctx.name, ps, self._sizing_spec(ctx), self.clock())
        wait = self.sizer.next_check_in(ctx.name, ps, self.clock())
        if wait is not None:
            w.later(wait)
        return decision

    def _write_intent(self, ctx: Ctx, pod: dict[str, Any], d: Decision, w: Work) -> dict[str, Any]:
        """Persist the decision on the pod BEFORE touching resources: desired = f(annotations), so a crash resumes the same resize."""
        now = self.clock()
        values: dict[str, str | None] = {C.A_SIZED_BPS: str(d.sized_mbps * 1_000_000), C.A_MODEL_VERSION: self.cfg.model.version}
        if d.pin is not None:
            values[C.A_PIN] = f"{int(d.pin[0])}:{d.pin[1]}"
        if d.reason != "pin":
            values[C.A_LAST_RESIZE] = f"{int(now)}:{d.reason}"
        if d.limit_floor is not None:
            values[C.A_LIMIT_FLOOR] = str(d.limit_floor)
        grew = d.reason in GROWS or (d.reason == "pin" and d.sized_mbps > self._sized(pod))
        if grew:
            values[C.A_LAST_GROW] = str(int(now))
        if d.reason == "shrink":
            values[C.A_LAST_SHRINK] = str(int(now))
        restarts = pv.restart_count(pod)
        if restarts > int(pv.annotations(pod).get(C.A_RESTARTS_HANDLED, "0") or 0):
            values[C.A_RESTARTS_HANDLED] = str(restarts)
        updated = self._patch_annotations(pod, values)
        if grew:
            self.sizer.reset_timers(ctx.name)
        kind = {"model-grow": "model", "safety-grow": "safety", "oom": "safety", "shrink": "shrink"}.get(d.reason)
        if kind:
            self.sizer.note_resize(ctx.name, kind, now)
        self.resize_started[pv.uid(pod)] = now
        self.metrics.inc("si_pod_resize_total", trigger=d.reason, direction="down" if d.reason == "shrink" else "up", result="decided")
        log("resize.decided", cr=ctx.name, trigger=d.reason, mbps=d.sized_mbps, note=d.note)
        if d.reason == "pin":
            w.say("flapping source, pinned at its highest bucket")
        return updated

    def _desired(self, ctx: Ctx, pod: dict[str, Any]) -> tuple[Resources, bool]:
        ann = pv.annotations(pod)
        sized = self._sized(pod) or 0
        floor = int(ann.get(C.A_LIMIT_FLOOR, "0") or 0)
        cap = self._cap((pod.get("spec") or {}).get("nodeName"))
        current = pv.spec_resources(pod)
        spec = self._sizing_spec(ctx)
        desired, capped = desired_resources(spec, sized, floor, self.cfg.model, cap_limit=cap)
        ws = self.sizer.working_set(ctx.name, self.clock())
        if current is not None and ws and desired.request < current.request:           # never request less than 1.1 x what the container really holds
            desired, capped = desired_resources(spec, sized, floor, self.cfg.model, min_request=int(math.ceil(self.cfg.sizing_shrink_request_floor * ws)), cap_limit=cap)
        return desired, capped

    # ------------------------------------------------------------------ actuation (design 4.4, 4.6, 4.7)
    def _actuate(self, ctx: Ctx, pod: dict[str, Any], all_pods: list[dict[str, Any]], w: Work) -> None:
        now = self.clock()
        uid = pv.uid(pod)
        current, applied = pv.spec_resources(pod), pv.applied_resources(pod)
        if current is None or not self._sized(pod):
            return
        desired, capped = self._desired(ctx, pod)
        state, message = pv.resize_state(pod)
        if capped:
            w.resized = (C.C_RESIZED, "False", "CapReached", f"MemoryCapReached: the model wants more than the {self.cfg.max_memory_limit // GIB} GiB / node cap; limit held at {desired.limit // MIB} MiB")
            self.events.emit(ctx.cr, "CapReached", w.resized[3])
            self.metrics.inc("si_resize_cap_reached_total")
            w.say("memory cap reached; consider ringBuffer: disk")
        if state == "deferred":
            self.deferred_since.setdefault(uid, now)
            w.resized = (C.C_RESIZED, "False", "Deferred", f"resize deferred: {message}"[:900])
            w.say(w.resized[3])
            self.events.emit(ctx.cr, "ResizeDeferred", w.resized[3])
            if self.cfg.relocate_enabled and now - self.deferred_since[uid] >= self.cfg.relocate_deferred_s:
                self._start_replace(ctx, pod, all_pods, "relocate", w)
                return
            w.later(30.0)
            return
        self.deferred_since.pop(uid, None)
        if state == "infeasible":
            w.resized = (C.C_RESIZED, "False", "Infeasible", f"resize infeasible: {message}"[:900])
            w.say(w.resized[3])
            self.events.emit(ctx.cr, "ResizeInfeasible", w.resized[3])
            self.infeasible_until[uid] = now + self.cfg.resize_infeasible_hold_s
            if applied is not None and current != applied:           # revert the request part, keep the (already applied) limit
                self._send_resize(ctx, pod, {"requests": {"cpu": fmt_cpu(applied.cpu_m), "memory": fmt_mem(applied.request)}}, "infeasible-revert", False, w)
            if self.cfg.relocate_enabled:
                self._start_replace(ctx, pod, all_pods, "relocate", w)
            w.later(self.cfg.resize_infeasible_hold_s)
            return
        if state == "error":
            count, at = self.resize_errors.get(uid, (0, 0.0))
            if now - at >= self.cfg.resize_error_retry_s and count < self.cfg.resize_error_max:
                self.resize_errors[uid] = (count + 1, now)
            w.resized = (C.C_RESIZED, "False", "Error", f"resize error: {message}"[:900])
            w.say(w.resized[3])
            w.later(self.cfg.resize_error_retry_s)
            return
        if applied is not None and current != applied:               # the kubelet has not finished: wait
            started = self.inprogress_since.setdefault(uid, now)
            shrinking_limit = current.limit < applied.limit
            if shrinking_limit and now - started >= self.cfg.resize_shrink_inprogress_s:
                self._restore_limit(ctx, pod, applied, w)
                return
            w.resized = (C.C_RESIZED, "False", "InProgress", "the kubelet is applying the resize")
            w.later(self.cfg.resize_settle_s)
            return
        self.inprogress_since.pop(uid, None)
        if current == desired:
            self.resize_errors.pop(uid, None)
            started = self.resize_started.pop(uid, None)
            if started is not None:
                self.metrics.observe("si_resize_latency_seconds", max(0.0, now - started), buckets=(1, 2, 5, 10, 30, 60, 120, 300))
                self.events.emit(ctx.cr, "Resized", f"{pv.annotations(pod).get(C.A_LAST_RESIZE, ':resize').split(':', 1)[1]}: {desired.cpu_m}m, request {desired.request // MIB} Mi, limit {desired.limit // MIB} Mi")
            held = self.shrink_hold.get(uid)
            if held and held[0] > now:
                w.resized = (C.C_RESIZED, "False", "Error", held[1])
            elif not capped:
                w.resized = (C.C_RESIZED, "True", "Applied", "")
            return
        if self.infeasible_until.get(uid, 0) > now:
            w.resized = (C.C_RESIZED, "False", "Infeasible", "a previous resize was infeasible; holding")
            w.later(self.infeasible_until[uid] - now)
            return
        if not self.cfg.resize_enabled or self.resize_unsupported:
            w.resized = (C.C_RESIZED, "False", "Unsupported", "in-place resize unavailable; replacing the pod")
            self._start_replace(ctx, pod, all_pods, "resize", w)
            return
        patch, step = self._next_patch(current, desired)
        reason = pv.annotations(pod).get(C.A_LAST_RESIZE, "0:refit").partition(":")[2] or "refit"
        urgent = reason in URGENT and now - float(pv.annotations(pod).get(C.A_LAST_RESIZE, "0:").partition(":")[0] or 0) < 600
        self._send_resize(ctx, pod, patch, reason, urgent, w)
        w.later(self.cfg.resize_settle_s)

    @staticmethod
    def _next_patch(current: Resources, desired: Resources) -> tuple[dict[str, Any], str]:
        """Grow: limit first, then requests. Shrink: requests first, then limit (a request may never exceed the limit)."""
        if desired.limit > current.limit:
            return {"limits": {"memory": fmt_mem(desired.limit)}}, "limit"
        if (desired.cpu_m, desired.request) != (current.cpu_m, current.request):
            return {"requests": {"cpu": fmt_cpu(desired.cpu_m), "memory": fmt_mem(desired.request)}}, "requests"
        return {"limits": {"memory": fmt_mem(desired.limit)}}, "limit-down"

    def _send_resize(self, ctx: Ctx, pod: dict[str, Any], resources: dict[str, Any], trigger: str, urgent: bool, w: Work) -> bool:
        lane = self.limiters["urgent"] if urgent else self.limiters["resize"]
        if not lane.try_acquire():
            if urgent and self.limiters["resize"].try_acquire():
                pass
            else:
                w.later(lane.wait_time())
                self.metrics.set("si_limiter_wait_seconds", lane.wait_time(), limiter="resize")
                return False
        body = {"spec": {"containers": [{"name": C.CONTAINER, "resources": resources}]}}
        direction = "down" if trigger in ("shrink", "infeasible-revert") else "up"
        try:
            updated = self.kube.resize_pod(self.cfg.namespace, pv.name(pod), body)
        except NotFound:
            self.resize_unsupported = True
            self.metrics.inc("si_pod_resize_total", trigger=trigger, direction=direction, result="unsupported")
            w.resized = (C.C_RESIZED, "False", "Unsupported", "the cluster has no pods/resize subresource")
            return False
        except Invalid as exc:
            self.metrics.inc("si_pod_resize_total", trigger=trigger, direction=direction, result="rejected")
            w.resized = (C.C_RESIZED, "False", "Infeasible", f"the API refused the resize: {exc}"[:900])
            self.infeasible_until[pv.uid(pod)] = self.clock() + self.cfg.resize_infeasible_hold_s
            return False
        self.metrics.inc("si_api_writes_total", resource="pods/resize", verb="patch")
        self.metrics.inc("si_pod_resize_total", trigger=trigger, direction=direction, result="ok")
        self.caches.upsert_pod(updated)
        log("resize.patched", cr=ctx.name, pod=pv.name(pod), trigger=trigger, resources=list(resources))
        return True

    def _restore_limit(self, ctx: Ctx, pod: dict[str, Any], applied: Resources, w: Work) -> None:
        """Shrink of the limit held `InProgress` for 5 min (usage above the new limit): put the old limit back, remember it, do not retry for 6 h."""
        now = self.clock()
        _, message = pv.resize_state(pod)
        self._send_resize(ctx, pod, {"limits": {"memory": fmt_mem(applied.limit)}}, "shrink", False, w)
        self._patch_annotations(pod, {C.A_LIMIT_FLOOR: str(applied.limit), C.A_LAST_SHRINK: str(int(now))})
        self.inprogress_since.pop(pv.uid(pod), None)
        self.shrink_hold[pv.uid(pod)] = (now + self.cfg.resize_shrink_error_hold_s,
                                         f"limit shrink reverted after {int(self.cfg.resize_shrink_inprogress_s)} s: {message or 'usage above the new limit'}"[:900])
        w.resized = (C.C_RESIZED, "False", "Error", f"limit shrink reverted after {int(self.cfg.resize_shrink_inprogress_s)} s: {message or 'usage above the new limit'}"[:900])
        w.say(w.resized[3])

    def _watch_pod(self, ctx: Ctx, pod: dict[str, Any], w: Work) -> None:
        """Pod-level observations for the status: schedulability, a Secret that never mounts."""
        message = pv.unschedulable_message(pod)
        if message:
            w.unschedulable = message
            self.events.emit(ctx.cr, "Unschedulable", message)
            w.say(message)
        elif (ctx.spec.get("link") or {}).get("passphraseSecretRef") and pv.phase(pod) == "Pending" and (pod.get("spec") or {}).get("nodeName") \
                and pv.waiting_reason(pod) == "ContainerCreating" and self.clock() - pv.created_at(pod) > 120:
            name = ctx.spec["link"]["passphraseSecretRef"]["name"]
            w.config = (C.C_CONFIG, "False", "SecretMissing", f"pod is ContainerCreating for over 120 s; check that Secret {name} exists")
            w.say(w.config[3])

    # ================================================================== status
    def _write_status(self, ctx: Ctx, pods: list[dict[str, Any]], w: Work) -> None:
        cr = self.caches.get_cr(ctx.name) or ctx.cr
        prev = cr.get("status") or {}
        new = self.build_status(ctx, pods, w, prev)
        patch = merge_diff(prev, new)
        if not patch:
            return
        if not self.limiters["status"].try_acquire():
            w.later(self.limiters["status"].wait_time())
            return
        try:
            self.kube.patch_livesource_status(self.cfg.namespace, ctx.name, patch)
        except NotFound:
            return
        self.metrics.inc("si_api_writes_total", resource="livesources/status", verb="patch")
        for field_name in patch:                                         # which field churns? (cluster test F-14); names only
            self.metrics.inc("si_status_patch_fields_total", field=field_name)
        log("status.patched", cr=ctx.name, fields=sorted(patch))
        merged = dict(prev)
        for k, v in patch.items():
            if v is None:
                merged.pop(k, None)
            elif isinstance(v, dict) and isinstance(merged.get(k), dict):
                inner = dict(merged[k])
                for ik, iv in v.items():
                    if iv is None:
                        inner.pop(ik, None)
                    else:
                        inner[ik] = iv
                merged[k] = inner
            else:
                merged[k] = v
        updated = dict(cr)
        updated["status"] = merged
        self.caches.upsert_cr(updated)                           # the watch event follows; avoids a second identical write meanwhile

    def build_status(self, ctx: Ctx, pods: list[dict[str, Any]], w: Work, prev: dict[str, Any]) -> dict[str, Any]:
        now = self.clock()
        live = [p for p in pods if not pv.is_terminating(p)]
        active = next((p for p in sorted(live, key=lambda p: (not pv.is_active(p), pv.created_at(p))) if not pv.is_terminal(p)), None)
        status: dict[str, Any] = {"observedGeneration": ctx.cr["metadata"].get("generation", 1)}
        if not ctx.enabled:
            status.update(phase="Disabled", reason="input disabled")
        elif ctx.cls is None:
            status.update(phase="Pending", reason=w.config[3])
        elif not ctx.want and active is None:
            status.update(phase="Disabled", reason=w.reason or "engine=legacy and no shadow: no probe pod")
        elif active is None:
            status.update(phase="Pending", reason=w.reason or "pod is being created")
        else:
            node = (active.get("spec") or {}).get("nodeName") or ""
            if w.unschedulable or pv.unschedulable_message(active):
                phase = "Unschedulable"
            elif pv.phase(active) == "Running" and pv.container_running(active):
                phase = "Running"
            elif pv.phase(active) == "Running":
                phase = "Restarting"
            else:
                phase = "Pending"
            reason = w.reason
            built_from = pv.annotations(active).get(C.A_TEMPLATE_HASH)
            if built_from and built_from != ctx.hash:          # the running probe still has the settings from before
                reason = f"{C.NOT_IN_EFFECT}: {reason or 'the probe is being replaced'}"
            status.update(phase=phase, reason=reason, podName=pv.name(active), probeClass=ctx.cls, image=pv.container(active).get("image", ""))
            if node:
                status["nodeName"] = node
            port = pv.annotations(active).get(C.A_LISTEN_PORT)
            if port and node:
                host = ((self.caches.node(node) or {}).get("status") or {}).get("addresses") or []
                ip = next((a["address"] for a in host if a.get("type") == "InternalIP"), (active.get("status") or {}).get("hostIP", ""))
                if ip:
                    status["listenAddress"] = f"{ip}:{port}"
            handled_at = pv.annotations(active).get(C.A_RESTART_HANDLED_AT)
            if handled_at:
                status["restartHandledAt"] = handled_at                    # the registry waits for its token here
            self._status_sizing(ctx, active, status, prev, now)
            restarts = pv.restart_count(active)
            term = pv.last_terminated(active)
            if restarts:
                status["restarts"] = {"count": restarts, "lastReason": f"{term.get('reason', 'Error')} (exit {term.get('exitCode', '?')})",
                                      "lastTime": term.get("finishedAt") or (prev.get("restarts") or {}).get("lastTime", pv.iso(now))}
        if "reason" in status and not status["reason"]:
            status["reason"] = ""
        status["conditions"] = conditions(prev.get("conditions"), self._conditions(ctx, active, w), now)
        for key in ("podName", "nodeName", "probeClass", "listenAddress", "image", "sizing", "measured", "restarts"):
            if key not in status and key in prev and active is None and key in ("sizing", "measured"):
                status[key] = prev[key]                       # keep the sizing memory (measured peak) while no pod exists
        return status

    def _status_sizing(self, ctx: Ctx, pod: dict[str, Any], status: dict[str, Any], prev: dict[str, Any], now: float) -> None:
        ann = pv.annotations(pod)
        current, applied = pv.spec_resources(pod), pv.applied_resources(pod)
        if current is None or not self._sized(pod):
            return
        desired, _ = self._desired(ctx, pod)
        at, _, reason = ann.get(C.A_LAST_RESIZE, ":").partition(":")
        sizing = {"bitrateBps": self._sized(pod) * 1_000_000, "basis": ann.get(C.A_SIZED_BASIS, "default"),
                  "cpu": f"{desired.cpu_m}m", "memoryRequest": f"{desired.request // MIB}Mi", "memoryLimit": f"{desired.limit // MIB}Mi",
                  "applied": bool(current == desired and (applied is None or applied == desired)), "modelVersion": ann.get(C.A_MODEL_VERSION, self.cfg.model.version)}
        if at.isdigit():
            sizing["lastResizeTime"], sizing["lastResizeReason"] = pv.iso(float(at)), reason
        status["sizing"] = sizing
        t = self.sizer.tracks.get(ctx.name)
        if t is not None and t.pod_uid == pv.uid(pod) and t.ewma:
            peak = self.sizer.peak_bps(ctx.name) or t.ewma
            measured = {"bitrateBps": int(t.ewma), "peakBitrateBps": int(peak), "workingSetBytes": int(self.sizer.working_set(ctx.name, now) or 0),
                        "observedTime": pv.iso(now)}
            status["measured"] = quantize_measured(prev.get("measured"), measured, self.cfg.model)
        elif prev.get("measured"):
            status["measured"] = prev["measured"]

    def _conditions(self, ctx: Ctx, pod: dict[str, Any] | None, w: Work) -> list[Cond]:
        items: list[Cond] = []
        if pod is None:
            items.append((C.C_SCHEDULED, "False", "NoPod", w.unschedulable or "no probe pod"))
        elif w.unschedulable or pv.unschedulable_message(pod):
            items.append((C.C_SCHEDULED, "False", "Unschedulable", w.unschedulable or pv.unschedulable_message(pod) or ""))
        elif (pod.get("spec") or {}).get("nodeName"):
            items.append((C.C_SCHEDULED, "True", "Scheduled", ""))
        else:
            items.append((C.C_SCHEDULED, "False", "Pending", "not scheduled yet"))
        items.append(w.resized or (C.C_RESIZED, "True", "Applied", ""))
        items.append(w.memory or self._memory_condition(ctx, pod))
        items.append(w.config)
        return items

    def _memory_condition(self, ctx: Ctx, pod: dict[str, Any] | None) -> Cond:
        if pod is None:
            return (C.C_MEMORY, "True", "Ok", "")
        at, _, reason = pv.annotations(pod).get(C.A_LAST_RESIZE, ":").partition(":")
        if reason == "oom" and at.isdigit() and self.clock() - float(at) < self.cfg.sizing_oom_condition_s:
            return (C.C_MEMORY, "False", "OOMRecent", "the container was OOM-killed; the limit was raised")
        res, ws = pv.spec_resources(pod), self.sizer.working_set(ctx.name, self.clock())
        if res and ws and ws >= self.cfg.sizing_safety_ratio * res.limit:
            return (C.C_MEMORY, "False", "Above80", f"working set {ws // MIB} MiB of {res.limit // MIB} MiB")
        return (C.C_MEMORY, "True", "Ok", "")

    # ================================================================== housekeeping
    def census(self) -> None:
        """Gauges for the whole fleet (called on the resync tick)."""
        counts: dict[tuple[str, str], int] = {}
        pending: dict[str, int] = {}
        unsched: dict[str, int] = {}
        for cr in self.caches.all_crs():
            status = cr.get("status") or {}
            phase, cls = status.get("phase", "Pending"), status.get("probeClass", "none")
            counts[(phase, cls)] = counts.get((phase, cls), 0) + 1
            if phase == "Pending":
                pending[cls] = pending.get(cls, 0) + 1
            if phase == "Unschedulable":
                key = unschedulable_class(status)
                unsched[key] = unsched.get(key, 0) + 1
        for name in ("si_sources", "si_sources_pending", "si_sources_unschedulable"):
            self.metrics.clear(name)
        self.metrics.set("si_rollout_in_flight", self.gate.in_flight())             # sources mid-replacement now / most at once since start / all sources (cycle 14 G7)
        self.metrics.set("si_rollout_in_flight_peak", max(self.gate.peak, self.gate.in_flight()))
        self.metrics.set("si_rollout_sources", sum(counts.values()))
        unsched.setdefault("none", 0)                                  # the series always exists, so an alert rule never sees "absent"
        for (phase, cls), n in counts.items():
            self.metrics.set("si_sources", n, phase=phase, **{"class": cls})
        for cls, n in pending.items():
            self.metrics.set("si_sources_pending", n, **{"class": cls})
        for reason, n in unsched.items():
            self.metrics.set("si_sources_unschedulable", n, reason=reason)
        blind = sum(1 for p in self.caches.all_pods() if pv.phase(p) == "Running" and self.sizer.blind((pv.labels(p).get(C.L_CR) or ""), self.clock()))
        self.metrics.set("si_sizer_blind", blind)
        self.metrics.clear("si_resize_pending")
        deferred = sum(1 for p in self.caches.all_pods() if pv.resize_state(p)[0] == "deferred")
        self.metrics.set("si_resize_pending", deferred, reason="Deferred")
        self.kv.prune(set(self.caches.cr_names()))
        live_uids = {pv.uid(p) for p in self.caches.all_pods()}
        for table in (self.infeasible_until, self.resize_errors, self.resize_started, self.inprogress_since, self.deferred_since):
            for uid in [u for u in table if u not in live_uids]:
                del table[uid]

    def rollout_status(self) -> dict[str, Any] | None:
        """ProbeRollout.status: updated = sources whose pods all run the target image."""
        if self.caches.rollout is None:
            return None
        image, total, updated, failed = self.image(), 0, 0, 0
        for cr in self.caches.all_crs():
            pods = [p for p in self.caches.cr_pods(pv.name(cr)) if not pv.is_terminating(p)]
            if not pods:
                continue
            total += 1
            if all(pv.container(p).get("image") == image for p in pods) and len(pods) == 1:
                updated += 1
            if any(pv.is_terminal(p) for p in pods):
                failed += 1
        phase = "Paused" if ((self.caches.rollout.get("spec") or {}).get("paused")) else "Complete" if updated == total else "Progressing"
        return {"phase": phase, "updated": updated, "total": total, "failed": failed}
