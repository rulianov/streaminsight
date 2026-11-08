"""Failure visibility (1.0.2): per-channel delivery results, the dead letter, and the overall state.

state: `ok` | `degraded` (at least one dead or failed delivery waits in the dead letter) | `failing` (every enabled channel that has ever delivered or failed has failed its LAST
terminal delivery: nothing reaches anybody; the heartbeat stops too, Q3). Error texts are scrubbed of URLs and secrets before they are stored or shown."""
from __future__ import annotations

import re
from typing import Any

from .log import clean
from .store import PgStore

URL = re.compile(r"https?://\S+")


def safe_error(text: str) -> str:
    """No webhook URL, no token: registered secrets are replaced, then any remaining URL, then the length is capped."""
    return URL.sub("<url>", clean(str(text))).strip()[:300]


def alarm_ids(item_keys: list[str]) -> list[int]:
    out = []
    for key in item_keys or []:
        parts = key.split(":")
        if len(parts) >= 2 and parts[0] == "a" and parts[1].isdigit():
            out.append(int(parts[1]))
    return out


def summarize(store: PgStore, settings_cfg: dict[str, Any], now: float) -> dict[str, Any]:
    stats = {r[0]: r for r in store.q("SELECT channel_id, sent, failed, last_ok, last_error, last_error_at, consecutive_failures FROM channel_stats")}
    dead = {r[0]: (int(r[1]), r[2]) for r in store.q(
        "SELECT channel_id, count(*), min(finished_at) FROM deliveries WHERE state IN ('dead', 'failed') GROUP BY channel_id")}
    channels: dict[str, Any] = {}
    seen = set()
    for c in settings_cfg.get("channels", []):
        seen.add(c["id"])
        channels[c["id"]] = _channel(c["id"], c["name"], c["type"], bool(c["enabled"]), stats.get(c["id"]), dead.get(c["id"]), now)
    for cid in set(stats) | set(dead):                    # a channel that was deleted but still has history or dead letters
        if cid not in seen:
            channels[cid] = _channel(cid, "(deleted)", "", False, stats.get(cid), dead.get(cid), now)
    count = sum(v["dead_letter"]["count"] for v in channels.values())
    oldest = min((v["dead_letter"]["oldest_at"] for v in channels.values() if v["dead_letter"]["oldest_at"] is not None), default=None)
    active = [v for v in channels.values() if v["enabled"] and (v["last_success_at"] or v["last_failure_at"])]
    failing = bool(settings_cfg.get("enabled")) and bool(active) and all(v["consecutive_failures"] >= 1 for v in active)
    state = "failing" if failing else "degraded" if count else "ok"
    return {"state": state, "dead_letter": {"count": count, "oldest_at": oldest}, "channels": channels,
            "message": {"ok": "", "degraded": f"{count} notification(s) could not be delivered", "failing": "no enabled destination is receiving notifications"}[state]}


def _channel(cid: str, name: str, kind: str, enabled: bool, s: Any, d: Any, now: float) -> dict[str, Any]:
    sent, failed, last_ok, err, err_at, consecutive = (int(s[1]), int(s[2]), s[3], s[4], s[5], int(s[6])) if s else (0, 0, None, None, None, 0)
    return {"name": name, "type": kind, "enabled": enabled, "sent": sent, "failed": failed, "last_success_at": last_ok, "last_failure_at": err_at,
            "last_error": safe_error(err) if err and consecutive else "", "consecutive_failures": consecutive,
            "last_success_age_s": round(now - last_ok, 1) if last_ok else None,
            "dead_letter": {"count": d[0] if d else 0, "oldest_at": d[1] if d else None}}


def refresh_metrics(store: PgStore, settings_cfg: dict[str, Any], metrics: Any, now: float) -> dict[str, Any]:
    """Gauges computed from PostgreSQL at scrape time, so every replica (leader or standby) exports the same values."""
    s = summarize(store, settings_cfg, now)
    metrics.set("dead_letter_depth", s["dead_letter"]["count"])
    metrics.set("dead_letter_oldest_age_seconds", now - s["dead_letter"]["oldest_at"] if s["dead_letter"]["oldest_at"] else 0)
    metrics.set("notifications_degraded", 1 if s["state"] == "degraded" else 0)
    metrics.set("notifications_failing", 1 if s["state"] == "failing" else 0)
    for cid, c in s["channels"].items():
        metrics.set("notifications_failed_total", c["failed"], channel=cid)
        metrics.set("notifications_consecutive_failures", c["consecutive_failures"], channel=cid)
        if c["last_success_age_s"] is not None:
            metrics.set("last_success_age_seconds", c["last_success_age_s"], channel=cid)
    return s
