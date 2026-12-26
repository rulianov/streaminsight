"""Process wiring (design 0): Lease leader election; the leader runs kopf (events only, no finalizers, nothing persisted), the KV watches, the
work queue with `workers` reconcile coroutines (each reconcile on a thread), and the periodic housekeeping. Lost Lease -> exit at once.

Not unit tested (needs an API server and NATS); the pieces it calls are. Exercised by tests/cycle13 (G8, G9) on the cluster.
"""
from __future__ import annotations

import asyncio
import os
import random
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import consts as C
from . import podview as pv
from .caches import Caches
from .config import Config
from .e2e import E2eTracker
from .events import Recorder
from .health import Health
from .shutdown import Shutdown
from .httpd import serve
from .ingest import KvIngest
from .inputtest import InputTests
from .kube import KubeApi
from .kvcache import KvCache
from .leader import LeaderElector
from .log import log
from .metrics import Metrics
from .natshub import KV_PRIMARY, KV_SHADOW, NatsHub
from .podspec import PodBuilder, Templates
from .reconciler import Reconciler
from .sizer import Sizer
from .workqueue import WorkQueue, run_worker


def prime(kube: KubeApi, caches: Caches, cfg: Config) -> None:
    """One explicit LIST per kind before the first reconcile, so no worker acts on a half-filled cache (the watch re-delivers the same objects)."""
    for cr in kube.list_livesources(cfg.namespace):
        caches.upsert_cr(cr)
    for pod in kube.list_pods(cfg.namespace, f"{C.L_MANAGED_BY}={C.MANAGED_BY}"):
        caches.upsert_pod(pod)
    for node in kube.list_nodes():
        caches.upsert_node(node)
    caches.set_rollout(kube.get_rollout(cfg.namespace, C.ROLLOUT_NAME))
    for key in caches.synced:
        caches.synced[key] = True


def build_registry(caches: Caches, queue: WorkQueue, loop: asyncio.AbstractEventLoop, cfg: Config, metrics: Metrics | None = None,
                   e2e: E2eTracker | None = None) -> Any:
    import kopf
    registry = kopf.OperatorRegistry()

    @kopf.on.login(registry=registry)
    def login(**kwargs: Any) -> Any:
        """A bare OperatorRegistry has NO login handler (only the module-level global registry gets the defaults): without this kopf logs
        "Ran out of valid credentials" and never delivers a watch event (cycle 13 test F-1)."""
        return kopf.login_with_service_account(**kwargs) or kopf.login_with_kubeconfig(**kwargs)

    @kopf.on.startup(registry=registry)
    def configure(settings: kopf.OperatorSettings, **_: Any) -> None:
        settings.posting.enabled = False                         # we post our own, rate-limited Events
        settings.scanning.disabled = True                        # no cluster-wide CRD / namespace scanning: RBAC denies it and the namespace is explicit (test F-8)
        settings.watching.server_timeout = 600
        settings.watching.connect_timeout = 10

    def upsert(kind: str, body: Any) -> None:
        obj = dict(body)
        if kind == "cr":
            caches.upsert_cr(obj)
            queue.add(pv.name(obj))
        elif kind == "pod":
            owner = caches.upsert_pod(obj)
            if owner:
                queue.add(owner)
        elif kind == "node":
            caches.upsert_node(obj)
            for cr in caches.all_crs():                        # a node appeared / changed labels: look again at CRs waiting for a place
                if (cr.get("status") or {}).get("phase") in (None, "Pending", "Unschedulable"):
                    queue.add(pv.name(cr))
        elif kind == "rollout":
            caches.set_rollout(obj)
            for name in caches.cr_names():
                queue.add(name)

    def remove(kind: str, body: Any) -> None:
        obj = dict(body)
        if kind == "cr":
            caches.delete_cr(pv.name(obj))
            queue.add(pv.name(obj))
        elif kind == "pod":
            owner = caches.delete_pod(obj)
            if owner:
                queue.add(owner)
        elif kind == "node":
            caches.delete_node(pv.name(obj))
        elif kind == "rollout":
            caches.set_rollout(None)
            for name in caches.cr_names():
                queue.add(name)

    def handler(kind: str):
        async def on_event(event: dict[str, Any], **_: Any) -> None:
            if metrics is not None:
                metrics.inc("si_watch_events_total", kind=kind)
            if e2e is not None and kind == "cr" and event.get("type") != "ERROR":
                name = pv.name(event["object"])
                if event.get("type") == "DELETED":
                    e2e.gone(name)
                else:
                    e2e.seen(name, (event["object"].get("metadata") or {}).get("generation"))
            if event.get("type") == "DELETED":
                remove(kind, event["object"])
            elif event.get("type") != "ERROR":
                upsert(kind, event["object"])
        return on_event

    handlers = {kind: handler(kind) for kind in ("cr", "pod", "node", "rollout")}
    kopf.on.event(C.GROUP, C.VERSION, C.PLURAL, registry=registry)(handlers["cr"])
    kopf.on.event("", "v1", "pods", labels={C.L_MANAGED_BY: C.MANAGED_BY}, registry=registry)(handlers["pod"])
    kopf.on.event("", "v1", "nodes", registry=registry)(handlers["node"])
    kopf.on.event(C.GROUP, C.VERSION, C.ROLLOUT_PLURAL, registry=registry)(handlers["rollout"])
    registry.si_handlers = handlers                              # unit tests drive the event handlers directly
    return registry


async def run(cfg: Config) -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    elector_ref: list[LeaderElector] = []
    shutdown = Shutdown(stop, lambda: elector_ref[0].release() if elector_ref else None)
    shutdown.install(loop)                                       # until kopf starts; kopf then REPLACES it, so it is installed again below
    metrics = Metrics()
    e2e = E2eTracker(metrics)
    metrics.describe("si_watch_events_total", "watch events delivered to the operator by kind")
    metrics.describe("si_reconcile_e2e_seconds", "LiveSource event (new or spec change) to the end of the reconcile pass that handled it")
    health = Health(max_reconcile_s=max(180.0, 3 * cfg.replace_pending_timeout_s / 10))
    kube = KubeApi()
    builder = PodBuilder(Templates(cfg.template_dir), cfg.model, cfg.namespace, cfg.apparmor_unconfined, test_inputs=cfg.test_inputs)
    # input tests: every replica serves and cleans up, so none is left behind when the leader changes
    tests = InputTests(kube, cfg, builder)
    threading.Thread(target=tests.sweep_forever, name="input-test-sweep", daemon=True).start()
    serve(cfg.http_port, metrics, health.problems, tests)
    elector = LeaderElector(kube, cfg.self_namespace, cfg.lease_name, cfg.pod_identity, cfg.lease_duration_s, cfg.lease_renew_s, cfg.lease_retry_s)
    elector_ref.append(elector)
    metrics.set("si_leader", 0)
    log("standby", identity=cfg.pod_identity)
    while not stop.is_set() and not await loop.run_in_executor(None, elector.try_acquire_or_renew):
        health.tick("loop"), health.tick("lease")
        await asyncio.sleep(cfg.lease_retry_s)
    if stop.is_set():
        return 0
    metrics.set("si_leader", 1)
    log("leader", identity=cfg.pod_identity)

    caches, kv, sizer = Caches(), KvCache(), Sizer(cfg)
    queue = WorkQueue()
    queue.wake = asyncio.Event()
    nats_hub = NatsHub(cfg.nats_url)
    events = Recorder(kube, cfg.namespace, cfg.pod_identity, cfg.events_per_cr_s, cfg.rate_events, metrics)
    messenger = nats_hub.messenger(loop)
    rec = Reconciler(cfg, kube, caches, sizer, kv, messenger, builder, metrics, events)
    ingest = KvIngest(caches, kv, sizer, rec._ps, lambda cr: loop.call_soon_threadsafe(queue.add, cr),
                      lambda cr: (caches.get_cr(cr) or {}).get("spec"), metrics)

    await loop.run_in_executor(None, prime, kube, caches, cfg)
    log("primed", crs=len(caches.crs), pods=len(caches.pods), nodes=len(caches.nodes))
    for name in caches.cr_names():
        queue.add(name)

    pool = ThreadPoolExecutor(max_workers=cfg.workers, thread_name_prefix="reconcile")

    async def handle(key: str) -> float | None:
        metrics.set("si_reconcile_queue_depth", queue.depth())

        def run() -> float | None:
            health.begin(key)
            try:
                return rec.reconcile(key)
            finally:
                health.end(key)
                e2e.finished(key)
        return await loop.run_in_executor(pool, run)

    def on_error(key: str, exc: Exception) -> None:
        metrics.inc("si_reconcile_errors_total", kind=type(exc).__name__)
        log("reconcile.error", level="error", cr=key, error=type(exc).__name__, detail=str(exc)[:200])

    async def renew() -> None:
        while not stop.is_set():
            await asyncio.sleep(cfg.lease_renew_s)
            if stop.is_set() or elector.stopped:
                return
            if not await loop.run_in_executor(None, elector.try_acquire_or_renew):
                log("lease.lost", level="error")
                os._exit(2)                                       # never act as a second leader
            health.tick("lease")

    async def ticker() -> None:
        while not stop.is_set():
            health.tick("loop")
            await asyncio.sleep(5.0)

    async def housekeeping() -> None:
        while not stop.is_set():
            await asyncio.sleep(cfg.resync_s * (1 + random.uniform(-cfg.resync_jitter, cfg.resync_jitter)))
            for name in caches.cr_names():
                queue.add(name)

    async def census_loop() -> None:
        """Fleet gauges and ProbeRollout.status every 15 s (they were on the 10 min resync: cluster test F-12, F-13)."""
        while not stop.is_set():
            await asyncio.sleep(15.0)
            await loop.run_in_executor(None, rec.census)
            status = rec.rollout_status()
            current = (caches.rollout or {}).get("status") or {}
            if status is not None and any(current.get(k) != v for k, v in status.items()):
                status.setdefault("startedAt", current.get("startedAt") or pv.iso(time.time()))
                try:
                    await loop.run_in_executor(None, kube.patch_rollout_status, cfg.namespace, C.ROLLOUT_NAME, status)
                except Exception as exc:                          # noqa: BLE001
                    log("rollout.status_failed", level="warning", error=type(exc).__name__)

    async def metrics_fallback() -> None:
        """Working set from metrics.k8s.io while the KV carries none (design 4.3): one namespace list every 15 s."""
        while not stop.is_set():
            await asyncio.sleep(15.0)
            blind = [p for p in caches.all_pods() if pv.labels(p).get(C.L_CR) and sizer.blind(pv.labels(p)[C.L_CR])]
            if not blind:
                continue
            by_name = {pv.name(p): p for p in blind}
            for item in await loop.run_in_executor(None, kube.list_pod_metrics, cfg.namespace):
                pod = by_name.get(item["metadata"]["name"])
                if pod is None:
                    continue
                for c in item.get("containers", []):
                    if c.get("name") == C.CONTAINER:
                        from .quantity import memory_bytes
                        sizer.observe_metrics(pv.labels(pod)[C.L_CR], pv.uid(pod), memory_bytes(c["usage"]["memory"]))

    tasks = [asyncio.create_task(ticker()), asyncio.create_task(renew()), asyncio.create_task(housekeeping()), asyncio.create_task(census_loop()), asyncio.create_task(metrics_fallback()),
             asyncio.create_task(nats_hub.connect(stop)),
             asyncio.create_task(nats_hub.watch(KV_SHADOW, ingest.on_entry, stop)), asyncio.create_task(nats_hub.watch(KV_PRIMARY, ingest.on_entry, stop))]
    tasks += [asyncio.create_task(run_worker(queue, handle, stop, on_error)) for _ in range(cfg.workers)]
    import kopf
    registry = build_registry(caches, queue, loop, cfg, metrics, e2e)
    kopf_ready = asyncio.Event()
    kopf_task = asyncio.create_task(kopf.operator(registry=registry, namespaces=[cfg.namespace], standalone=True, clusterwide=False,
                                                  liveness_endpoint=None, stop_flag=stop, ready_flag=kopf_ready))
    kopf_task.add_done_callback(lambda _t: shutdown.trigger("kopf ended"))     # kopf took the signal itself, or died: same path
    tasks.append(kopf_task)

    async def reinstall_signals() -> None:
        try:
            await asyncio.wait_for(kopf_ready.wait(), 60.0)
        except asyncio.TimeoutError:
            pass
        shutdown.install(loop)                                   # after kopf's own handlers: ours win (F-10)
        log("signals.installed")
    tasks.append(asyncio.create_task(reinstall_signals()))
    for task, name in zip(tasks, ["ticker", "renew", "housekeeping", "census", "metrics_fallback", "nats", "kv_shadow", "kv_primary"] + [f"worker{i}" for i in range(cfg.workers)] + ["kopf"]):
        if name != "nats":                                        # the NATS connect task ends normally once connected
            health.watch_task(name, task)
    await stop.wait()
    for _ in range(50):                                          # let the Lease release finish before the loop goes away
        if shutdown.released_at is not None:
            break
        await asyncio.sleep(0.1)
    for task in tasks:
        task.cancel()
    return 0
