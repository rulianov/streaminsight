"""Process wiring: the API on every replica, the Lease loop, and (only while this replica holds the Lease) the dispatcher, senders, KV watch,
LiveSource poll and heartbeat. One Lease `notification-service`; the PostgreSQL epoch fences a paused old leader (design 1).

Exit rules (design 7): a lost Lease or a fenced epoch makes the process exit at once (`on_lost`, default `os._exit(2)`; Kubernetes restarts it as a
standby). SIGTERM: stop consuming -> last commit -> in-flight sends finish (<= NT_DRAIN_S) -> release the Lease (holder cleared) -> exit; the Lease
keeps being renewed until the very moment of the release, so the standby cannot take over while a send is still in flight."""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

from streamscope import incident_messages
from streamscope import webhooks as webhooks_mod

from .config import Config
from .dispatcher import Dispatcher
from .feeds import CrPoller, Feeds, KvWatcher
from .leader import LeaderElector
from .log import log
from .metrics import Metrics
from .notify_vendored import DeliveryError, http_request
from .secrets import SecretCache, WebhookSecrets
from .sender import Sender, redirect_url
from .store import PgStore
from .webhook_store import PgWebhooks, silence
from . import webhook_send


def _exit_now(reason: str) -> None:
    log("exit.immediate", level="error", reason=reason)
    os._exit(2)


def webhook_incidents(store: PgStore, source: incident_messages.Source | None) -> Callable[[float], Any]:
    """The `incidents` argument of webhooks.detect."""

    def look(now: float) -> Any:
        on = set(store.get_incident_settings()["webhooks"])
        if not on or source is None:
            return None
        return on, source.fresh(now), source.known(now)

    return look


class Runtime:
    def __init__(self, cfg: Config, store: PgStore, kube: Any, metrics: Metrics, feeds: Feeds, sources: dict[str, Any],
                 webhooks: WebhookSecrets, clock: Callable[[], float] = time.time, on_lost: Callable[[str], None] = _exit_now,
                 start_background: bool = True, send: Callable[..., str] = http_request,
                 send_email: Callable[..., str] | None = None,
                 planned: Callable[[str, float], dict[str, Any] | None] | None = None,
                 incidents: incident_messages.Source | None = None) -> None:
        self.cfg, self.store, self.kube, self.metrics, self.feeds, self.sources, self.clock = cfg, store, kube, metrics, feeds, sources, clock
        self.on_lost = on_lost
        self.send = send
        self.webhook_secrets = webhooks
        self.hooks: webhooks_mod.Dispatch | None = None
        self.planned = planned
        self.incidents = incidents
        self.send_email = send_email
        self.start_background = start_background
        self.elector = LeaderElector(kube, cfg.namespace, cfg.lease_name, cfg.identity, cfg.lease_duration_s, cfg.lease_renew_s, cfg.lease_retry_s, clock)
        self.secret_cache = SecretCache(webhooks, clock)
        self.dispatcher: Dispatcher | None = None
        self.active = False
        self.threads: list[threading.Thread] = []
        self.kv: KvWatcher | None = None
        self.poller: CrPoller | None = None
        self.lease_stop = threading.Event()
        self.last_loop = clock()
        self._beat_lock = threading.Lock()
        self.lease_thread = threading.Thread(target=self.lease_loop, name="lease", daemon=True)
        metrics.set("notify_leader", 0)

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
            dispatcher = Dispatcher(self.cfg, self.store, self.sources, self.feeds, self.secret_cache, self.metrics, self.clock,
                                    sender_factory=lambda epoch: Sender(self.cfg, self.store, self.secret_cache, epoch, self.metrics, send=self.send, clock=self.clock, **({"send_email": self.send_email} if self.send_email else {})),
                                    heartbeat=self.beat, planned=self.planned, incidents=self.incidents)
            dispatcher.takeover()
        except Exception as exc:                                   # noqa: BLE001  (database down: keep the Lease, try again at the next renewal)
            log("activate.failed", level="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return
        self.dispatcher = dispatcher
        self.active = True
        if self.start_background:
            self.kv = KvWatcher(self.cfg.nats_url, self.feeds, self.cfg.kv_state, self.cfg.kv_bridge, self.cfg.bridge_key)
            self.poller = CrPoller(self.kube, self.cfg.ingest_namespace, self.feeds, self.cfg.cr_poll_s)
            self.kv.start()
            self.poller.start()
        if self.start_background:                                  # 2.6.0: outgoing webhooks, on their own threads
            self.hooks = webhooks_mod.Dispatch(PgWebhooks(self.store, self.webhook_secrets, self.clock, dispatcher.epoch), self.feeds.streams,
                                               silence(self.store, self.planned), clock=self.clock,
                                               transport=webhook_send.from_config(self.cfg))
            self.hooks.incidents = webhook_incidents(self.store, self.incidents)
            self.hooks.start()
        t = threading.Thread(target=dispatcher.run, name="dispatcher", daemon=True)
        t.start()
        self.threads.append(t)
        log("leader.active", epoch=dispatcher.epoch)

    def supervise(self) -> None:
        """Called by the main thread every second: a fenced or dead dispatcher ends the process (never act as a second leader)."""
        d = self.dispatcher
        if self.active and d is not None and d.finished.is_set() and not d.stop_event.is_set():
            self.on_lost("fenced" if d.fenced else "dispatcher ended")

    def drain(self) -> None:
        """SIGTERM: see the module docstring."""
        if self.hooks:
            self.hooks.stop_event.set()                            # no new webhook sends; what is in flight may end while the dispatcher drains
        d = self.dispatcher
        if self.active and d is not None:
            d.drain(self.cfg.drain_s + 5)
        if self.hooks:
            self.hooks.stop(2.0)                                   # an interrupted send is repeated by the next leader
        if self.kv:
            self.kv.stop()
        if self.poller:
            self.poller.stop()
        self.elector.release()                                     # holder cleared at once: the standby takes over without waiting for the expiry
        self.lease_stop.set()

    # ------------------------------------------------------------------ heartbeat (leader, never on the dispatcher thread)
    def beat(self, url: str) -> None:
        if not self._beat_lock.acquire(blocking=False):
            return

        def work() -> None:
            try:
                target = redirect_url(url, self.cfg.test_redirect) if self.cfg.test_redirect else url
                try:
                    self.send(target, None)
                    self.store.last_beat(True, self.clock(), None)
                    self.metrics.set("notify_heartbeat_ok", 1)
                except DeliveryError as exc:
                    self.store.last_beat(False, self.clock(), str(exc))
                    self.metrics.set("notify_heartbeat_ok", 0)
            except Exception as exc:                               # noqa: BLE001
                log("heartbeat.error", level="warning", error=type(exc).__name__)
            finally:
                self._beat_lock.release()
        threading.Thread(target=work, name="heartbeat", daemon=True).start()

    # ------------------------------------------------------------------ health
    def problems(self) -> list[str]:
        now = self.clock()
        out = []
        if now - self.last_loop > 60:
            out.append(f"lease loop silent for {int(now - self.last_loop)} s")
        d = self.dispatcher
        if self.active and d is not None and not d.finished.is_set() and now - d.last_tick > 30:
            out.append(f"dispatcher tick silent for {int(now - d.last_tick)} s")
        return out
