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

from . import crmap

A_ENGINE = "streaminsight.io/engine"
A_RECORD = "streaminsight.io/record"
INTERNAL_KEYS = ("pod", "pod_uid", "node", "boot", "cr_name", "shadow", "active", "published_at", "engine_hint", "origin", "polled_at", "producer",
                 "cgroup", "publisher_drops", "probe_meta_failures", "analysis_failures", "truncated")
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


class SourceFeed:
    """KV `SOURCE_STATE` (latest value per CR name) and `SI_LEGACY_BRIDGE/status`, filled by the KV watch on every replica."""

    def __init__(self, clock: Callable[[], float] = time.time, feed_stale_s: float = 10.0, probe_stale_s: float = 10.0) -> None:
        self.clock, self.feed_stale_s, self.probe_stale_s = clock, feed_stale_s, probe_stale_s
        self._lock = threading.RLock()
        self.state: dict[str, dict[str, Any]] = {}
        self.bridge: dict[str, Any] | None = None
        self.synced = False

    def on_state(self, key: str, value: dict[str, Any] | None) -> None:
        with self._lock:
            if value is None:
                self.state.pop(key, None)
            elif isinstance(value, dict):
                self.state[key] = value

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
        entry = feed.entry(meta["name"])
        row: dict[str, Any] = {"name": meta["name"], "id": sid, "enabled": enabled, "engine": ann.get(A_ENGINE), "record": ann.get(A_RECORD),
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
