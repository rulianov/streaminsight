"""Duck-typed MonitorManager (design 2.1): the UNMODIFIED legacy config methods run on a registry-owned state.

`validate_stream`, `save_stream`, `import_streams`, `set_enabled` and `delete_stream` are taken unbound from
streamscope.monitor.MonitorManager. Everything they touch is provided here: `settings`, `workers`, `lock`, `_write_config`,
`_start_worker`. A manager lives for ONE request (built from the cache), so a failed request leaves no residue.
"""
from __future__ import annotations

import threading
from typing import Any, Protocol

from streamscope.monitor import MonitorManager, StreamConfig, public_config
from dataclasses import asdict

from .crmap import saved


class Writer(Protocol):
    def apply(self, streams: list[dict[str, Any]]) -> None: ...


class NullWriter:
    """Mirror mode / shadow runs: the result is compared, nothing is written."""

    def apply(self, streams: list[dict[str, Any]]) -> None:
        return None


class StubWorker:
    """What legacy answers immediately after a save (receiver.py:219 snapshot plus state()'s extra keys)."""
    recording = None
    trigger = None

    def __init__(self, config: StreamConfig) -> None:
        self.config = config

    def state(self) -> dict[str, Any]:
        return {**public_config(asdict(self.config)), "status": "starting", "recording": None, "trigger": None, "metrics": {},
                "receiver_pid": None, "receiver_restarts": 0, "telemetry_error": "", "snapshot_age_s": 0.0}

    def stop(self) -> None:
        return None

    def join(self, timeout: float | None = None) -> None:
        return None


class RegistryManager:
    validate_stream = MonitorManager.validate_stream
    save_stream = MonitorManager.save_stream
    import_streams = MonitorManager.import_streams
    set_enabled = MonitorManager.set_enabled
    delete_stream = MonitorManager.delete_stream

    def __init__(self, streams: list[dict[str, Any]], writer: Writer | None = None) -> None:
        # `streams`: full legacy dicts in legacy order; a saved passphrase is the Saved placeholder
        self.settings: dict[str, Any] = {"streams": [dict(item) for item in streams]}
        self.workers: dict[str, Any] = {}
        self.lock = threading.Lock()
        self._writer: Writer = writer or NullWriter()

    @classmethod
    def from_cache(cls, cache: Any, writer: Writer | None = None) -> "RegistryManager":
        return cls(cache.legacy_dicts(saved), writer)

    def _write_config(self) -> None:
        self._writer.apply(self.settings["streams"])

    def _start_worker(self, config: StreamConfig) -> None:
        self.workers[config.id] = StubWorker(config)
