"""KV state -> KvCache + Sizer (design 3, 4.3): one call per SOURCE_STATE / SOURCE_STATE_SHADOW update. Enqueues a CR only when the sample could
change a decision: a trigger fires, the pod just became `running` (make-before-break waits for it), or the cgroup shows an OOM kill."""
from __future__ import annotations

from typing import Any, Callable

from . import consts as C
from . import podview as pv
from .caches import Caches
from .kvcache import KvCache
from .metrics import Metrics
from .sizer import Observation, PodSizeState, Sizer


class KvIngest:
    def __init__(self, caches: Caches, kv: KvCache, sizer: Sizer, ps_of: Callable[[dict[str, Any]], PodSizeState | None],
                 enqueue: Callable[[str], None], spec_of: Callable[[str], dict[str, Any] | None], metrics: Metrics) -> None:
        self.caches, self.kv, self.sizer, self.ps_of, self.enqueue, self.spec_of, self.metrics = caches, kv, sizer, ps_of, enqueue, spec_of, metrics

    def on_entry(self, shadow_bucket: bool, cr: str, value: dict[str, Any] | None) -> None:
        if value is not None and not isinstance(value, dict):
            return                                              # bridge-fed or foreign entries of another shape
        if value is None:                                       # KV delete / purge / max-age expiry
            self.kv.delete(cr)
            return
        before = {u: e["status"] for u, e in self.kv.by_cr.get(cr, {}).items()}
        uid = self.kv.put(shadow_bucket, cr, value)
        if not uid:
            return
        pod = next((p for p in self.caches.cr_pods(cr) if pv.uid(p) == uid), None)
        if pod is None:
            return                                              # a stale pod or one the cache does not know yet
        ps = self.ps_of(pod) if pv.is_active(pod) else None
        obs = Observation.parse(shadow_bucket, value)
        self.sizer.observe(cr, obs, ps)
        self.metrics.inc("si_kv_samples_total")
        wake = before.get(uid) != obs.status and obs.status == "running"
        if ps is not None:
            spec = self.spec_of(cr)
            wake = wake or self.sizer.oom_kill_increased(cr) or (spec is not None and self.sizer.decide(cr, ps, spec) is not None)
        if wake:
            self.enqueue(cr)
