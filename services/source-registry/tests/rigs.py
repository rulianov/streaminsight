"""Whole-service rigs: registry API + fake API server (+ a real legacy stand-in and the follower in mirror mode)."""
from __future__ import annotations

import threading
from dataclasses import replace
from http.server import ThreadingHTTPServer
from typing import Any

from source_registry.api import Context, FollowerState, make_handler
from source_registry.follower import Follower
from source_registry.informer import Informer, SourceCache
from source_registry.metrics import Metrics
from source_registry.mirror import LegacyClient
from source_registry.writer import CrWriter

from .fake_kube import FakeKube
from .helpers import NS, make_cfg, wait_until
from .legacy_harness import Legacy


class _Base:
    server: ThreadingHTTPServer

    def serve(self, ctx: Context) -> None:
        self.ctx = ctx
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(ctx))
        self.server.daemon_threads = True
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class MirrorRig(_Base):
    """legacy (behind) + follower + registry in mirror mode, and `direct`: a second identical legacy as the reference."""

    def __init__(self, streams: list[dict[str, Any]], follower_running: bool = True, **cfg_kw: Any) -> None:
        self.legacy = Legacy(streams)
        self.direct = Legacy(streams)
        self.kube = FakeKube()
        self.cfg = make_cfg(str(self.legacy.path), legacy_url=self.legacy.url, mode="mirror", **cfg_kw)
        self.metrics = Metrics()
        self.cache = SourceCache()
        self.informer = Informer(self.kube, NS, self.cache, backoff_s=0.01, watch_timeout_s=30)
        self.informer.start()
        self.follower = Follower(self.kube, self.cache, self.cfg, self.metrics)
        self.follower.acquire_lease(wait_s=2)
        self.follower_thread: threading.Thread | None = None
        if follower_running:
            self.start_follower()
        self.serve(Context(cfg=self.cfg, cache=self.cache, legacy=LegacyClient(self.cfg.legacy_url), metrics=self.metrics,
                           informer=self.informer, kube=self.kube, follower=FollowerState(self.kube, self.cfg)))
        wait_until(lambda: len(self.cache) == len(streams), what="seed")

    def start_follower(self) -> None:
        self.follower._stop.clear()
        self.follower_thread = threading.Thread(target=self.follower.run_forever, daemon=True)
        self.follower_thread.start()

    def stop_follower(self) -> None:
        self.follower.stop()
        if self.follower_thread:
            self.follower_thread.join(timeout=5)

    def close(self) -> None:
        self.stop_follower()
        self.server.shutdown()
        self.server.server_close()
        self.informer.stop()
        self.legacy.close()
        self.direct.close()


class PrimaryRig(_Base):
    """registry in primary mode: the CRs are the store; a legacy stand-in only serves as the reference answers."""

    def __init__(self, streams: list[dict[str, Any]] | None = None, with_reference: bool = False, **cfg_kw: Any) -> None:
        self.kube = FakeKube(user="system:serviceaccount:streaminsight-staging:source-registry")
        self.cfg = make_cfg("", mode="primary", **cfg_kw)
        self.metrics = Metrics()
        self.cache = SourceCache()
        self.informer = Informer(self.kube, NS, self.cache, backoff_s=0.01, watch_timeout_s=30)
        self.informer.start()
        assert self.informer.wait_synced(5)
        self.writer = CrWriter(self.kube, self.cache, self.cfg, engine="probe")
        self.reference = Legacy(streams or []) if with_reference else None
        if streams:
            self.writer.apply(streams)
        self.serve(Context(cfg=self.cfg, cache=self.cache, legacy=LegacyClient("http://127.0.0.1:9"), metrics=self.metrics,
                           informer=self.informer, kube=self.kube, writer=self.writer))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.informer.stop()
        if self.reference:
            self.reference.close()
