"""c14-guard: samples every 5 s, feeds thresholds.Guard, writes the verdict + a heartbeat into ConfigMap c14-guard, and runs teardown L1 on ABORT. In-cluster; nothing runs on
the workstation. The measurement helpers below are pure (tested); `run()` is the loop (cluster only).

Reads (all read-only): node samples from c14-nodeprobe over the bench NATS, the pod list of every namespace (ClusterRole `si-c14-guard-read`, proposed edit snippet 4), the apiserver
/metrics histograms (ClusterRole `si-c14-metrics-reader`), the shared NATS `/jsz` and the 13 real sources' KV entries (read-only), and PostgreSQL `pg_stat_activity` counts.
"""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any, Callable, Iterable, Mapping

from . import BENCH_NAMESPACES
from .thresholds import DEFAULT_RULES, Decision, Guard, at_baseline

HEARTBEAT_STALE_S = 90.0
MUTATING = ("POST", "PUT", "PATCH", "DELETE")


# ---------------------------------------------------------------------------------------------------------------------------- Prometheus text
_LINE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([^\s]+)')
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def parse_prom(text: str) -> list[tuple[str, dict[str, str], float]]:
    out = []
    for line in text.splitlines():
        if not line or line[0] == "#":
            continue
        m = _LINE.match(line)
        if not m:
            continue
        labels = dict(_LABEL.findall(m.group(2) or ""))
        try:
            out.append((m.group(1), labels, float(m.group(3))))
        except ValueError:
            pass
    return out


def histogram_buckets(samples: Iterable[tuple[str, dict[str, str], float]], name: str, keep: Callable[[dict[str, str]], bool]) -> dict[float, float]:
    """Cumulative bucket counts summed over every series whose labels pass `keep`: {le: count}."""
    buckets: dict[float, float] = {}
    for n, labels, value in samples:
        if n == name + "_bucket" and keep(labels):
            le = math.inf if labels.get("le") == "+Inf" else float(labels["le"])
            buckets[le] = buckets.get(le, 0.0) + value
    return buckets


def quantile_delta(prev: Mapping[float, float], cur: Mapping[float, float], q: float = 0.99) -> float | None:
    """The q quantile of the observations between two cumulative histograms (upper bound of the bucket that holds it); None when nothing was observed."""
    edges = sorted(cur)
    delta = {e: cur[e] - prev.get(e, 0.0) for e in edges}
    total = delta[edges[-1]] if edges else 0.0
    if total <= 0:
        return None
    target = q * total
    for e in edges:
        if delta[e] >= target:
            if math.isinf(e):
                finite = [x for x in edges if not math.isinf(x)]
                return finite[-1] if finite else None
            return e
    return None


def api_latency(prev_text: str, cur_text: str) -> dict[str, float]:
    """Mutating-verb p99 and LIST p99 (namespace scope) between two scrapes of the apiserver /metrics, plus the count of 429/5xx responses."""
    res: dict[str, float] = {}
    p, c = parse_prom(prev_text), parse_prom(cur_text)
    name = "apiserver_request_duration_seconds"
    q = quantile_delta(histogram_buckets(p, name, lambda l: l.get("verb") in MUTATING), histogram_buckets(c, name, lambda l: l.get("verb") in MUTATING))
    if q is not None:
        res["api_mutating_p99_s"] = q
    ql = quantile_delta(histogram_buckets(p, name, lambda l: l.get("verb") == "LIST" and l.get("scope") in ("namespace", "")),
                        histogram_buckets(c, name, lambda l: l.get("verb") == "LIST" and l.get("scope") in ("namespace", "")))
    if ql is not None:
        res["api_list_p99_s"] = ql

    def errors(samples: list) -> float:
        return sum(v for n, l, v in samples if n == "apiserver_request_total" and (l.get("code", "").startswith("5") or l.get("code") == "429"))
    res["api_errors_60s"] = max(0.0, errors(c) - errors(p))
    return res


# ---------------------------------------------------------------------------------------------------------------------------- real pods and sources
class RealPodWatcher:
    """Any pod outside the bench namespaces that restarted, was OOM-killed, evicted, or is Pending after the baseline counts as an incident."""

    def __init__(self, pending_grace_s: float = 60.0, clock: Callable[[], float] = time.time) -> None:
        self.baseline: dict[str, int] | None = None
        self.pending_since: dict[str, float] = {}
        self.pending_grace_s, self.clock = pending_grace_s, clock
        self.known_pending: set[str] = set()

    @staticmethod
    def _restarts(pod: Mapping[str, Any]) -> int:
        return sum(int(c.get("restartCount", 0)) for c in (pod.get("status") or {}).get("containerStatuses", []) or [])

    def observe(self, pods: Iterable[Mapping[str, Any]]) -> int:
        """-> number of incidents in this sample. The first call records the baseline (pods already Pending at baseline are not incidents)."""
        now = self.clock()
        real = [p for p in pods if (p.get("metadata") or {}).get("namespace") not in BENCH_NAMESPACES]
        if self.baseline is None:
            self.baseline = {self._key(p): self._restarts(p) for p in real}
            self.known_pending = {self._key(p) for p in real if (p.get("status") or {}).get("phase") == "Pending"}
            return 0
        incidents = 0
        for p in real:
            key, status = self._key(p), p.get("status") or {}
            if key in self.baseline and self._restarts(p) > self.baseline[key]:
                incidents += 1
                self.baseline[key] = self._restarts(p)
            elif key not in self.baseline:
                self.baseline[key] = self._restarts(p)
            for c in status.get("containerStatuses", []) or []:
                if ((c.get("lastState") or {}).get("terminated") or {}).get("reason") == "OOMKilled" and key in self.baseline and c.get("restartCount", 0) > 0:
                    pass                                    # counted through the restart delta above
            if status.get("reason") == "Evicted" or status.get("phase") == "Failed" and status.get("reason") == "Evicted":
                incidents += 1
            if status.get("phase") == "Pending" and key not in self.known_pending:
                since = self.pending_since.setdefault(key, now)
                if now - since > self.pending_grace_s:
                    incidents += 1
            else:
                self.pending_since.pop(key, None)
        return incidents

    @staticmethod
    def _key(pod: Mapping[str, Any]) -> str:
        m = pod.get("metadata") or {}
        return f"{m.get('namespace')}/{m.get('uid') or m.get('name')}"


def real_sources_bad(states: Mapping[str, Mapping[str, Any]], baseline_running: set[str], lag_p99_limit_ms: float = 50.0) -> int:
    """Count of real sources that left `running` (if they were running at baseline), have socket drops, or a receiver lag above the limit. `states` = {source: kv value}."""
    bad = 0
    for sid, value in states.items():
        metrics = value.get("metrics") or {}
        if sid in baseline_running and value.get("status") != "running":
            bad += 1
        elif (metrics.get("socket_drops") or 0) > 0 or (metrics.get("receiver_lag_ms") or 0) > lag_p99_limit_ms:
            bad += 1
    return bad


def count_nonterminal_pods(pods: Iterable[Mapping[str, Any]], node: str) -> int:
    return sum(1 for p in pods if (p.get("spec") or {}).get("nodeName") == node and (p.get("status") or {}).get("phase") not in ("Succeeded", "Failed"))


def shared_nats_growth(jsz: Mapping[str, Any], baseline_bytes: int | None) -> tuple[float, float]:
    """(growth over baseline in MiB, reserved storage in MiB) from the shared NATS /jsz."""
    used = int(jsz.get("store") or (jsz.get("storage") or 0) or 0)
    reserved = int(jsz.get("reserved_store") or jsz.get("reserved_storage") or 0)
    return (used - baseline_bytes) / 2**20 if baseline_bytes is not None else 0.0, reserved / 2**20


# ---------------------------------------------------------------------------------------------------------------------------- the verdict document
def verdict_document(decision: Decision, now: float, sample: Mapping[str, float]) -> dict[str, Any]:
    return {"state": decision.state, "reasons": decision.reasons, "holds": decision.holds, "heartbeat": now, "unmeasured": decision.unmeasured,
            "sample": {k: round(v, 3) if isinstance(v, float) else v for k, v in sample.items() if k in {r.metric for r in DEFAULT_RULES}}}


def heartbeat_stale(doc_or_cm: Mapping[str, Any], now: float, limit_s: float = HEARTBEAT_STALE_S) -> bool:
    """Used by the reaper: the guard's heartbeat (ConfigMap data.guard.heartbeat) is older than `limit_s`, or missing."""
    try:
        guard = json.loads((doc_or_cm.get("data") or {}).get("guard") or "{}")
        beat = float(guard["heartbeat"])
    except (KeyError, ValueError, TypeError):
        return True
    return now - beat > limit_s


class GuardLoop:
    """One tick = collect -> evaluate -> publish -> (on the first ABORT) L1. `collect()` and `publish()` are injected; the loop itself is tested with fakes."""

    def __init__(self, collect: Callable[[], dict[str, float]], publish: Callable[[dict[str, Any]], None], l1: Callable[[str], None], guard: Guard | None = None,
                 clock: Callable[[], float] = time.time, baseline: Mapping[str, float] | None = None, set_settled: Callable[[], None] = lambda: None) -> None:
        self.collect, self.publish, self.l1, self.clock = collect, publish, l1, clock
        self.guard = guard or Guard()
        self.baseline = dict(baseline or {})
        self.set_settled = set_settled
        self.l1_done = False
        self.settled = False

    def tick(self) -> Decision:
        sample = self.collect()
        decision = self.guard.evaluate(sample)
        if decision.state == "abort" and not self.l1_done:
            self.l1_done = True
            self.l1("; ".join(decision.reasons))
        if decision.state == "abort" and self.l1_done and not self.settled and self.baseline and at_baseline(sample, self.baseline, pods_extra=6):
            self.settled = True
            self.set_settled()
        self.publish(verdict_document(decision, self.clock(), sample))
        return decision


def run(interval_s: float = 5.0) -> int:                       # pragma: no cover (cluster only: wires the real collectors)
    """In-cluster loop. Environment: C14_NATS_URL (bench NATS), C14_NODE, C14_SHARED_NATS_URL / C14_SHARED_NATS_MON (read-only), C14_PG_URL (optional, read-only counts),
    C14_A5=1 (235-pod window), C14_DEADLINE (epoch seconds, the global deadline the reaper also reads)."""
    import asyncio
    import os
    import urllib.request

    import nats

    from .kubeapi import BenchGuardKube, KubeApi, KubeError
    from .teardown import GUARD_CM, Teardown
    api = KubeApi()
    kube = BenchGuardKube(api)
    node = os.environ.get("C14_NODE", "tsanalyzer")
    bench_ns = BENCH_NAMESPACES[0]
    a5 = os.environ.get("C14_A5") == "1"

    async def main() -> None:
        loop = asyncio.get_running_loop()
        nc = await nats.connect(os.environ["C14_NATS_URL"], connect_timeout=5, max_reconnect_attempts=-1, name="c14-guard")
        latest: dict[str, Any] = {"doc": None, "at": 0.0}

        async def on_node(msg: Any) -> None:
            latest["doc"], latest["at"] = json.loads(msg.data), time.time()
        await nc.subscribe("c14.node.sample", cb=on_node)
        shared = None
        if os.environ.get("C14_SHARED_NATS_URL"):
            shared = await nats.connect(os.environ["C14_SHARED_NATS_URL"], connect_timeout=5, max_reconnect_attempts=-1, name="c14-guard-ro")   # read-only use: KV get only
        watcher, state = RealPodWatcher(), {"apiserver": "", "prev_at": 0.0, "api": {}, "nats_base": None, "running0": None, "pg": 0}

        def kube_part() -> dict[str, float]:
            out: dict[str, float] = {}
            pods = api.get("/api/v1/pods").get("items", [])
            out["pods_nonterminal"] = count_nonterminal_pods(pods, node)
            out["real_pod_incidents"] = watcher.observe(pods)
            now = time.time()
            if now - state["prev_at"] >= 15:
                try:
                    text = api.request("GET", "/metrics", raw=True).decode()
                    if state["apiserver"]:
                        state["api"] = api_latency(state["apiserver"], text)
                    state["apiserver"], state["prev_at"] = text, now
                except KubeError:
                    pass
            out.update(state["api"])
            try:
                api.request("GET", "/readyz", raw=True)
                out["readyz_failures_30s"] = 0
            except KubeError:
                out["readyz_failures_30s"] = 2
            mon = os.environ.get("C14_SHARED_NATS_MON")
            if mon:
                try:
                    jsz = json.loads(urllib.request.urlopen(mon.rstrip("/") + "/jsz", timeout=5).read())
                    used = int(jsz.get("store", 0))
                    if state["nats_base"] is None:
                        state["nats_base"] = used
                    growth, reserved = shared_nats_growth({"store": used, "reserved_store": jsz.get("reserved_store", 0)}, state["nats_base"])
                    out["shared_nats_growth_mib"], out["shared_nats_reserved_mib"] = growth, reserved
                except Exception:                                  # noqa: BLE001
                    pass
            return out

        async def real_sources() -> float | None:
            if shared is None:
                return None
            js = shared.jetstream()
            states: dict[str, Any] = {}
            for bucket in ("SOURCE_STATE_SHADOW", "SOURCE_STATE"):
                try:
                    kv = await js.key_value(bucket)
                    for key in await kv.keys():
                        entry = await kv.get(key)
                        states[f"{bucket}/{key}"] = json.loads(entry.value)
                except Exception:                                  # noqa: BLE001
                    continue
            if state["running0"] is None:
                state["running0"] = {k for k, v in states.items() if v.get("status") == "running"}
            return float(real_sources_bad(states, state["running0"]))

        async def collect() -> dict[str, float]:
            sample: dict[str, float] = {}
            doc = latest["doc"]
            sample["nodeprobe_age_s"] = time.time() - latest["at"] if latest["at"] else 0.0
            if doc:
                sample.update({k: v for k, v in doc.items() if isinstance(v, (int, float)) and not isinstance(v, bool)})
            try:
                sample.update(await loop.run_in_executor(None, kube_part))
            except Exception:                                      # noqa: BLE001  (the API being slow is itself measured by the latency rules)
                sample["readyz_failures_30s"] = 2
            bad = await real_sources()
            if bad is not None:
                sample["real_sources_bad"] = bad
            return sample

        last_pub: dict[str, Any] = {"key": None}

        def publish(doc: dict[str, Any]) -> None:
            key = (doc.get("state"), tuple(doc.get("reasons") or ()))
            if key != last_pub["key"]:                    # a decision CHANGE goes to the collector (G12 counts aborts by cause from the JSONL)
                last_pub["key"] = key
                asyncio.run_coroutine_threadsafe(nc.publish("c14.guard.decision", json.dumps({"state": doc["state"], "reasons": doc.get("reasons"), "holds": doc.get("holds"),
                                                                                              "sample": doc.get("sample")}).encode()), loop)
            try:
                api.request("PATCH", api.ns_path("configmaps", bench_ns, GUARD_CM), {"data": {"guard": json.dumps(doc), "state": "run" if doc["state"] != "abort" else "aborted"}},
                            content_type="application/merge-patch+json")
            except KubeError:
                pass
        teardown = Teardown(kube, log=lambda *a, **k: print(json.dumps({"teardown": a, **k}), flush=True))
        holder: dict[str, dict[str, float]] = {"sample": {}}
        rules = DEFAULT_RULES
        test_pods = os.environ.get("C14_TEST_PODS_ABOVE")             # G1 self-test: the pod ABORT threshold is lowered to baseline + 3 (the gate script sets it)
        if test_pods:
            from dataclasses import replace
            rules = tuple(replace(r, hold=None, abort=float(test_pods)) if r.name == "pods" else r for r in rules)
        guard = GuardLoop(lambda: holder["sample"], publish, teardown.l1, Guard(rules, a5=a5 and not test_pods))
        while True:
            holder["sample"] = await collect()                      # async collection, then the (blocking: API calls on abort) tick on a thread
            await loop.run_in_executor(None, guard.tick)
            await asyncio.sleep(interval_s)
    asyncio.run(main())
    return 0
