"""The webhook Secret `si-notify-webhooks` (design 8): one key per channel, `<cid>.url` (Teams, Slack), `<cid>.bot_token` (Telegram), `<cid>.password` (email over
SMTP) or `<cid>.client_secret` (email over Microsoft Graph; cycle 17, design 2.3).

PostgreSQL never holds a URL or token, only the public hint and a SHA-256 fingerprint prefix. The Role allows get/update/patch on this one name:
no list, watch or create, so the Secret is created (empty) by the chart. Writes are compare-and-swap on resourceVersion."""
from __future__ import annotations

import hashlib
import threading
import time
from typing import Any, Callable

from .kube import Conflict, Kube, KubeError, NotFound
from .log import log, redact


def secret_field(channel: dict[str, Any]) -> str:
    """The channel field that holds the secret: type -> field, and for email the transport decides (smtp: password, graph: client_secret)."""
    kind = channel["type"]
    if kind in ("teams", "slack"):
        return "url"
    if kind == "email":
        return "client_secret" if channel.get("transport") == "graph" else "password"
    return "bot_token"


def secret_key(channel: dict[str, Any]) -> str:
    return f"{channel['id']}.{secret_field(channel)}"


def secret_value(channel: dict[str, Any]) -> str:
    return str(channel.get(secret_field(channel)) or "")


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


class WebhookSecrets:
    def __init__(self, kube: Kube, namespace: str, name: str) -> None:
        self.kube, self.namespace, self.name = kube, namespace, name

    def read(self) -> tuple[dict[str, str], str]:
        data, rv = self.kube.read_secret(self.namespace, self.name)
        redact(*data.values())
        return data, rv

    def update(self, changes: dict[str, str | None], attempts: int = 3) -> str:
        """Apply {key: value | None (delete)} atomically (CAS on resourceVersion, retried on a lost race). Returns the new resourceVersion."""
        for attempt in range(attempts):
            data, rv = self.read()
            merged = {k: v for k, v in data.items() if changes.get(k, v) is not None}
            merged.update({k: v for k, v in changes.items() if v is not None})
            if merged == data:
                return rv
            try:
                new_rv = self.kube.replace_secret(self.namespace, self.name, merged, rv)
                redact(*merged.values())
                return new_rv
            except Conflict:
                if attempt == attempts - 1:
                    raise
        raise KubeError(409, "conflict")


class SecretCache:
    """Leader side: the secrets the senders need, refreshed when the settings row says the Secret changed. Never logged, never exposed."""

    def __init__(self, secrets: WebhookSecrets, clock: Callable[[], float] = time.time, min_refresh_s: float = 10.0) -> None:
        self.secrets, self.clock, self.min_refresh_s = secrets, clock, min_refresh_s
        self._lock = threading.Lock()
        self.data: dict[str, str] = {}
        self.stamp: str | None = None                  # the settings.secret_rv this copy corresponds to
        self.last_refresh = 0.0
        self.errors = 0
        self.loaded = False

    def refresh(self, stamp: str | None = None, force: bool = False) -> bool:
        now = self.clock()
        with self._lock:
            if not force and now - self.last_refresh < self.min_refresh_s and self.loaded:
                return False
            self.last_refresh = now
        try:
            data, _rv = self.secrets.read()
        except NotFound:
            self.errors += 1
            log("secret.missing", level="error")
            return False
        except Exception as exc:                       # noqa: BLE001
            self.errors += 1
            log("secret.read_failed", level="error", error=type(exc).__name__)
            return False
        with self._lock:
            self.data, self.stamp, self.loaded = data, stamp, True
        return True

    def sync(self, stamp: str | None) -> None:
        """Called by the leader's settings poll (1 s): reload when the stamp changed or nothing was loaded yet."""
        if not self.loaded or stamp != self.stamp:
            self.refresh(stamp, force=True)

    def get(self, key: str) -> str | None:
        with self._lock:
            value = self.data.get(key)
        if value is None and self.loaded:
            self.refresh(self.stamp)                   # rate limited: a key added behind our back (kubectl edit) is picked up within 10 s
            with self._lock:
                value = self.data.get(key)
        return value
