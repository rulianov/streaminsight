"""Test harness: the whole service stack (PostgreSQL store, dispatcher, sender, settings service) on a fake clock, with fake NATS and Kubernetes.
`Harness` keeps the API of tests/test_notifications.py (`submit`-like `alarm`, `tick`, `notifier.save/public/test`) so the nine monolith tests port 1:1.

Needs a scratch PostgreSQL: NT_TEST_DB_URL=postgresql://user@host:port/db (each test uses its own schema `nt_test_*`, dropped afterwards)."""
from __future__ import annotations

import os
import types
import unittest
import uuid
from typing import Any

from notification_service import log as logmod
from notification_service import tzclock
from notification_service.config import Config
from notification_service.dispatcher import Dispatcher
from notification_service.metrics import Metrics
from notification_service.notify_vendored import DeliveryError
from notification_service.secrets import SecretCache, WebhookSecrets
from notification_service.sender import Sender
from notification_service.service import SettingsService
from notification_service.store import PgStore

from .fakes import FakeKube, FakeSource, health_event, recorded

logmod.QUIET = True
DB_URL = os.environ.get("NT_TEST_DB_URL", "")
needs_db = unittest.skipUnless(DB_URL, "set NT_TEST_DB_URL to a scratch PostgreSQL")

NS = "streaminsight-staging"
TEAMS = "https://prod-12.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?sig=SECRETSIG"
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"
PASSWORD = "Sup3r-secret-pw-8f3a"
GRAPH_SECRET = "graph~secret.value-Zq81"
TENANT = "contoso.onmicrosoft.com"
CLIENT = "11111111-2222-3333-4444-555555555555"
MAIL = "eeeeeeee"


def make_cfg(schema: str, **env: str) -> Config:
    base = {"NT_DB_URL": DB_URL, "NT_DB_SCHEMA": schema, "NT_DEFAULT_INSTANCE": "testhost", "POD_NAME": "pod-a", "POD_NAMESPACE": NS, "NT_NATS_URL": ""}
    base.update(env)
    return Config.from_env(base)


def settings(**rule: Any) -> dict[str, Any]:
    base = {"name": "Ops", "channels": ["aaaaaaaa"], "priorities": [1], "repeat_window_s": 0, "input_state": False, "health": False}
    return {"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
            "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
            "rules": [{**base, **rule}]}


def smtp_channel(**kw: Any) -> dict[str, Any]:
    return {"id": MAIL, "type": "email", "name": "NOC mail", "transport": "smtp", "host": "smtp.corp.example", "port": 587, "security": "starttls", "auth": "login",
            "username": "alerts@corp.example", "password": PASSWORD, "to": ["noc@corp.example", "oncall@corp.example"], **kw}


def graph_channel(**kw: Any) -> dict[str, Any]:
    return {"id": MAIL, "type": "email", "name": "M365", "transport": "graph", "tenant_id": TENANT, "client_id": CLIENT, "client_secret": GRAPH_SECRET,
            "sender": "alerts@contoso.com", "to": ["noc@contoso.com"], **kw}


def email_settings(channel: dict[str, Any] | None = None, **rule: Any) -> dict[str, Any]:
    rule.setdefault("channels", [MAIL])
    cfg = settings(**rule)
    cfg["channels"] = [channel or smtp_channel()]
    return cfg


class ManualSender(Sender):
    """No worker threads in the unit tests: `Harness.drain_outbox` drives `process` by hand (deterministic, one connection)."""

    def ensure_workers(self) -> None:
        pass


class Notifier:
    """What the monolith tests call `h.notifier`: save / public / test / settings / revision / log, backed by the service."""

    def __init__(self, h: "Harness") -> None:
        self.h = h

    def save(self, data: dict[str, Any], revision: str | None = None) -> dict[str, Any]:
        out = self.h.svc.save(data, revision)
        self.h.dispatcher.last_settings_poll = 0.0          # the leader polls once a second; tests do not wait for it
        return out

    def public(self) -> dict[str, Any]:
        return self.h.svc.public()

    def test(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.h.svc.test(data)

    @property
    def revision(self) -> str:
        return self.h.store.get_settings()["revision"]

    @property
    def settings(self) -> dict[str, Any]:
        row = self.h.store.get_settings()
        secrets, _ = self.h.webhooks.read()
        return self.h.svc._with_secrets(row["cfg"], secrets)

    @property
    def log(self) -> list[dict[str, Any]]:
        return list(reversed(self.h.store.log_entries(200)))


class Harness:
    def __init__(self, directory: Any = None, streams: list[dict[str, Any]] | None = None, fail: list[Exception] | None = None, schema: str | None = None,
                 start: bool = True, store_kwargs: dict[str, Any] | None = None, **env: str) -> None:
        self.now = 1_000_000.0
        self.skew = 0.0
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.fail = list(fail or [])
        self.mails: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []      # (channel WITH secret as handed to the transport, payload, kwargs)
        self.email_fail: list[Exception] = []
        self.email_detail = "Accepted"
        self.streams = streams if streams is not None else []
        self.schema = schema or f"nt_test_{uuid.uuid4().hex[:10]}"
        self.cfg = make_cfg(self.schema, **env)
        self.store = PgStore(DB_URL, self.schema, app_name=f"nt-test-{self.schema}", **(store_kwargs or {}))
        self.store.migrate()
        self.kube = FakeKube()
        self.kube.make_secret(NS, self.cfg.secret_name)
        self.webhooks = WebhookSecrets(self.kube, NS, self.cfg.secret_name)
        self.svc = SettingsService(self.cfg, self.store, self.webhooks, send=self.send, clock=lambda: self.now, send_email=self.send_email)
        self.metrics = Metrics()
        self.secrets = SecretCache(self.webhooks, lambda: self.now, min_refresh_s=0.0)
        self.feeds = types.SimpleNamespace(streams=lambda: self.streams, legacy_age=lambda: 0.0, kv_synced=True, last_streams={})
        self.alarms, self.health = FakeSource(), FakeSource()
        self.sources = {"alarm": self.alarms, "health": self.health}
        self.dispatcher = Dispatcher(self.cfg, self.store, self.sources, self.feeds, self.secrets, self.metrics, lambda: self.now, self.make_sender)
        self.notifier = Notifier(self)
        self.alarm_id = 0
        self.sender: Sender | None = None
        if start:
            self.dispatcher.takeover()
            self.sender = self.dispatcher.sender

    # ------------------------------------------------------------------ wiring
    def make_sender(self, epoch: int) -> Sender:
        return ManualSender(self.cfg, self.store, self.secrets, epoch, self.metrics, send=self.send, clock=lambda: self.now + self.skew, send_email=self.send_email)

    def send(self, url: str, payload: dict[str, Any] | None, timeout: float = 10) -> str:
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append((url, payload))
        return "ok"

    def send_email(self, channel: dict[str, Any], payload: dict[str, Any], **kwargs: Any) -> str:
        if self.email_fail:
            raise self.email_fail.pop(0)
        self.mails.append((channel, payload, kwargs))
        return self.email_detail

    # ------------------------------------------------------------------ driving
    def drain_outbox(self) -> None:
        """Run the senders to completion without threads. Waits for retries by moving the SENDER clock only, and never moves it back so completion times stay ordered (the monolith's unthreaded mode retries at once)."""
        assert self.sender is not None
        for _ in range(100):
            work = False
            for cid in self.store.queued_channels():
                handled, wait = self.sender.process(cid)
                if handled:
                    work = True
                elif wait > 0 and wait < 3600:
                    self.skew += wait
                    work = True
            if not work:
                break

    def tick(self, seconds: float = 0.0) -> None:
        self.now += seconds
        self.dispatcher.step()
        self.drain_outbox()

    def alarm(self, stream: str = "hbo", priority: int = 1, code: str = "CC_error", message: str = "CC discontinuity", pid: int | None = 256) -> None:
        self.alarm_id += 1
        self.alarms.push("si.v1.alarm.recorded", recorded(self.alarm_id, self.now, stream, priority, code, message, pid))

    def event(self, severity: str, code: str, message: str) -> None:
        self.health.push("si.v1.health.event", health_event(self.now, severity, code, message))

    def texts(self) -> list[str]:
        return [p["attachments"][0]["blocks"][0]["text"]["text"] for _, p in self.sent]

    def close(self) -> None:
        tzclock.set_zone(None)                                 # the zone is process global: never leak it into the next test
        try:
            self.store.drop_schema()
        finally:
            self.store.close()


class StackTest(unittest.TestCase):
    """Base class: `self.h` is a started Harness, dropped in tearDown."""
    harness_kwargs: dict[str, Any] = {}

    def setUp(self) -> None:
        self.h = Harness(**self.harness_kwargs)
        self.addCleanup(self.h.close)
