"""Process wiring (design 4.1): the Lease loop on every replica and, only while this replica holds the Lease, the tick (rule engine + one transaction
per node), the outbox publisher and the hourly retention. One Lease `health-service`; the PostgreSQL epoch fences a paused old leader (cycle 10).

Exit rules: a lost Lease or a fenced epoch makes the process exit at once (`on_lost`, default `os._exit(2)`; Kubernetes restarts it as a standby).
SIGTERM (`drain`): stop ticking -> let the current transaction finish -> flush the outbox for at most 5 s -> release the Lease (holder cleared) -> exit;
the Lease keeps being renewed until the very moment of the release, so the standby cannot take over while a transaction is in flight, and takes over
within one retry period (2 s) after it."""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

import psycopg

from . import report as R
from .config import Config
from .engine import CLUSTER, Engine, Result
from .kubecache import KubeCache
from .leader import LeaderElector
from .log import log
from .metrics import Metrics
from .natsio import Publisher
from .nodes import NodeCache, pod_accounting
from .selection import SourceFeed, compose
from .storage import StorageRunner, build_spec
from .store import FencedError, PgStore, envelope_uuid, msg_id
from .telemetry_vendored import TelemetryLossTracker
from .tz import TimezoneProvider

PERIODIC_S = 5.0
PRUNE_S = 3600.0
UNSCHEDULABLE_S = 300.0


def _exit_now(reason: str) -> None:
    log("exit.immediate", level="error", reason=reason)
    os._exit(2)


class Runtime:
    def __init__(self, cfg: Config, store: PgStore, kube: Any, metrics: Metrics, nodes: NodeCache, feed: SourceFeed, kcache: KubeCache,
                 publisher: Publisher | None, tz: TimezoneProvider, pvc: Any | None = None, clock: Callable[[], float] = time.time,
                 on_lost: Callable[[str], None] = _exit_now, start_threads: bool = True) -> None:
        self.cfg, self.store, self.kube, self.metrics, self.nodes, self.feed, self.kcache = cfg, store, kube, metrics, nodes, feed, kcache
        self.publisher, self.tz, self.pvc, self.clock, self.on_lost, self.start_threads = publisher, tz, pvc, clock, on_lost, start_threads
        self.engine = Engine(tz.zone, self._node_in_message, cfg.rmem_min, cfg.flag_rmem_max_low, lambda: metrics.inc("si_health_counter_resets_total"))
        self.elector = LeaderElector(kube, cfg.namespace, cfg.lease_name, cfg.identity, cfg.lease_duration_s, cfg.lease_renew_s, cfg.lease_retry_s, clock)
        self.active = False
        self.epoch = 0
        self.stop_event = threading.Event()          # SIGTERM: stop ticking
        self.lease_stop = threading.Event()
        self.tick_thread: threading.Thread | None = None
        self.outbox_thread: threading.Thread | None = None
        self.last_loop = self.last_tick = clock()
        self.recv: dict[str, float] = {}             # node -> local time the last sample was processed (NODE_STALE clock)
        self.unsched_since: dict[str, float] = {}
        self.last_periodic = 0.0
        self.last_prune = 0.0
        self.subject_cache: tuple[float, str] = (0.0, "shadow")
        self.fenced = False
        self.flags = {"rmem_max_low": cfg.flag_rmem_max_low, "node_stale": cfg.flag_node_stale, "source_unschedulable": cfg.flag_source_unschedulable,
                      "service_crash": cfg.flag_service_crash}
        self.flags_at = 0.0
        self.telemetry = TelemetryLossTracker(cfg.telemetry_recent_s)        # leader: TELEMETRY_LOSS events (the API replicas keep their own for display)
        self.storage = StorageRunner(store, build_spec(cfg.storage), cfg.storage_interval_s, cfg.storage_timeout_s, cfg.storage_max_entries,
                                     cfg.storage_postgres, cfg.nats_url, cfg.storage_jetstream, clock, threaded=start_threads) if cfg.storage else None
        self.lease_thread = threading.Thread(target=self.lease_loop, name="lease", daemon=True)
        metrics.set("health_leader", 0)

    # ------------------------------------------------------------------ settings helpers
    def event_subject(self) -> str:
        """The subject outbox rows are written with: runtime setting `event_subject` (shadow | live), cached 2 s."""
        now = self.clock()
        if now - self.subject_cache[0] > 2.0:
            try:
                mode = self.store.get_setting("event_subject", self.cfg.initial_event_subject)
            except psycopg.Error:
                mode = None
            if mode in ("shadow", "live"):
                self.subject_cache = (now, self.cfg.event_subject_live if mode == "live" else self.cfg.event_subject_shadow)
            elif self.subject_cache[0] == 0.0:
                self.subject_cache = (now, self.cfg.event_subject_shadow)
        return self.subject_cache[1]

    def refresh_flags(self, now: float) -> None:
        """The additive-rule flags are runtime settings (`POST /v1/health/settings`), the chart values seed the defaults."""
        if now - self.flags_at < PERIODIC_S:
            return
        self.flags_at = now
        try:
            stored = self.store.settings()
        except psycopg.Error:
            return
        for name in self.flags:
            if isinstance(stored.get(f"rule_{name}"), bool):
                self.flags[name] = stored[f"rule_{name}"]
        self.engine.rmem_flag = self.flags["rmem_max_low"]

    def _node_in_message(self) -> bool:
        if self.cfg.node_in_message == "never":
            return False
        if self.cfg.node_in_message == "always":
            return True
        return max(len(self.kcache.nodes), len(self.nodes.nodes())) > 1

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.lease_thread.start()

    def lease_loop(self) -> None:
        while not self.lease_stop.is_set():
            try:
                won = self.elector.try_acquire_or_renew()
            except Exception as exc:                               # noqa: BLE001
                log("lease.error", level="error", error=type(exc).__name__)
                won = self.elector.leader
            self.last_loop = self.clock()
            if self.elector.stopped:
                return
            if won:
                if not self.active:
                    self._activate()
                wait = self.cfg.lease_renew_s
            else:
                if self.active:
                    log("lease.lost", level="error")
                    self.on_lost("lease lost")
                    return
                wait = self.cfg.lease_retry_s
            self.lease_stop.wait(wait)

    def _activate(self) -> None:
        try:
            self.epoch = self.store.become_leader(self.cfg.identity)
            for node, row in self.store.load_nodes().items():
                self.engine.load(node, row.get("state"), row.get("boot_time"), row.get("last_sample_ts"), row.get("last_seq"), row.get("first_seen"))
        except Exception as exc:                                   # noqa: BLE001  (database down: keep the Lease, try again at the next renewal)
            log("activate.failed", level="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return
        now = self.clock()
        self.recv = {n: now for n in self.engine.nodes if n != CLUSTER}
        self.active = True
        self.metrics.set("health_leader", 1)
        if self.start_threads:
            self.tick_thread = threading.Thread(target=self.tick_loop, name="tick", daemon=True)
            self.outbox_thread = threading.Thread(target=self.outbox_loop, name="outbox", daemon=True)
            self.tick_thread.start()
            self.outbox_thread.start()
        log("leader.active", epoch=self.epoch, nodes=sorted(self.engine.nodes))

    def supervise(self) -> None:
        """Called by the main thread every second: a dead tick thread of an active leader ends the process (never sit on the Lease doing nothing)."""
        t = self.tick_thread
        if self.active and t is not None and not t.is_alive() and not self.stop_event.is_set():
            self.on_lost("fenced" if self.fenced else "tick ended")

    def drain(self) -> None:
        """SIGTERM: see the module docstring."""
        self.stop_event.set()
        for t in (self.tick_thread, self.outbox_thread):
            if t is not None:
                t.join(timeout=self.cfg.drain_s)
        if self.active and not self.fenced:
            self.flush_outbox(5.0)
        self.elector.release()                                     # holder cleared at once: the standby takes over without waiting for the expiry
        self.lease_stop.set()

    # ------------------------------------------------------------------ tick (leader)
    def tick_loop(self) -> None:
        while not self.stop_event.is_set():
            started = self.clock()
            try:
                self.tick()
            except FencedError:
                self.fenced = True
                log("fenced", level="error", epoch=self.epoch)
                self.on_lost("fenced")
                return
            except Exception as exc:                               # noqa: BLE001
                self.metrics.inc("health_tick_errors_total")
                log("tick.error", level="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            self.last_tick = self.clock()
            self.metrics.observe("health_tick_seconds", self.last_tick - started)
            self.stop_event.wait(max(0.05, self.cfg.tick_s - (self.last_tick - started)))

    def tick(self) -> None:
        for bad in self.nodes.take_bad():
            self.metrics.inc("health_dead_letter_total")
            try:
                self.store.dead_letter_add(bad.kind, bad.key, bad.error, bad.raw)
            except psycopg.Error as exc:
                log("dead_letter.failed", level="error", error=type(exc).__name__)
        subject = self.event_subject()
        for name, entry in sorted(self.nodes.nodes().items()):
            if self.stop_event.is_set():
                return
            self.process_node(name, entry.value, subject)
        now = self.clock()
        if now - self.last_periodic >= PERIODIC_S:
            self.last_periodic = now
            self.periodic(now, subject)

    def _load(self, node: str) -> None:
        row = self.store.load_node(node)
        if row is None:
            self.engine.load(node, None, None, None, None)
        else:
            self.engine.load(node, row.get("state"), row.get("boot_time"), row.get("last_sample_ts"), row.get("last_seq"), row.get("first_seen"))

    def process_node(self, node: str, value: dict[str, Any], subject: str) -> bool:
        """One new node sample -> engine -> ONE transaction (epoch check, node row, host sample, events + outbox, rule state). False when skipped or failed."""
        try:
            if not self.engine.known(node):
                self._load(node)
            rt = self.engine.runtime(node)
            if rt.last_seq is not None and int(value["seq"]) <= rt.last_seq and rt.last_sample_ts is not None and value["at"] <= rt.last_sample_ts:
                return False
            node_meta = self.kcache.nodes.get(node) or {}
            labels = node_meta.get("labels") or {}
            multicast = labels.get("streaminsight.io/multicast") == "true" or labels.get("streaminsight.io/listener") == "true"
            result = self.engine.process(node, value, multicast)
            host_row = None
            if not R.host_failed(value):
                tree = pod_accounting(self.nodes.pods_for(node), self.kcache.pod_info(), self.cfg.app_namespaces, (value.get("cpu") or {}).get("cores") or 1)
                host_row = R.history_sample(R.build_report(value, tree, [], {}, self.cfg.product, 0.0))
            self._commit(node, result, subject, host_row)
            self.recv[node] = self.clock()
            self.metrics.inc("health_samples_total")
            return True
        except FencedError:
            raise
        except Exception as exc:                                   # noqa: BLE001  (a failed transaction drops the node: reload from PostgreSQL, never half-applied memory)
            self.engine.drop(node)
            self.metrics.inc("health_commit_errors_total")
            log("sample.failed", level="error", node=node, error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return False

    def _commit(self, node: str, result: Result, subject: str, host_row: dict[str, Any] | None) -> None:
        events = [{"ts": e.ts, "node": e.node, "severity": e.severity, "source": e.source, "code": e.code, "message": e.message} for e in result.events]
        self.store.commit(self.epoch, node, events, result.state, subject, result.boot_time, result.last_sample_ts if node != CLUSTER else None,
                          result.last_seq if node != CLUSTER else None, host_row)
        for e in events:
            self.metrics.inc("health_events_total", severity=e["severity"])

    def periodic(self, now: float, subject: str) -> None:
        """Every 5 s: NODE_STALE, PVC disks (node `cluster`), pod restarts (SERVICE_CRASH), unschedulable sources, receiver telemetry losses
        (TELEMETRY_LOSS), the disk-usage scan when due. Each result commits on its own."""
        self.refresh_flags(now)
        if self.storage is not None:
            self.storage.due(now, self.epoch)
        if self.flags["node_stale"] and self.kcache.synced():
            for name in [n for n in self.engine.nodes if n != CLUSTER]:
                ready = bool((self.kcache.nodes.get(name) or {}).get("ready"))
                silent = now - self.recv.get(name, now)
                res = self.engine.check_stale(name, silent, ready, self.cfg.stale_node_s, now)
                if res is not None:
                    self._guarded(name, res, subject)
        if not self.engine.known(CLUSTER):
            try:
                self._load(CLUSTER)
            except Exception as exc:                               # noqa: BLE001
                log("cluster.load_failed", level="error", error=type(exc).__name__)
                return
        pods = None
        if self.flags["service_crash"] and self.kcache.pods_at:
            pods = [p for p in self.kcache.pod_info().values() if not p["probe"] and p["namespace"] in self.cfg.app_namespaces]
        unsched = None
        if self.flags["source_unschedulable"] and self.kcache.crs_at:
            unsched = self._unschedulable_flags(now)
        disks = list(self.pvc.values) if self.pvc is not None else []
        fresh = None
        if self.kcache.crs_at:
            items = [row["public"] for row in compose(self.kcache.cr_list(), self.feed, now) if row["enabled"]]
            fresh = self.telemetry.observe(items, now)
        res = self.engine.process_cluster(now, disks, pods, self.flags["service_crash"], unsched, fresh)
        if res is not None:
            self._guarded(CLUSTER, res, subject)

    def _guarded(self, node: str, res: Result, subject: str) -> None:
        try:
            self._commit(node, res, subject, None)
        except FencedError:
            raise
        except Exception as exc:                                   # noqa: BLE001
            self.engine.drop(node)
            self.metrics.inc("health_commit_errors_total")
            log("commit.failed", level="error", node=node, error=f"{type(exc).__name__}: {str(exc)[:200]}")

    def _unschedulable_flags(self, now: float) -> dict[str, bool]:
        flags: dict[str, bool] = {}
        for row in compose(self.kcache.cr_list(), self.feed, now):
            if not row["enabled"]:
                self.unsched_since.pop(row["id"], None)
                continue
            if row["phase"] == "Unschedulable":
                since = self.unsched_since.setdefault(row["id"], now)
                flags[row["id"]] = now - since >= UNSCHEDULABLE_S
            else:
                self.unsched_since.pop(row["id"], None)
                flags[row["id"]] = False
        return flags

    # ------------------------------------------------------------------ outbox (leader)
    def envelope(self, row: dict[str, Any]) -> bytes:
        import json
        env = {"schema": "si.health.event", "v": 1, "id": row.get("envelope_id") or envelope_uuid(row["event_id"]), "ts": row["ts"], "source_id": row["source"],
               "producer": f"health-service@{self.cfg.version}",
               "data": {"origin": "health-service", "severity": row["severity"], "source": row["source"], "code": row["code"], "message": row["message"],
                        "node": row["node"]}}
        return json.dumps(env, separators=(",", ":")).encode()

    def flush_outbox(self, budget_s: float = 5.0) -> int:
        """Publish pending outbox rows in id order. Stops at the first failure (order matters, the row stays). Returns the number published."""
        if self.publisher is None or self.fenced:
            return 0
        deadline = self.clock() + budget_s
        done = 0
        while self.clock() < deadline:
            rows = self.store.outbox_pending(100)
            if not rows:
                break
            for row in rows:
                try:
                    self.publisher.publish(row["subject"], msg_id(row["event_id"]), self.envelope(row))
                except Exception as exc:                           # noqa: BLE001
                    self.metrics.inc("health_outbox_publish_failures_total")
                    self.store.outbox_failed(row["event_id"], f"{type(exc).__name__}: {str(exc)[:120]}")
                    return done
                if not self.store.outbox_done(row["event_id"], self.epoch):
                    raise FencedError("epoch changed while publishing")
                done += 1
                self.metrics.inc("health_outbox_published_total")
        return done

    def outbox_loop(self) -> None:
        backoff = 0.0
        while not self.stop_event.is_set():
            try:
                before = self.flush_outbox(2.0)
                backoff = 0.0 if before or not self.store.outbox_counts()["pending"] else min(max(backoff * 2, 2.0), 60.0)
                if self.clock() - self.last_prune >= PRUNE_S:
                    self.last_prune = self.clock()
                    gone = self.store.prune(self.cfg.retention_days, self.clock())
                    if any(gone.values()):
                        log("retention.pruned", **gone)
            except FencedError:
                self.fenced = True
                self.on_lost("fenced")
                return
            except Exception as exc:                               # noqa: BLE001
                backoff = min(max(backoff * 2, 2.0), 60.0)
                log("outbox.error", level="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            self.stop_event.wait(max(0.5, backoff))

    # ------------------------------------------------------------------ health
    def problems(self) -> list[str]:
        now = self.clock()
        out = []
        if now - self.last_loop > 60:
            out.append(f"lease loop silent for {int(now - self.last_loop)} s")
        t = self.tick_thread
        if self.active and t is not None and t.is_alive() and not self.stop_event.is_set() and now - self.last_tick > 30:
            out.append(f"tick silent for {int(now - self.last_tick)} s")
        return out

