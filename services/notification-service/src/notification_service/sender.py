"""Outbox senders (design 5, "Sender"): one serial worker per channel over table `deliveries`, as the monolith's per-channel thread.

claim (state queued -> sending, attempts + 1, epoch check) -> POST with the URL resolved from the Secret -> sent | retry (back to queued with
`next_at`) | dead (retries exhausted) | failed (not retryable). Retry policy `parity`: 3 attempts, wait `Retry-After` or 2 x attempt seconds (at most
60). `extended`: 2, 4, 8 ... up to 300 s, for at most one hour from creation. A dead or failed delivery is kept and `POST .../retry` re-queues it
(the dead letter of metrics-service 1.0.1, applied here: a failure is visible and replayable, never silently lost, and one bad delivery never blocks
the other channels).
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

from .config import Config
from .delivery import alarm_ids, safe_error
from .kube import KubeError
from .log import log, redact
from .metrics import Metrics
from .notify_vendored import DeliveryError, _scrub, http_request, send_email
from .secrets import secret_field
from .secrets import SecretCache
from .store import FencedError, PgStore

TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
MAX_PARITY_ATTEMPTS = 3
EXTENDED_WINDOW_S = 3600.0


def redirect_url(url: str, base: str) -> str:
    """Test mode (NT_TEST_REDIRECT): keep path and query, replace scheme and host with the mock's. The caller refuses the setting outside test mode."""
    p, b = urlparse(url), urlparse(base)
    return f"{b.scheme}://{b.netloc}{p.path}" + (f"?{p.query}" if p.query else "")


def resolve(channel: dict[str, Any], secrets: SecretCache) -> tuple[str, str]:
    """(target, secret) for a channel snapshot: the webhook URL (Teams, Slack), the Telegram sendMessage URL, or for email the host (SMTP) or sender (Graph)
    with its password or client secret. Raises DeliveryError("destination is not configured") without leaking which key is missing."""
    cid, kind = channel["id"], channel["type"]
    if kind == "email":
        value = secrets.get(f"{cid}.{secret_field(channel)}") or ""
        if not value and not (channel.get("transport", "smtp") == "smtp" and channel.get("auth") == "none"):
            raise DeliveryError("destination is not configured")
        return (channel.get("sender") if channel.get("transport") == "graph" else channel.get("host")) or "", value
    if kind in ("teams", "slack"):
        value = secrets.get(f"{cid}.url")
        if not value:
            raise DeliveryError("destination is not configured")
        return value, value
    token = secrets.get(f"{cid}.bot_token")
    if not token:
        raise DeliveryError("destination is not configured")
    return TELEGRAM_URL.format(token=token), token


resolve_url = resolve                                     # the 1.0.x name


def email_kwargs(cfg: Config) -> dict[str, Any]:
    """Timeout, and in test mode (scratch release only; Config refuses the settings otherwise) the redirects to the mock mail server and the mock Graph."""
    kwargs: dict[str, Any] = {"timeout": cfg.smtp_timeout_s}
    if cfg.test_smtp_redirect:
        host, _, port = cfg.test_smtp_redirect.rpartition(":")
        kwargs["smtp_override"] = (host, int(port))
    if cfg.test_graph_redirect:
        kwargs["endpoints"] = {"login": cfg.test_graph_redirect, "api": cfg.test_graph_redirect + "/v1.0"}
    return kwargs


class Sender:
    def __init__(self, cfg: Config, store: PgStore, secrets: SecretCache, epoch: int, metrics: Metrics,
                 send: Callable[..., str] = http_request, clock: Callable[[], float] = time.time,
                 send_email: Callable[..., str] = send_email) -> None:
        self.cfg, self.store, self.secrets, self.epoch, self.metrics, self.send, self.clock = cfg, store, secrets, epoch, metrics, send, clock
        self.send_email = send_email
        self.stop_event = threading.Event()
        self.threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self.inflight = 0
        self.fenced = threading.Event()

    # ------------------------------------------------------------------ one delivery
    def attempt(self, row: dict[str, Any]) -> tuple[str, str, float]:
        """Send once. Returns (outcome, error, wait_s): outcome in sent | retry | dead | failed. The error text never contains the secret."""
        channel = row["snapshot"]["channel"]
        secret = ""
        started = time.monotonic()
        try:
            target, secret = resolve(channel, self.secrets)
            if channel["type"] == "email":
                full = {**channel, secret_field(channel): secret}
                detail = self.send_email(full, json.loads(row["body"]), **self._email_kwargs())
                self.metrics.observe("notify_delivery_seconds", time.monotonic() - started)
                note = str(detail) if str(detail).startswith("partial:") else ""
                if note:
                    refused = re.match(r"partial: (\d+) of", note)
                    self.metrics.inc("notify_email_recipients_refused_total", float(refused.group(1)) if refused else 1.0, channel=channel["id"])
                    note = safe_error(_scrub(note, full))
                return "sent", note, 0.0
            if self.cfg.test_redirect:
                target = redirect_url(target, self.cfg.test_redirect)
            # the body is the exact `json.dumps(payload)` of the monolith; http_request encodes its payload argument again, so decode first
            self.send(target, json.loads(row["body"]))
            self.metrics.observe("notify_delivery_seconds", time.monotonic() - started)
            return "sent", "", 0.0
        except DeliveryError as exc:
            if channel["type"] == "email":                  # raw, URL-encoded and base64 forms of every secret
                error = safe_error(_scrub(str(exc), {**channel, secret_field(channel): secret}))
            else:
                error = safe_error(str(exc).replace(secret or "\0", "<token>"))
            if not exc.retry:
                return "failed", error, 0.0
            attempt = row["attempts"]
            if self.cfg.retry == "parity":
                if attempt >= MAX_PARITY_ATTEMPTS:
                    return "dead", error, 0.0
                return "retry", error, min(exc.retry_after or 2 * attempt, 60.0)
            if self.clock() - row["created_at"] >= EXTENDED_WINDOW_S:
                return "dead", error, 0.0
            return "retry", error, min(exc.retry_after or float(2 ** attempt), 300.0)

    def _email_kwargs(self) -> dict[str, Any]:
        return email_kwargs(self.cfg)

    def process(self, channel_id: str) -> tuple[bool, float]:
        """Claim and handle the head of the channel. Returns (handled, seconds to wait before looking again)."""
        row, wait = self.store.claim(channel_id, self.epoch, self.clock())
        if row is None:
            return False, wait
        with self._lock:
            self.inflight += 1
        try:
            outcome, error, delay = self.attempt(row)
            now = self.clock()
            if outcome == "sent":
                self.store.mark_sent(row, self.epoch, now, error or None)      # for email a `partial:` note (some recipients refused) rides on a sent row
                self.metrics.inc("notify_deliveries_total", type=row["snapshot"]["channel"]["type"], outcome="sent")
                self.metrics.observe("notify_end_to_end_seconds", max(0.0, now - min(
                    (i.get("ts", now) for i in row["snapshot"].get("items", [])), default=now)))
            elif outcome == "retry":
                self.store.mark_retry(row, self.epoch, now + delay, error)
            else:
                self.store.mark_failed(row, self.epoch, now, error, outcome)
                self.metrics.inc("notify_deliveries_total", type=row["snapshot"]["channel"]["type"], outcome=outcome)
                log("delivery.dead_letter", level="error", id=row["id"], channel=channel_id, outcome=outcome, attempts=row["attempts"], error=error,
                    alarm_ids=alarm_ids([i.get("key", "") for i in row["snapshot"].get("items", [])]), count=row["count"])
        finally:
            with self._lock:
                self.inflight -= 1
        return True, 0.0

    # ------------------------------------------------------------------ workers
    def ensure_workers(self) -> None:
        """Start a worker for every channel that has queued rows (called after each commit and once a second)."""
        for cid in self.store.queued_channels():
            with self._lock:
                t = self.threads.get(cid)
                if t is not None and t.is_alive():
                    continue
                t = threading.Thread(target=self._work, args=(cid,), name=f"send-{cid}", daemon=True)
                self.threads[cid] = t
            t.start()

    def _work(self, cid: str) -> None:
        idle = 0
        while not self.stop_event.is_set():
            try:
                handled, wait = self.process(cid)
            except FencedError:
                log("sender.fenced", level="error", channel=cid)
                self.fenced.set()
                return
            except KubeError as exc:                              # noqa: BLE001
                log("sender.kube_error", level="error", error=str(exc)[:100])
                self.stop_event.wait(2.0)
                continue
            except Exception as exc:                              # noqa: BLE001  (database trouble: try again soon)
                log("sender.error", level="error", channel=cid, error=f"{type(exc).__name__}: {str(exc)[:200]}")
                self.stop_event.wait(2.0)
                continue
            if handled:
                idle = 0
                continue
            idle += 1
            if idle > 20 and wait >= 1.0:                         # nothing queued for a while: the worker exits, ensure_workers restarts it on demand
                return
            self.stop_event.wait(min(max(wait, 0.05), 1.0))

    def stop(self, timeout: float) -> bool:
        """Graceful: no new claims, in-flight sends finish (the HTTP timeout is 10 s). True when every worker ended."""
        self.stop_event.set()
        deadline = time.monotonic() + timeout
        for t in list(self.threads.values()):
            t.join(timeout=max(0.0, deadline - time.monotonic()))
        return not any(t.is_alive() for t in self.threads.values())
