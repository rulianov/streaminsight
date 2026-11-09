"""Test harness: the service stack (PostgreSQL store, runtime, API context) with fake Kubernetes, NATS publisher and clock.
Needs a scratch PostgreSQL: HS_TEST_DB_URL=postgresql://user@host:port/db (each test uses its own schema `hs_test_*`, dropped afterwards). The tests refuse
to open a connection to a non-loopback host unless HS_TEST_ALLOW_REMOTE=1 (a scratch database in the cluster)."""
from __future__ import annotations

import json
import os
import unittest
import uuid
from typing import Any
from urllib.parse import urlsplit

from health_service.alarms import AlarmSource
from health_service.api import Context
from health_service.config import Config
from health_service.kubecache import KubeCache
from health_service.maintenance import Cleaner
from health_service.metrics import Metrics
from health_service.nodes import NodeCache
from health_service.runtime import Runtime
from health_service.selection import SourceFeed
from health_service.store import PgStore
from health_service.tz import TimezoneProvider

from .fakes import FakeKube, FakePublisher, Owners

DB_URL = os.environ.get("HS_TEST_DB_URL", "")
needs_db = unittest.skipUnless(DB_URL, "set HS_TEST_DB_URL to a scratch PostgreSQL")
if DB_URL and urlsplit(DB_URL).hostname not in ("127.0.0.1", "localhost", "::1") and os.environ.get("HS_TEST_ALLOW_REMOTE") != "1":
    raise SystemExit("HS_TEST_DB_URL must be a loopback host (set HS_TEST_ALLOW_REMOTE=1 for a scratch database in the cluster)")

NS = "streaminsight-ingest"
T0 = 1_762_700_000.0


class Clock:
    def __init__(self, t: float = T0 + 1000) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def enc(doc: Any) -> bytes:
    return json.dumps(doc).encode()


def key_of(node: str) -> str:
    import re
    return re.sub(r"[^-_a-zA-Z0-9]", "_", node)


class Stack:
    """One health-service replica on a scratch schema. `activate()` takes the Lease and becomes leader (no background threads: the tests drive `tick`)."""

    def __init__(self, schema: str | None = None, pod: str = "pod-a", clock: Clock | None = None, kube: FakeKube | None = None, store: PgStore | None = None,
                 env: dict[str, str] | None = None) -> None:
        self.schema = schema or "hs_test_" + uuid.uuid4().hex[:10]
        base = {"HS_DB_URL": DB_URL, "HS_DB_SCHEMA": self.schema, "POD_NAME": pod, "POD_NAMESPACE": NS, "HS_NATS_URL": "", "HS_SERVER_TIMEZONE": "America/New_York",
                "HS_DISKS": "[]", "HS_PRODUCT_VERSION": "9.9.9"}
        base.update(env or {})
        self.cfg = Config.from_env(base)
        self.clock = clock or Clock()
        self.owns_store = store is None
        self.store = store or PgStore(DB_URL, self.schema, pool_max=5, pool_api=2, timeout_s=2.0, app_name=f"hs-test-{pod}")
        if store is None:
            self.store.migrate("shadow")
        self.kube = kube or FakeKube()
        self.metrics, self.nodes, self.feed, self.kcache = Metrics(), NodeCache(clock=self.clock), SourceFeed(clock=self.clock), KubeCache(clock=self.clock)
        self.pub = FakePublisher()
        self.tz = TimezoneProvider("", "America/New_York", clock=self.clock)
        self.lost: list[str] = []
        self.runtime = Runtime(self.cfg, self.store, self.kube, self.metrics, self.nodes, self.feed, self.kcache, self.pub, self.tz, None, self.clock,
                               on_lost=self.lost.append, start_threads=False)
        self.owners = Owners()
        self.alarm_rows: list[dict[str, Any]] | None = []
        self.api_ctx: Context | None = None

    # ------------------------------------------------------------------ driving
    def activate(self) -> None:
        assert self.runtime.elector.try_acquire_or_renew()
        self.runtime._activate()
        assert self.runtime.active, "activation failed"

    def put(self, value: dict[str, Any]) -> None:
        self.nodes.on_entry(key_of(value["node"]), enc(value))

    def put_pods(self, doc: dict[str, Any]) -> None:
        self.nodes.on_entry(key_of(doc["node"]) + ".pods", enc(doc))

    def sample(self, value: dict[str, Any]) -> bool:
        """Deliver one node value and run one tick; True when the engine processed it."""
        self.put(value)
        before = self.metrics.get("health_samples_total")
        self.runtime.tick()
        return self.metrics.get("health_samples_total") > before

    def events(self, **kw: Any) -> list[dict[str, Any]]:
        return self.store.qd("SELECT id, ts, node, severity, source, code, message, origin FROM events ORDER BY id")

    def codes(self) -> list[str]:
        return [e["code"] for e in self.events()]

    def sync_kube(self) -> None:
        self.kcache.set_nodes(self.kube.list_nodes())
        self.kcache.set_pods([p for ns in self.cfg.app_namespaces for p in self.kube.list_pods(ns)])
        self.kcache.set_crs(self.kube.list_livesources(self.cfg.ingest_namespace))

    def context(self) -> Context:
        class Proc:
            started = 0.0

            def read(self) -> dict[str, Any]:
                return {"cpu_percent": 1.0, "rss_bytes": 2, "threads": 3, "pid": 4}
        alarms = AlarmSource("http://alarm", clock=self.clock, fetch=lambda b, p, t: self._alarm(), ttl_s=0.0)
        self.api_ctx = Context(self.cfg, self.store, self.runtime, self.metrics, self.nodes, self.feed, self.kcache, alarms, Cleaner(self.cfg, self.store, self.clock, self.owners),
                               self.tz, None, Proc(), lambda: 0, self.clock, ready=lambda: [])
        return self.api_ctx

    def _alarm(self) -> Any:
        from health_service.httpc import Unavailable
        if self.alarm_rows is None:
            raise Unavailable("down")
        return {"items": self.alarm_rows}

    def close(self) -> None:
        if self.owns_store:
            try:
                self.store.drop_schema()
            finally:
                self.store.close()
