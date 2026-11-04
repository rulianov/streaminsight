"""Shared test helpers (no cluster, no PostgreSQL: a fake Kubernetes API, real sockets only where noted)."""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from source_registry import log as reg_log
from source_registry.config import Config
from source_registry.follower import Follower
from source_registry.informer import Informer, SourceCache
from source_registry.metrics import Metrics

from .fake_kube import FakeKube

reg_log.QUIET = True
NS = "streaminsight-ingest"


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"{what} did not become true within {timeout}s")


def stream(source_id: str, **extra: Any) -> dict[str, Any]:
    base = {"id": source_id, "name": source_id.upper(), "url": "udp://127.0.0.1:47001", "enabled": False}
    return {**base, **extra}


def write_config(path: Path, streams: list[dict[str, Any]], extra: dict[str, Any] | None = None) -> None:
    payload = {"capture_dir": "/tmp/c", "database": "/tmp/t.db", **(extra or {}), "streams": streams}
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(payload, indent=2) + "\n")
    tmp.replace(path)


def make_cfg(config_path: str = "", **kw: Any) -> Config:
    return replace(Config(), namespace=NS, config_path=config_path, poll_s=0.02, mirror_wait_s=2.0, pod_name="test-pod", version="test", **kw)


class Rig:
    """Fake API server + informer (running) + follower over a config file in a temp directory."""

    def __init__(self, streams: list[dict[str, Any]] | None = None, **cfg_kw: Any) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "config.json"
        write_config(self.path, streams or [])
        self.kube = FakeKube()
        self.cfg = make_cfg(str(self.path), **cfg_kw)
        self.cache = SourceCache()
        self.informer = Informer(self.kube, NS, self.cache, backoff_s=0.01, watch_timeout_s=30)
        self.informer.start()
        assert self.informer.wait_synced(5)
        self.metrics = Metrics()
        self.follower = Follower(self.kube, self.cache, self.cfg, self.metrics)

    def write(self, streams: list[dict[str, Any]], **extra: Any) -> None:
        write_config(self.path, streams, extra)

    def settle(self) -> None:
        """The informer caught up with every write made so far."""
        target = self.kube.rv
        wait_until(lambda: all(
            int(o["metadata"]["resourceVersion"]) <= target for o in self.cache.objects()) and
            {o["metadata"]["name"]: o["metadata"]["resourceVersion"] for o in self.cache.objects()} ==
            self.kube.snapshot_rvs(NS), what="informer catch-up")

    def close(self) -> None:
        self.informer.stop()
        self.dir.cleanup()
