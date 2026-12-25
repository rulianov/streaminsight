"""Live adapters: the "workers" of the copied HistoryManager (design 1.3). The record owner of a source (legacy-core or the probe) answers the
last-hour slice of /bitrates and the live part of /srt; the merge with stored rows is the verbatim manager code.

The adapters return exactly what the owner's own process would have produced for the copied calls, so the final JSON equals legacy's:
- `bitrate_history(seconds)` -> the live dict (resolution_s, samples, names, other_pids) without the keys the manager adds itself;
- `pid_names()` -> {int: name} in the owner's order;
- `srt_report()` -> the owner's report; its history/since/until/resolution_s/window keys are overwritten in place by the copied code.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

from .config import ORIGIN_PROBE, Config
from .http_client import HttpClient, Unavailable
from .log import log
from .metrics import Metrics

NOT_RUNNING = "input is not running"
UNAVAILABLE = "live source is unavailable; try again"


class UpstreamError(Exception):
    """An owner's non-200 answer, relayed verbatim (status, body, content type)."""

    def __init__(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        super().__init__(f"upstream answered {status}")
        self.status, self.body, self.content_type = status, body, content_type


def _names(raw: Any) -> dict[int, str]:
    out: dict[Any, str] = {}
    for k, v in (raw or {}).items():
        try:
            out[int(k)] = v
        except (TypeError, ValueError):
            out[k] = v
    return out


def empty_live(names: dict[int, str]) -> dict[str, Any]:
    """condense_pids([], names, 1) as JSON-shaped data: what a worker without samples returns."""
    return {"resolution_s": 1, "samples": [], "names": {str(k): v for k, v in names.items()}, "other_pids": []}


class LegacyWorker:
    def __init__(self, sources: "LiveSources", stream_id: str, item: dict[str, Any]) -> None:
        self.src, self.stream_id, self.item = sources, stream_id, item

    def bitrate_history(self, seconds: int) -> dict[str, Any]:
        now = time.time()
        since = max(now - seconds, now - 3595)              # legacy answers from its in-memory history only for since >= now - 3600
        target = f"/api/streams/{quote(self.stream_id, safe='')}/bitrates?since={since!r}&until={now!r}"
        try:
            status, _, body = self.src.legacy.request("GET", target, read_timeout=self.src.cfg.live_timeout_s)
            if status != 200:
                raise Unavailable(f"legacy-core answered {status}")
            live = json.loads(body)
        except (Unavailable, ValueError) as exc:
            self.src.error("legacy", "bitrate_history", exc)
            return empty_live(self.pid_names())
        if live.get("resolution_s") != 1:                    # legacy has no worker for it: no live samples
            return empty_live(self.pid_names())
        live["samples"] = [s for s in live.get("samples", []) if not s.get("stored")]
        for key in ("since", "until", "stored_samples"):
            live.pop(key, None)
        return live

    def pid_names(self) -> dict[int, str]:
        return _names(self.item.get("pid_names"))

    def srt_report(self) -> dict[str, Any]:
        target = f"/api/streams/{quote(self.stream_id, safe='')}/srt"
        try:
            status, headers, body = self.src.legacy.request("GET", target, read_timeout=self.src.cfg.live_timeout_s)
        except Unavailable as exc:
            self.src.error("legacy", "srt_report", exc)
            raise UpstreamError(503, json.dumps({"error": UNAVAILABLE}, separators=(",", ":")).encode()) from exc
        if status != 200:
            raise UpstreamError(status, body, headers.get("Content-Type", "application/json"))
        return json.loads(body)


class ProbeWorker:
    def __init__(self, sources: "LiveSources", stream_id: str, state: dict[str, Any]) -> None:
        self.src, self.stream_id, self.state = sources, stream_id, state

    def _call(self, verb: str, args: dict[str, Any]) -> tuple[int, bytes]:
        target = f"/v1/probe/{quote(self.stream_id, safe='')}/{verb}"
        return self.src.probe.request("POST", target, json.dumps({"args": args}).encode(), read_timeout=self.src.cfg.live_timeout_s)[::2]

    def bitrate_history(self, seconds: int) -> dict[str, Any]:
        try:
            status, body = self._call("bitrate_history", {"seconds": int(seconds)})
            if status != 200:
                raise Unavailable(f"probe-gateway answered {status}")
            return json.loads(body)
        except (Unavailable, ValueError) as exc:
            self.src.error("probe", "bitrate_history", exc)
            return empty_live(self.pid_names())

    def bitrate_buckets(self, seconds: int, step: int) -> dict[str, Any]:
        """As bitrate_history, but the probe condenses to `step` first (an older probe ignores it and sends samples).
        A failed call gives no live data: the columns then come from the stored minutes."""
        try:
            status, body = self._call("bitrate_history", {"seconds": int(seconds), "step": int(step)})
            if status != 200:
                raise Unavailable(f"probe-gateway answered {status}")
            return json.loads(body)
        except (Unavailable, ValueError) as exc:
            self.src.error("probe", "bitrate_history", exc)
            return empty_live(self.pid_names())

    def pid_names(self) -> dict[int, str]:
        return _names(self.state.get("pid_names"))

    def srt_report(self) -> dict[str, Any]:
        try:
            status, body = self._call("srt_report", {})
        except Unavailable as exc:
            self.src.error("probe", "srt_report", exc)
            raise UpstreamError(503, json.dumps({"error": UNAVAILABLE}, separators=(",", ":")).encode()) from exc
        if status in (404, 409):
            raise ValueError(NOT_RUNNING)
        if status != 200:
            raise UpstreamError(status, body)
        return json.loads(body)


class LiveSources:
    """`get(stream_id)` -> a worker adapter or None, as `MonitorManager.workers.get`."""

    def __init__(self, cfg: Config, store: Any, legacy: HttpClient | None, probe: HttpClient | None, metrics: Metrics,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.store, self.legacy, self.probe, self.metrics, self.clock = cfg, store, legacy, probe, metrics, clock
        self.lock = threading.Lock()
        self._status: tuple[float, dict[str, dict[str, Any]] | None] = (0.0, None)
        self._probe_state: dict[str, tuple[float, dict[str, Any] | None]] = {}

    def error(self, owner: str, call: str, exc: BaseException) -> None:
        self.metrics.inc(f'live_adapter_errors_total{{owner="{owner}",call="{call}"}}')
        log("live.error", level="warning", owner=owner, call=call, error=str(exc)[:200])

    def owner(self, stream_id: str) -> str:
        origin, ts = self.store.record_owner(stream_id)
        if origin == ORIGIN_PROBE and ts is not None and self.clock() - ts < self.cfg.probe_fresh_s:
            return "probe"
        return "legacy"

    def get(self, stream_id: str) -> Any:
        if self.owner(stream_id) == "probe" and self.probe is not None:
            state = self._probe_exists(stream_id)
            return ProbeWorker(self, stream_id, state) if state is not None else None
        if self.legacy is None:
            return None
        item = self._legacy_items().get(stream_id)
        # legacy lists a source without a worker as a synthetic item (status "restarting"/"disabled", no pid_names): no live data, stored branch
        if item is None or item.get("enabled") is False or "pid_names" not in item:
            return None
        return LegacyWorker(self, stream_id, item)

    def _legacy_items(self) -> dict[str, dict[str, Any]]:
        with self.lock:                               # single flight per pod
            at, items = self._status
            if items is not None and self.clock() - at < self.cfg.status_cache_s:
                return items
            try:
                status, _, body = self.legacy.request("GET", "/api/status", read_timeout=self.cfg.live_timeout_s)
                if status != 200:
                    raise Unavailable(f"legacy-core answered {status}")
                items = {s["id"]: s for s in json.loads(body).get("streams", []) if isinstance(s, dict) and "id" in s}
            except (Unavailable, ValueError, KeyError) as exc:
                self.error("legacy", "status", exc)
                items = {}
            self._status = (self.clock(), items)
            return items

    def _probe_exists(self, stream_id: str) -> dict[str, Any] | None:
        with self.lock:
            at, state = self._probe_state.get(stream_id, (0.0, None))
            if self.clock() - at < self.cfg.status_cache_s:
                return state
        try:
            target = f"/v1/probe/{quote(stream_id, safe='')}/state"
            status, _, body = self.probe.request("POST", target, b'{"args":{}}', read_timeout=self.cfg.live_timeout_s)
            state = json.loads(body) if status == 200 else None
            if status not in (200, 404, 409):
                raise Unavailable(f"probe-gateway answered {status}")
        except (Unavailable, ValueError) as exc:
            self.error("probe", "state", exc)
            state = None
        with self.lock:
            self._probe_state[stream_id] = (self.clock(), state)
        return state
