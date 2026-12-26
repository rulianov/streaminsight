"""Live state of the configured sources (design 4.4, 7.1): the `/api/status` composition from LiveSource CRs and KV `SOURCE_STATE`.

`select` is a COPY of the notifier's per-source selection (notification_service.feeds.Feeds.streams, tests/test_selection.py compares them on a grid):
* `record=probe` (with `engine=probe`): the probe's entry (`engine_hint=probe`, `active`, not `shadow`, `published_at` fresh) -> "probe"; a missing or
  stale one -> "restarting" (legacy's state for a configured input without a worker);
* anything else: legacy is the record. The entry written by legacy-bridge-status (`engine_hint=legacy`, `polled_at`) while `SI_LEGACY_BRIDGE/status`
  is fresh -> "legacy"; otherwise "frozen". The notifier takes no decision while frozen; `/api/status` serves the last entry WITH its age (the
  UI shows "stale" after 5 s) and `restarting` only when there never was one.
Shadow probe pods (`SOURCE_STATE_SHADOW`) are never read here."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from streamscope import channel_settings, channel_status, service_info

from . import crmap

A_ENGINE = "streaminsight.io/engine"
A_RECORD = "streaminsight.io/record"
INTERNAL_KEYS = ("pod", "pod_uid", "node", "boot", "cr_name", "shadow", "active", "published_at", "engine_hint", "origin", "polled_at", "producer",
                 "cgroup", "publisher_drops", "probe_meta_failures", "analysis_failures", "detail")
# `truncated` is NOT internal (containers C3): it stays visible when the PID detail of an over-size state could not be merged back (detail missing,
# expired or from another publish), or when the detail itself was cut (pes_timing dropped above 900 KiB); after a full merge it is removed.
DETAIL_FIELDS = ("pid_packets", "pes_timing")
ERROR_WINDOW_S = 900.0               # the monolith's MonitorManager.ERROR_WINDOW_S (cycle 23 W4: cc_errors_15m, sync_errors_15m)
ERROR_COUNTERS = ("cc_errors", "sync_errors")
# The monolith's ProcessWorker.state (receiver.py): a "running" snapshot older than this is served as "unresponsive" (cycle 23 C1).
UNRESPONSIVE_S = 5.0
UNRESPONSIVE_ERROR = "Receiver status is stale; reception may be delayed"
# D-6 (cluster run of 1.0.0): `rcvbuf_bytes` is NOT internal. Legacy `/api/status` returns it per stream (monitor.py:1669, the granted SO_RCVBUF) and the UI's
# "Receive buffer" row (app.js:769) reads it; both producers carry it in the KV value (legacy-bridge copies the legacy item, probe-worker publishes its socket's value).


def select(cr: dict[str, Any], entry: dict[str, Any] | None, bridge_fresh: bool, now: float, probe_stale_s: float, feed_stale_s: float) -> str:
    ann = (cr.get("metadata") or {}).get("annotations") or {}
    if ann.get(A_RECORD) == "probe" and ann.get(A_ENGINE) == "probe":
        if entry and entry.get("engine_hint") == "probe" and entry.get("active") and not entry.get("shadow") \
                and now - float(entry.get("published_at") or 0.0) <= probe_stale_s:
            return "probe"
        return "restarting"
    polled = float((entry or {}).get("polled_at") or 0.0)
    if not bridge_fresh or not entry or entry.get("engine_hint") != "legacy" or now - polled > feed_stale_s:
        return "frozen"
    return "legacy"


def merge_detail(entry: dict[str, Any], detail: dict[str, Any] | None) -> dict[str, Any]:
    """Containers C3: a state value over 64 KiB carries `truncated` and a pointer `detail {bucket, key, published_at}`; its per-PID detail is in KV
    `SOURCE_DETAIL/<CR name>` ({cr_name, published_at, pid_names, metrics: {pid_packets, pes_timing}, truncated?}). Merge it back while its
    `published_at` equals the pointer's (a detail of another publish is never mixed in), as the monolith serves the full state."""
    pointer = entry.get("detail")
    if not entry.get("truncated") or not isinstance(pointer, dict) or not isinstance(detail, dict):
        return entry
    if detail.get("published_at") != pointer.get("published_at"):
        return entry
    merged = {**entry, "metrics": {**(entry.get("metrics") or {})}}
    if detail.get("pid_names") is not None:
        merged["pid_names"] = detail["pid_names"]
    for key in DETAIL_FIELDS:
        value = (detail.get("metrics") or {}).get(key)
        if value is not None:
            merged["metrics"][key] = value
    if detail.get("truncated"):
        merged["truncated"] = True                     # the detail itself was cut (pes_timing dropped): say so
    else:
        merged.pop("truncated", None)
    return merged


class ErrorWindows:
    """Per CR name: the cumulative `metrics.cc_errors` / `metrics.sync_errors` of the state values seen by this replica's KV watch, and their
    increase over the last 15 minutes with the monolith's `Store.error_windows` rule (the first sample of the window is the baseline; a value
    lower than the one before is a receiver restart and counts in full). In memory: after a restart the window covers the time since the start."""

    def __init__(self, window_s: float = ERROR_WINDOW_S) -> None:
        self.window_s = window_s
        self._lock = threading.Lock()
        self.samples: dict[str, list[tuple[float, int, int]]] = {}

    def add(self, key: str, ts: float, metrics: Any) -> None:
        if not isinstance(metrics, dict) or not any(c in metrics for c in ERROR_COUNTERS):
            return
        row = (float(ts), int(metrics.get("cc_errors") or 0), int(metrics.get("sync_errors") or 0))
        with self._lock:
            rows = self.samples.setdefault(key, [])
            if rows and row[0] <= rows[-1][0]:
                return                                 # the same publish seen again (or an older one)
            rows.append(row)
            cutoff = row[0] - self.window_s - 60.0
            while len(rows) > 1 and rows[0][0] < cutoff:
                rows.pop(0)

    def forget(self, key: str) -> None:
        with self._lock:
            self.samples.pop(key, None)

    def window(self, key: str, now: float) -> dict[str, int] | None:
        with self._lock:
            rows = [r for r in self.samples.get(key, ()) if r[0] >= now - self.window_s]
        if not rows:
            return None
        totals = dict.fromkeys(ERROR_COUNTERS, 0)
        previous = rows[0]
        for row in rows[1:]:
            for i, name in enumerate(ERROR_COUNTERS, 1):
                value, before = row[i], previous[i]
                totals[name] += value - before if value >= before else value
            previous = row
        return totals


class SourceFeed:
    """KV `SOURCE_STATE` (latest value per CR name), `SOURCE_DETAIL` (containers C3: PID detail of over-size states) and
    `SI_LEGACY_BRIDGE/status`, filled by the KV watch on every replica."""

    def __init__(self, clock: Callable[[], float] = time.time, feed_stale_s: float = 10.0, probe_stale_s: float = 10.0) -> None:
        self.clock, self.feed_stale_s, self.probe_stale_s = clock, feed_stale_s, probe_stale_s
        self._lock = threading.RLock()
        self.state: dict[str, dict[str, Any]] = {}
        self.detail: dict[str, dict[str, Any]] = {}
        self.bridge: dict[str, Any] | None = None
        self.synced = False
        self.errors = ErrorWindows()

    def on_state(self, key: str, value: dict[str, Any] | None) -> None:
        with self._lock:
            if value is None:
                self.state.pop(key, None)
                self.errors.forget(key)
            elif isinstance(value, dict):
                self.state[key] = value
                if not value.get("shadow"):
                    self.errors.add(key, float(value.get("published_at") or value.get("polled_at") or self.clock()), value.get("metrics"))

    def on_detail(self, key: str, value: dict[str, Any] | None) -> None:
        with self._lock:
            if isinstance(value, dict):
                self.detail[key] = value
            else:
                self.detail.pop(key, None)

    def on_bridge(self, value: dict[str, Any] | None) -> None:
        with self._lock:
            self.bridge = value if isinstance(value, dict) else None

    def bridge_fresh(self) -> bool:
        with self._lock:
            b = self.bridge
            return bool(b) and bool(b.get("ok")) and self.clock() - float(b.get("polled_at") or 0.0) <= self.feed_stale_s

    def entry(self, cr_name: str) -> dict[str, Any] | None:
        with self._lock:
            return self.state.get(cr_name)

    def merged_entry(self, cr_name: str) -> dict[str, Any] | None:
        """The state with its SOURCE_DETAIL merged back (C3)."""
        with self._lock:
            entry = self.state.get(cr_name)
            return merge_detail(entry, self.detail.get(cr_name)) if entry else entry

    def count(self) -> int:
        with self._lock:
            return len(self.state)


def snapshot_age(kind: str, entry: dict[str, Any], now: float) -> float | None:
    """Age of the receiver snapshot an entry carries, now (cycle 23 C1/C2). legacy-bridge copies legacy's `snapshot_age_s` at `polled_at`, so
    the age grows by the time since that poll; a probe entry is as old as its `published_at`. None when the entry has no time."""
    if kind == "probe" or entry.get("engine_hint") == "probe":
        published = entry.get("published_at")
        return max(0.0, now - float(published)) if isinstance(published, (int, float)) and not isinstance(published, bool) else None
    polled = entry.get("polled_at")
    if not isinstance(polled, (int, float)) or isinstance(polled, bool):
        return None
    base = entry.get("snapshot_age_s")
    base = float(base) if isinstance(base, (int, float)) and not isinstance(base, bool) else 0.0
    return max(0.0, base) + max(0.0, now - float(polled))


def cr_sort_key(cr: dict[str, Any]) -> tuple[float, str]:
    spec = cr.get("spec") or {}
    pos = spec.get("position")
    return (float(pos) if isinstance(pos, (int, float)) and not isinstance(pos, bool) else 1e18, cr["metadata"]["name"])


def channel(kind: str, item: dict[str, Any], now: float, planned: dict[str, Any] | None = None) -> dict[str, Any]:
    """The `channel` object (2.2.0) of one composed item; it replaces whatever a producer or legacy sent, because only the age at this moment
    says whether the data is current. A frozen entry whose age is unknown counts as not current (`derive` would take it as fresh)."""
    if kind == "frozen" and item.get("snapshot_age_s") is None:
        item = {**item, "status": "unresponsive"}
    return channel_status.derive(item, now, planned=planned)


def with_content(settings: str | None, item: dict[str, Any]) -> dict[str, Any]:
    """A copy of a composed item with `content.differences` (2.4.0): what differs from the expected state saved in the
    LiveSource's settings annotation (`settings`)."""
    out = dict(item)
    service_info.attach(out, channel_settings.decode(settings)[1].get("expected"))
    return out


def compose(crs: list[dict[str, Any]], feed: SourceFeed, now: float | None = None, include_shadow: bool = False) -> list[dict[str, Any]]:
    """One row per configured source in `spec.position` order: {name (CR), id, kind, enabled, public (the legacy `/api/status` item), full (item with the
    internal fields), engine, record, phase, reason}. Only CRs with a `sourceId`."""
    now = feed.clock() if now is None else now
    bridge_ok = feed.bridge_fresh()
    rows: list[dict[str, Any]] = []
    for cr in sorted(crs, key=cr_sort_key):
        spec = cr.get("spec") or {}
        sid = spec.get("sourceId")
        if not isinstance(sid, str) or not sid:
            continue
        meta = cr.get("metadata") or {}
        ann = meta.get("annotations") or {}
        enabled = spec.get("enabled", True) is not False
        status = cr.get("status") or {}
        base = crmap.public_config(spec)
        entry = feed.merged_entry(meta["name"])
        row: dict[str, Any] = {"settings": ann.get(channel_settings.ANNOTATION), "name": meta["name"], "id": sid, "instance": meta.get("uid"), "enabled": enabled, "engine": ann.get(A_ENGINE), "record": ann.get(A_RECORD),
                               "phase": status.get("phase"), "reason": status.get("reason"), "shadow": ann.get("streaminsight.io/shadow"),
                               "conditions": status.get("conditions") or [], "pod_name": status.get("podName"), "node_name": status.get("nodeName"),
                               "container_restarts": int((status.get("restarts") or {}).get("count") or 0)}
        if not enabled:
            row.update(kind="disabled", public={**base, "status": "disabled"}, full={**base, "status": "disabled"})
        else:
            kind = select(cr, entry, bridge_ok, now, feed.probe_stale_s, feed.feed_stale_s)
            row["kind"] = kind
            if kind in ("probe", "legacy") or (kind == "frozen" and entry and entry.get("engine_hint") == "legacy"):
                item = {**entry, "id": sid, "name": entry.get("name") or base["name"], "enabled": entry.get("enabled", True)}
                # C2: the UI widens its signal-loss threshold by the snapshot age; C1: a frozen legacy entry is "monitoring unresponsive",
                # as the monolith reports a stale receiver, not the "signal loss" its old last_packet_at would show.
                age = snapshot_age(kind, entry, now)
                if age is not None:
                    item["snapshot_age_s"] = round(age, 2)
                    if kind == "frozen" and age > UNRESPONSIVE_S and item.get("status") == "running":
                        item["status"] = "unresponsive"
                        item["error"] = UNRESPONSIVE_ERROR
                row.update(public={k: v for k, v in item.items() if k not in INTERNAL_KEYS}, full=item)
            else:
                last = entry.get("last_packet_at") if entry and entry.get("engine_hint") == "probe" else None
                pub = {**base, "status": "restarting"}
                if last is not None:
                    pub["last_packet_at"] = last
                row.update(public=pub, full=pub)
        rows.append(row)
    return rows
