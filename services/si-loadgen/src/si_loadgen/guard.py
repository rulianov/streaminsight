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

    def __init__(self, pending_grace_s: float = 60.0, clock: Callable[[], float] = time.time, ignore_namespaces: Iterable[str] = ()) -> None:
        self.ignore_namespaces = frozenset(n for n in ignore_namespaces if n)       # explicit exclusions (config), e.g. another team's namespace that is being redeployed; every other non-bench namespace still counts
        self.baseline: dict[str, int] | None = None
        self.pending_since: dict[str, float] = {}
        self.pending_grace_s, self.clock = pending_grace_s, clock
        self.known_pending: set[str] = set()
        self.last_incidents: list[str] = []                 # "namespace/name (reason)" of every pod counted in the last observe(), so an abort can be traced to a pod
        self.known_evicted: set[str] = set()                # Evicted pods already there at G0 stay in the API for days: not an incident of this run

    @staticmethod
    def _restarts(pod: Mapping[str, Any]) -> int:
        return sum(int(c.get("restartCount", 0)) for c in (pod.get("status") or {}).get("containerStatuses", []) or [])

    def observe(self, pods: Iterable[Mapping[str, Any]]) -> int:
        """-> number of incidents in this sample. The first call records the baseline (pods already Pending at baseline are not incidents)."""
        now = self.clock()
        real = [p for p in pods if (p.get("metadata") or {}).get("namespace") not in BENCH_NAMESPACES and (p.get("metadata") or {}).get("namespace") not in self.ignore_namespaces]
        if self.baseline is None:
            self.baseline = {self._key(p): self._restarts(p) for p in real}
            self.known_pending = {self._key(p) for p in real if (p.get("status") or {}).get("phase") == "Pending"}
            self.known_evicted = {self._key(p) for p in real if (p.get("status") or {}).get("reason") == "Evicted"}
            return 0
        incidents = 0
        self.last_incidents = []
        for p in real:
            key, status = self._key(p), p.get("status") or {}
            label = f"{(p.get('metadata') or {}).get('namespace')}/{(p.get('metadata') or {}).get('name')}"
            if key in self.baseline and self._restarts(p) > self.baseline[key]:
                incidents += 1
                self.last_incidents.append(f"{label} (restart {self.baseline[key]} -> {self._restarts(p)})")
                self.baseline[key] = self._restarts(p)
            elif key not in self.baseline:
                self.baseline[key] = self._restarts(p)
            for c in status.get("containerStatuses", []) or []:
                if ((c.get("lastState") or {}).get("terminated") or {}).get("reason") == "OOMKilled" and key in self.baseline and c.get("restartCount", 0) > 0:
                    pass                                    # counted through the restart delta above
            if status.get("reason") == "Evicted" and key not in self.known_evicted:
                incidents += 1
                self.last_incidents.append(f"{label} (Evicted)")
            if status.get("phase") == "Pending" and key not in self.known_pending:
                since = self.pending_since.setdefault(key, now)
                if now - since > self.pending_grace_s:
                    incidents += 1
                    self.last_incidents.append(f"{label} (Pending {int(now - since)} s)")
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


class RealSourceWatcher:
    """`real_sources_bad` with the socket drops BASELINED at the first observation of each source (a real source that already had drops at G0 is not an incident; only new drops
    count) and the legacy-core `/api/status` rule (a stream that was live (`running`) and is not any more counts). `observe` returns the number of bad sources in this sample."""

    def __init__(self, lag_p99_limit_ms: float = 50.0) -> None:
        self.lag_limit = lag_p99_limit_ms
        self.running0: set[str] | None = None
        self.drops0: dict[str, float] = {}
        self.legacy_live: set[str] | None = None

    def observe(self, states: Mapping[str, Mapping[str, Any]], legacy: Mapping[str, Any] | None = None) -> int:
        if self.running0 is None and states:                     # the baseline comes only from a NON-empty read (an empty one is a failed/blank read, not a baseline)
            self.running0 = {k for k, v in states.items() if v.get("status") == "running"}
        running0 = self.running0 or set()
        bad = 0
        for sid, value in states.items():
            metrics = value.get("metrics") or {}
            drops = float(metrics.get("socket_drops") or 0)
            base = self.drops0.setdefault(sid, drops)
            if sid in running0 and value.get("status") != "running":
                bad += 1
            elif drops - base > 0 or (metrics.get("receiver_lag_ms") or 0) > self.lag_limit:
                bad += 1
        if legacy is not None:
            bad += self.legacy(legacy)
        return bad

    def legacy(self, status_doc: Mapping[str, Any]) -> int:
        """-> streams that went from live to non-live since the first successful read of legacy-core `/api/status` ({"streams": [{"id", "status": "running"|...}]})."""
        live = {}
        for item in status_doc.get("streams") or []:
            key = str(item.get("id") or item.get("name") or "")
            if key:
                live[key] = item.get("status") == "running"
        if self.legacy_live is None:
            if live:                                              # no baseline from an empty document
                self.legacy_live = {k for k, v in live.items() if v}
            return 0
        return sum(1 for k in self.legacy_live if k in live and not live[k])


def count_nonterminal_pods(pods: Iterable[Mapping[str, Any]], node: str) -> int:
    return sum(1 for p in pods if (p.get("spec") or {}).get("nodeName") == node and (p.get("status") or {}).get("phase") not in ("Succeeded", "Failed"))


def shared_nats_growth(jsz: Mapping[str, Any], baseline_bytes: int | None) -> tuple[float, float]:
    """(growth over baseline in MiB, reserved storage in MiB) from the shared NATS /jsz."""
    used = int(jsz.get("store") or (jsz.get("storage") or 0) or 0)
    reserved = int(jsz.get("reserved_store") or jsz.get("reserved_storage") or 0)
    return (used - baseline_bytes) / 2**20 if baseline_bytes is not None else 0.0, reserved / 2**20


# ---------------------------------------------------------------------------------------------------------------------------- D2 producers
def nodeprobe_age(now: float, last_at: float, started_at: float) -> float:
    """Seconds since the last node sample; measured from the guard's own start while none has ever arrived, so a probe that never reports is 'blind' after 20 s / 60 s."""
    return now - (last_at if last_at else started_at)


def bench_nats_pct(jsz: Mapping[str, Any], limit_bytes: float) -> float | None:
    """Bench NATS JetStream bytes stored as a percent of its emptyDir limit (`/jsz` of the bench NATS; None when the document has no store figure)."""
    used = jsz.get("store")
    if used is None:
        used = jsz.get("storage")
    if used is None or limit_bytes <= 0:
        return None
    return 100.0 * float(used) / limit_bytes


def parse_size_bytes(text: str) -> float:
    """'4Gi' / '512Mi' / '1073741824' -> bytes (the chart's nats.jetstreamSize)."""
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}
    text = text.strip()
    for u in sorted(units, key=len, reverse=True):
        if text.endswith(u):
            return float(text[:-len(u)]) * units[u]
    return float(text)


def pg_backends_from_metrics(text: str) -> float | None:
    """Sum of `cnpg_backends_total` (client backends per database and user) from the instance manager's :9187/metrics (no credentials). None when the family is absent."""
    values = [v for n, _, v in parse_prom(text) if n == "cnpg_backends_total"]
    return sum(values) if values else None


def cnpg_primary_ip(pods: Iterable[Mapping[str, Any]], namespace: str, cluster: str) -> str | None:
    """The CURRENT primary of the CNPG cluster from the pod list (label `cnpg.io/instanceRole=primary`, never a hard-coded `<cluster>-1`)."""
    for p in pods:
        meta = p.get("metadata") or {}
        labels = meta.get("labels") or {}
        if meta.get("namespace") == namespace and labels.get("cnpg.io/cluster") == cluster and labels.get("cnpg.io/instanceRole") == "primary" \
                and (p.get("status") or {}).get("phase") == "Running":
            return (p.get("status") or {}).get("podIP") or None
    return None


def pg_backends_from_url(url: str) -> float | None:                  # pragma: no cover (needs PostgreSQL)
    """Read-only count of client backends over a monitoring role (C14_PG_URL: a role that can read pg_stat_activity: pg_monitor), a single short connection per call."""
    import psycopg
    with psycopg.connect(url, autocommit=True, connect_timeout=5, options="-c default_transaction_read_only=on -c statement_timeout=3000", application_name="c14-guard-ro") as conn:
        row = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()").fetchone()
    return float(row[0]) if row else None


class UdpErrorMonitor:
    """`udp_errors_over_baseline`: node UDP errors (RcvbufErrors + InErrors, nodeprobe, cumulative) minus TWICE the drops of the BENCH's own sockets (one drop is charged to both counters) (nodeprobe `udp_bench_drops_total`),
    over a 60 s window, minus what the same window held at G0. The G0 figure is `baseline_per_60s` (env C14_UDP_BASELINE_PER_60S from the G0 record) or, when none is given, the
    worst 60 s window seen during the first `learn_s` seconds after the guard started (the node is quiet then). While learning the metric is 0.0 (measured, not over).
    Returns None until the first node sample arrives (unmeasured: the guard holds, fail closed)."""

    def __init__(self, window_s: float = 60.0, learn_s: float = 300.0, baseline_per_60s: float | None = None) -> None:
        self.window_s, self.learn_s = window_s, learn_s
        self.baseline = baseline_per_60s
        self.hist: list[tuple[float, float]] = []
        self.t0: float | None = None
        self.worst = 0.0
        self._bench_max, self._absorbed, self._grace_until = 0.0, 0.0, -1.0
        self._last_total: float | None = None

    BENCH_CLOSE_GRACE_S = 10.0

    def observe(self, now: float, sample: Mapping[str, Any]) -> float | None:
        if "udp_rcvbuf_errors" not in sample and "udp_in_errors" not in sample:
            return None
        # The kernel charges ONE receive-buffer drop to BOTH RcvbufErrors and InErrors (and once to the socket's own `drops` column), so each bench drop is subtracted TWICE.
        node = float(sample.get("udp_rcvbuf_errors", 0)) + float(sample.get("udp_in_errors", 0))
        bench = float(sample.get("udp_bench_drops_total", 0))
        if not (math.isfinite(node) and math.isfinite(bench)):
            return None
        if bench < self._bench_max:                       # EDGE: the bench total FELL (a bench socket closed): its drops left the sum and its last drops (< 5 s) never reached it. Arm the grace once
            self._grace_until = now + self.BENCH_CLOSE_GRACE_S      # and absorb the node counter's rise for it; the ratchet follows the new total, so later bench or foreign drops are visible
        self._bench_max = bench
        total = node - 2.0 * self._bench_max - self._absorbed
        if self._last_total is not None and total > self._last_total and now <= self._grace_until:
            self._absorbed += total - self._last_total
            total = self._last_total
        self._last_total = total
        if self.t0 is None:
            self.t0 = now
        self.hist.append((now, total))
        while len(self.hist) > 1 and now - self.hist[1][0] >= self.window_s:
            self.hist.pop(0)
        delta = max(0.0, total - self.hist[0][1])
        if self.baseline is not None:
            return max(0.0, delta - self.baseline)
        if now - self.t0 < self.learn_s:
            self.worst = max(self.worst, delta)
            return 0.0
        return max(0.0, delta - self.worst)


# ---------------------------------------------------------------------------------------------------------------------------- the verdict document
def verdict_document(decision: Decision, now: float, sample: Mapping[str, float], l1_error: str = "") -> dict[str, Any]:
    doc = {"state": decision.state, "reasons": decision.reasons, "holds": decision.holds, "heartbeat": now, "unmeasured": decision.unmeasured,
           "sample": {k: round(v, 3) if isinstance(v, float) else v for k, v in sample.items() if k in {r.metric for r in DEFAULT_RULES}}}
    if l1_error:
        doc["l1_error"] = l1_error
    return doc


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
        self.l1_error = ""
        self.l1_attempts = 0
        self.settled = False
        self._new_stage = False
        self.stage_active = False

    def stage_started(self) -> None:
        """Called (from any thread) when the driver announces `stage.start`: the HOLD budget and the source-episode count are per stage; applied at the start of the next tick."""
        self._new_stage = True
        self.stage_active = True

    def stage_ended(self) -> None:
        self.stage_active = False

    def tick(self) -> Decision:
        if self._new_stage:
            self._new_stage = False
            self.guard.stage_start()
        elif not self.stage_active and self.guard.holds:
            self.guard.stage_start()                                 # idle: the per-stage HOLD budget must not add up between stages (it aborted an idle bench after C1)
        sample = self.collect()
        decision = self.guard.evaluate(sample)
        if decision.state == "abort" and not self.l1_done:
            self.l1_attempts += 1
            try:
                self.l1("; ".join(decision.reasons))
                self.l1_done, self.l1_error = True, ""               # done only after L1 SUCCEEDED; a failed L1 is retried on the next tick (every 5 s) and shown in the verdict
            except Exception as exc:                                  # noqa: BLE001
                self.l1_error = f"{type(exc).__name__}: {str(exc)[:200]} (attempt {self.l1_attempts})"
        if decision.state == "abort" and self.l1_done and not self.settled and self.baseline and at_baseline(sample, self.baseline, pods_extra=6):
            self.settled = True
            self.set_settled()
        self.publish(verdict_document(decision, self.clock(), sample, self.l1_error))
        return decision


def run(interval_s: float = 5.0) -> int:                       # pragma: no cover (cluster only: wires the real collectors)
    """In-cluster loop. Environment: C14_NATS_URL (bench NATS), C14_NATS_MON (bench NATS monitoring, default http://c14-nats.<bench>.svc:8222) and C14_NATS_STORE_BYTES (its emptyDir
    limit, default 4Gi), C14_NODE, C14_SHARED_NATS_URL / C14_SHARED_NATS_MON (read-only), PostgreSQL backends: C14_PG_URL (optional, a pg_monitor role, read-only session) else the
    `cnpg_backends_total` of the CURRENT CNPG primary (pod list, :9187, no credentials; C14_PG_NS / C14_PG_CLUSTER), legacy-core `/api/status` through the apiserver service proxy
    (C14_LEGACY_STATUS_PATH), C14_UDP_BASELINE_PER_60S (G0 UDP error window), C14_A5=1 (235-pod window), C14_DEADLINE (epoch seconds, the global deadline the reaper also reads).
    A CRITICAL measure that cannot be produced is simply absent from the sample: the guard HOLDs on it after 30 s (thresholds.Guard, fail closed)."""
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

        async def on_driver(msg: Any) -> None:                     # the HOLD budget and the real-source episode count are per STAGE
            try:
                event = json.loads(msg.data).get("event")
                if event == "stage.start":
                    guard.stage_started()
                elif event == "stage.end":
                    guard.stage_ended()
            except (ValueError, NameError):                        # NameError: a stage.start before the loop object exists (start-up)
                pass
        await nc.subscribe("c14.driver.event", cb=on_driver)
        shared = None
        if os.environ.get("C14_SHARED_NATS_URL"):
            shared = await nats.connect(os.environ["C14_SHARED_NATS_URL"], connect_timeout=5, max_reconnect_attempts=-1, name="c14-guard-ro")   # read-only use: KV get only
        started = time.time()
        ignore_ns = [n.strip() for n in os.environ.get("C14_GUARD_IGNORE_NAMESPACES", "").split(",") if n.strip()]      # chart guard.ignoreNamespaces
        if ignore_ns:
            print(json.dumps({"event": "guard.ignore_namespaces", "namespaces": ignore_ns}), flush=True)
        watcher, sources = RealPodWatcher(ignore_namespaces=ignore_ns), RealSourceWatcher()
        state = {"apiserver": "", "prev_at": 0.0, "api": {}, "nats_base": None, "legacy": None, "legacy_at": 0.0}
        udp = UdpErrorMonitor(baseline_per_60s=float(os.environ["C14_UDP_BASELINE_PER_60S"]) if os.environ.get("C14_UDP_BASELINE_PER_60S") else None)
        bench_mon = os.environ.get("C14_NATS_MON") or f"http://c14-nats.{bench_ns}.svc:8222"
        bench_limit = parse_size_bytes(os.environ.get("C14_NATS_STORE_BYTES", "4Gi"))
        pg_ns, pg_cluster, pg_url = os.environ.get("C14_PG_NS", "streaminsight-data"), os.environ.get("C14_PG_CLUSTER", "si-pg"), os.environ.get("C14_PG_URL")
        legacy_path = os.environ.get("C14_LEGACY_STATUS_PATH", "/api/v1/namespaces/streaminsight-ingest/services/legacy-core:80/proxy/api/status")

        def kube_part() -> dict[str, float]:
            out: dict[str, float] = {}
            pods = api.get("/api/v1/pods").get("items", [])
            out["pods_nonterminal"] = count_nonterminal_pods(pods, node)
            out["real_pod_incidents"] = watcher.observe(pods)
            if watcher.last_incidents:
                print(json.dumps({"event": "guard.real_pod_incident", "pods": watcher.last_incidents}), flush=True)      # names the pod(s) behind real_pod_incidents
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
            try:                                                  # bench NATS store against its emptyDir (HOLD 75 %, ABORT 90 %)
                pct = bench_nats_pct(json.loads(urllib.request.urlopen(bench_mon.rstrip("/") + "/jsz", timeout=5).read()), bench_limit)
                if pct is not None:
                    out["bench_nats_pct"] = pct
            except Exception:                                  # noqa: BLE001  (absent = unmeasured = HOLD after the grace period)
                pass
            try:                                                  # PostgreSQL client backends: read-only, the bench's own monitoring path
                backends = pg_backends_from_url(pg_url) if pg_url else None
                if backends is None and not pg_url:
                    ip = cnpg_primary_ip(pods, pg_ns, pg_cluster)
                    if ip:
                        backends = pg_backends_from_metrics(urllib.request.urlopen(f"http://{ip}:9187/metrics", timeout=5).read().decode())
                if backends is not None:
                    out["pg_backends"] = backends
            except Exception:                                  # noqa: BLE001
                pass
            if now - state["legacy_at"] >= 10:                    # legacy-core /api/status (about 66 KB): every 10 s
                state["legacy_at"] = now
                try:
                    state["legacy"] = json.loads(api.request("GET", legacy_path, raw=True, timeout=5))
                except Exception:                              # noqa: BLE001
                    state["legacy"] = None                     # a failed read is unmeasured (fail closed after the grace), not a silent skip
            mon = os.environ.get("C14_SHARED_NATS_MON")
            if mon:
                try:
                    jsz = json.loads(urllib.request.urlopen(mon.rstrip("/") + "/jsz", timeout=5).read())
                    used = int(jsz.get("store") or jsz.get("storage") or 0)      # nats-server 2.10+ reports `storage` / `reserved_storage`
                    if state["nats_base"] is None:
                        state["nats_base"] = used
                    growth, reserved = shared_nats_growth(jsz, state["nats_base"])
                    out["shared_nats_growth_mib"], out["shared_nats_reserved_mib"] = growth, reserved
                except Exception:                                  # noqa: BLE001
                    pass
            return out

        async def real_sources() -> float | None:
            if shared is None:
                return None
            js = shared.jetstream()
            states: dict[str, Any] = {}
            read_ok = 0
            for bucket in ("SOURCE_STATE_SHADOW", "SOURCE_STATE"):
                try:
                    kv = await js.key_value(bucket)
                    for key in await kv.keys():
                        entry = await kv.get(key)
                        states[f"{bucket}/{key}"] = json.loads(entry.value)
                    read_ok += 1
                except Exception:                                  # noqa: BLE001
                    continue
            if read_ok == 0 or not states:                         # no bucket could be read (or nothing in them): UNMEASURED (fail closed), never 0.0
                return None
            if state["legacy"] is None:                            # the legacy proxy has never been read: unmeasured, not silently skipped
                return None
            return float(sources.observe(states, state["legacy"]))

        async def collect() -> dict[str, float]:
            sample: dict[str, float] = {}
            doc = latest["doc"]
            sample["nodeprobe_age_s"] = nodeprobe_age(time.time(), latest["at"], started)
            if doc:
                sample.update({k: v for k, v in doc.items() if isinstance(v, (int, float)) and not isinstance(v, bool)})
                over = udp.observe(time.time(), doc)
                if over is not None:
                    sample["udp_errors_over_baseline"] = over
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
