"""Sizing triggers, hysteresis and cool-down (design 4.3 - 4.6, user decisions 5 and 14.1). Pure logic over an injected clock.

The operator keeps one `Track` per LiveSource in memory (fed by the KV watch every 2 s) and asks `decide` on every reconcile and whenever a
sample could change the answer. Everything that must survive an operator restart lives on the POD (annotations written by the reconciler:
sized bitrate, limit floor, last grow / shrink / resize, pin, restarts handled); the shrink window is deliberately in memory only, so a
restart starts the cool-down over (conservative: never an early shrink).

Triggers, in order:
  oom          container restart with exit 137 / reason OOMKilled, or `oom_kill` increment      -> limit = max(model, 1.5 x old), urgent
  safety-grow  working set >= 80 % of the limit for 2 samples, cooldown 60 s                      -> limit = max(model, ws / 0.6), urgent
  model-grow   EWMA > sized x 1.10 for 60 s, then 1 / 10 min and 3 / h                             -> bucket(peak EWMA)
  shrink       EWMA < 75 % of the bucket for the WHOLE shrink window (default 30 min), no grow of any kind in the quiet period, 1 per 6 h
               -> REQUESTS only unless `sizing_shrink_limits`; a dip shorter than the window never fires (the timer restarts)
"""
from __future__ import annotations

import math
import threading
import time
from functools import wraps
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .config import Config
from .model import bucket_mbps, resources_for

MBPS = 1_000_000


@dataclass(frozen=True)
class Observation:
    """One KV sample (SOURCE_STATE / SOURCE_STATE_SHADOW value), reduced to what sizing needs."""
    pod_uid: str
    status: str
    bitrate_bps: float | None
    working_set: int | None
    memory_max: int | None
    oom_kill: int | None
    published_at: float
    recording: bool = False
    shadow: bool = True

    @staticmethod
    def parse(bucket_is_shadow: bool, value: Mapping[str, Any]) -> "Observation":
        """Defensive: KV values written by other producers (the legacy bridge) may have other shapes; every field is type checked."""
        def mapping(x: Any) -> Mapping[str, Any]:
            return x if isinstance(x, Mapping) else {}

        def number(x: Any) -> float | None:
            return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None

        def integer(x: Any) -> int | None:
            return x if isinstance(x, int) and not isinstance(x, bool) else None
        metrics, cg = mapping(value.get("metrics")), mapping(value.get("cgroup"))
        current, inactive = integer(cg.get("memory_current")), integer(cg.get("inactive_file"))
        ws = max(0, current - (inactive or 0)) if current is not None else None
        return Observation(pod_uid=str(value.get("pod_uid", "")), status=str(value.get("status", "")), bitrate_bps=number(metrics.get("bitrate_bps")),
                           working_set=ws, memory_max=integer(cg.get("memory_max")), oom_kill=integer(cg.get("oom_kill")),
                           published_at=number(value.get("published_at")) or 0.0, recording=bool(value.get("recording")), shadow=bucket_is_shadow)


@dataclass
class PodSizeState:
    """What the reconciler read from the pod (annotations + spec) for one decision."""
    uid: str
    sized_mbps: int
    limit: int                      # spec.containers[0].resources.limits.memory
    started_at: float               # container / pod start
    last_grow_at: float = 0.0
    last_shrink_at: float = 0.0
    last_resize_at: float = 0.0
    last_resize_reason: str = ""
    pinned_until: float = 0.0
    pinned_mbps: int = 0


@dataclass(frozen=True)
class Decision:
    reason: str                     # model-grow | safety-grow | oom | shrink | pin
    sized_mbps: int
    limit_floor: int | None         # None = keep the annotated floor
    urgent: bool = False            # uses the reserved resize lane and bypasses the model rate limits
    note: str = ""
    pin: tuple[float, int] | None = None     # (until, mbps) to persist


@dataclass
class Track:
    pod_uid: str = ""
    ewma: float | None = None                              # slow (tau 60 s): shrink side and status.measured.bitrateBps
    fast: float | None = None                              # fast (tau 10 s): grow trigger and target, peak window
    last_update_at: float = 0.0
    last_sample_at: float = 0.0
    last_wall: float = 0.0
    status: str = ""
    recording: bool = False
    samples: deque = field(default_factory=deque)          # (t, ewma) within the peak window
    above_since: float | None = None
    below_since: float | None = None
    below_max: float = 0.0
    ws: int | None = None
    ws_fallback: tuple[float, int] | None = None           # (t, bytes) from metrics.k8s.io
    ws_hits: int = 0
    oom_kill: int | None = None
    oom_base: int | None = None
    measured_bucket: int | None = None
    last_direction: int = 0
    bucket_changes: deque = field(default_factory=deque)
    resizes: deque = field(default_factory=deque)          # (t, kind) kind in model|safety|shrink
    last_safety_at: float = 0.0
    shadow: bool = True


def _locked(fn):
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class Sizer:
    def __init__(self, cfg: Config, clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.clock = cfg, clock
        self.tracks: dict[str, Track] = {}
        self._lock = threading.RLock()                     # fed from the event loop, read by the reconcile threads

    # ------------------------------------------------------------------ feeding
    @_locked
    def forget(self, cr: str) -> None:
        self.tracks.pop(cr, None)

    @_locked
    def track(self, cr: str) -> Track:
        return self.tracks.setdefault(cr, Track())

    @_locked
    def observe(self, cr: str, obs: Observation, ps: PodSizeState | None = None, now: float | None = None) -> None:
        """Fold one sample in. A sample from another pod (an old pod in a make-before-break, a previous uid) is ignored when `ps` names the
        current pod; a new pod uid restarts the track (empty ring, new cgroup)."""
        now = self.clock() if now is None else now
        cfg = self.cfg
        if ps is not None and obs.pod_uid and obs.pod_uid != ps.uid:
            return
        t = self.track(cr)
        if t.pod_uid != obs.pod_uid:
            self.tracks[cr] = t = Track(pod_uid=obs.pod_uid, shadow=obs.shadow)
        t.status, t.recording, t.last_wall, t.last_sample_at = obs.status, obs.recording, now, now
        if obs.working_set is not None:
            t.ws = obs.working_set
        if obs.oom_kill is not None:
            if t.oom_base is None:
                t.oom_base = obs.oom_kill
            t.oom_kill = obs.oom_kill
        if obs.status != "running" or obs.bitrate_bps is None:
            return                                            # frozen: an outage must never look like a bitrate drop
        dt = max(0.0, now - t.last_update_at) if t.ewma is not None else 0.0
        if t.ewma is None:
            t.ewma = t.fast = obs.bitrate_bps
        else:
            t.ewma += (1.0 - math.exp(-dt / cfg.sizing_ewma_tau_s)) * (obs.bitrate_bps - t.ewma)
            t.fast += (1.0 - math.exp(-dt / cfg.sizing_grow_tau_s)) * (obs.bitrate_bps - t.fast)
        t.last_update_at = now
        t.samples.append((now, t.fast))
        while t.samples and t.samples[0][0] < now - cfg.sizing_peak_window_s:
            t.samples.popleft()
        self._bucket_flap(t, now)
        if ps is not None:
            self._windows(t, ps, now)
        limit = ps.limit if ps else (obs.memory_max or 0)
        if limit and t.ws is not None and t.ws >= cfg.sizing_safety_ratio * limit:
            t.ws_hits += 1
        else:
            t.ws_hits = 0

    @_locked
    def observe_metrics(self, cr: str, pod_uid: str, working_set: int, now: float | None = None) -> None:
        """Fallback working set from metrics.k8s.io (used only while the KV carries none)."""
        t = self.track(cr)
        if t.pod_uid and pod_uid and t.pod_uid != pod_uid:
            return
        t.ws_fallback = (self.clock() if now is None else now, working_set)

    def _bucket_flap(self, t: Track, now: float) -> None:
        current = bucket_mbps(t.fast or 0.0, self.cfg.model) if (t.fast or 0) > 0 else None
        if current is None:
            return
        if t.measured_bucket is not None and current != t.measured_bucket:
            direction = 1 if current > t.measured_bucket else -1
            if direction != t.last_direction:                       # a monotone ramp through five buckets is one move, not five
                t.bucket_changes.append(now)
            t.last_direction = direction
        t.measured_bucket = current
        while t.bucket_changes and t.bucket_changes[0] < now - 3600:
            t.bucket_changes.popleft()

    def _windows(self, t: Track, ps: PodSizeState, now: float) -> None:
        """Maintain the two timers. `below_since` is the cool-down: it restarts the moment the EWMA is back above the shrink line, and
        while a grow is recent (a grow resets the shrink timer)."""
        cfg = self.cfg
        sized_bps = ps.sized_mbps * MBPS
        t.above_since = (t.above_since if t.above_since is not None else now) if t.fast > sized_bps * cfg.sizing_grow_band else None
        level = max(t.fast, t.ewma)                          # a burst still running keeps the shrink timer from starting
        recent_grow = ps.last_grow_at and now - ps.last_grow_at < max(cfg.sizing_shrink_quiet_after_grow_s, cfg.sizing_shrink_after_s)
        if level < sized_bps * cfg.sizing_shrink_ratio and not recent_grow:
            if t.below_since is None:
                t.below_since, t.below_max = now, level
            else:
                t.below_max = max(t.below_max, level)
        else:
            t.below_since, t.below_max = None, 0.0

    @_locked
    def reset_timers(self, cr: str) -> None:
        """A grow was applied: the shrink timer starts over, the grow timer too."""
        t = self.tracks.get(cr)
        if t:
            t.below_since, t.below_max, t.above_since = None, 0.0, None

    @_locked
    def note_resize(self, cr: str, kind: str, now: float | None = None) -> None:
        self.track(cr).resizes.append((self.clock() if now is None else now, kind))

    # ------------------------------------------------------------------ views
    @_locked
    def peak_bps(self, cr: str, now: float | None = None) -> float | None:
        t = self.tracks.get(cr)
        if not t or not t.samples:
            return None
        return max(v for _, v in t.samples)

    @_locked
    def fresh(self, cr: str, now: float | None = None) -> bool:
        t = self.tracks.get(cr)
        now = self.clock() if now is None else now
        return bool(t and t.last_sample_at and now - t.last_sample_at <= self.cfg.sizing_kv_stale_s)

    @_locked
    def working_set(self, cr: str, now: float | None = None) -> int | None:
        t = self.tracks.get(cr)
        if not t:
            return None
        now = self.clock() if now is None else now
        if t.ws is not None and self.fresh(cr, now):
            return t.ws
        if t.ws_fallback and now - t.ws_fallback[0] <= 60:
            return t.ws_fallback[1]
        return None

    @_locked
    def blind(self, cr: str, now: float | None = None) -> bool:
        return self.working_set(cr, now) is None

    # ------------------------------------------------------------------ decisions
    @_locked
    def decide_oom(self, cr: str, ps: PodSizeState, why: str) -> Decision:
        """Raise the limit at once (the kubelet already restarted the container). The sized bucket also follows a higher measured peak."""
        cfg = self.cfg
        peak = self.peak_bps(cr)
        mbps = max(ps.sized_mbps, bucket_mbps(peak, cfg.model) if peak else 0)
        return Decision("oom", mbps, limit_floor=int(math.ceil(ps.limit * cfg.sizing_oom_limit_factor)), urgent=True, note=why)

    @_locked
    def oom_kill_increased(self, cr: str) -> bool:
        t = self.tracks.get(cr)
        return bool(t and t.oom_kill is not None and t.oom_base is not None and t.oom_kill > t.oom_base)

    @_locked
    def ack_oom(self, cr: str) -> None:
        t = self.tracks.get(cr)
        if t and t.oom_kill is not None:
            t.oom_base = t.oom_kill

    @_locked
    def decide(self, cr: str, ps: PodSizeState, spec: Mapping[str, Any], now: float | None = None) -> Decision | None:
        now = self.clock() if now is None else now
        cfg = self.cfg
        t = self.tracks.get(cr)
        if t is None or t.pod_uid != ps.uid:
            return None
        # --- safety: needs a working set (KV, or metrics.k8s.io), bypasses the age and rate rules, has its own cooldown
        ws = self.working_set(cr, now)
        if ws is not None and ws >= cfg.sizing_safety_ratio * ps.limit and (t.ws_hits >= cfg.sizing_safety_samples or t.ws_fallback):
            if now - max(t.last_safety_at, ps.last_resize_at if ps.last_resize_reason == "safety-grow" else 0.0) >= cfg.sizing_safety_cooldown_s:
                peak = self.peak_bps(cr, now)
                mbps = max(ps.sized_mbps, bucket_mbps(peak, cfg.model) if peak else 0)
                limit = max(resources_for(spec, mbps, cfg.model).limit, int(math.ceil(ws / cfg.sizing_safety_headroom)))
                if limit > ps.limit:
                    return Decision("safety-grow", mbps, limit_floor=limit, urgent=True, note=f"working set {ws >> 20} MiB >= 80% of the limit")
        # --- model triggers: only on fresh KV from a running source, a pod whose ring is full
        if not self.fresh(cr, now) or t.status != "running" or t.ewma is None:
            return None
        if now - ps.started_at < cfg.sizing_min_pod_age_s:
            return None
        pinned = ps.pinned_until > now
        peak = self.peak_bps(cr, now) or t.fast
        if len(t.bucket_changes) > cfg.sizing_flap_changes and not pinned:
            top = max(ps.sized_mbps, bucket_mbps(peak, cfg.model))
            return Decision("pin", top, None, note="flapping, pinned", pin=(now + cfg.sizing_flap_pin_s, top))
        if t.above_since is not None and now - t.above_since >= cfg.sizing_grow_hold_s:
            target = bucket_mbps(peak, cfg.model)
            if pinned:
                target = max(target, ps.pinned_mbps)
            if target > ps.sized_mbps and self._model_allowed(t, ps, now):
                return Decision("model-grow", target, None, note=f"rate {t.fast / MBPS:.1f} Mb/s above {ps.sized_mbps} Mb/s x {cfg.sizing_grow_band}")
        if cfg.sizing_shrink_enabled and not pinned and t.below_since is not None and now - t.below_since >= cfg.sizing_shrink_after_s:
            target = bucket_mbps(peak, cfg.model)                  # peak of the fast rate over the last 10 min: the decay out of the old level is outside it
            if target < ps.sized_mbps and now - ps.last_shrink_at >= cfg.sizing_shrink_min_interval_s \
                    and now - ps.last_grow_at >= max(cfg.sizing_shrink_quiet_after_grow_s, cfg.sizing_shrink_after_s):
                floor = None
                if cfg.sizing_shrink_limits:
                    floor = max(resources_for(spec, target, cfg.model).limit, int(math.ceil((ws or 0) / cfg.sizing_shrink_limit_ws_ratio)))
                else:
                    floor = ps.limit
                return Decision("shrink", target, floor, note=f"below {int(cfg.sizing_shrink_ratio * 100)}% of {ps.sized_mbps} Mb/s for {int((now - t.below_since) // 60)} min")
        return None

    def _model_allowed(self, t: Track, ps: PodSizeState, now: float) -> bool:
        cfg = self.cfg
        if ps.last_resize_at and now - ps.last_resize_at < cfg.sizing_model_min_interval_s:
            return False
        recent = [1 for at, kind in t.resizes if kind == "model" and now - at < 3600]
        return len(recent) < cfg.sizing_model_per_hour

    @_locked
    def next_check_in(self, cr: str, ps: PodSizeState, now: float | None = None) -> float | None:
        """Seconds until a timer could fire (so the reconciler re-queues the CR instead of polling): the grow hold, the shrink window, the pod age."""
        now = self.clock() if now is None else now
        cfg = self.cfg
        t = self.tracks.get(cr)
        if t is None or t.pod_uid != ps.uid:
            return None
        waits = []
        if now - ps.started_at < cfg.sizing_min_pod_age_s:
            waits.append(cfg.sizing_min_pod_age_s - (now - ps.started_at))
        if t.above_since is not None:
            waits.append(max(0.0, cfg.sizing_grow_hold_s - (now - t.above_since)))
        if t.below_since is not None:
            waits.append(max(0.0, cfg.sizing_shrink_after_s - (now - t.below_since)))
        return min(waits) + 0.5 if waits else None
