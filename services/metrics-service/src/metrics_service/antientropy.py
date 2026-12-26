"""Anti-entropy, service side (design 3.3). Digests of the legacy-origin rows per (stream, hour) are sent to the bridge on the core NATS
subject `si.v1.legacy.bridge.resync.metrics`; it answers with `si.v1.telemetry.sync` parts (through the stream, in order) for every block
that differs. Recent blocks (last 2 h) every `anti_entropy_s`; all blocks above the floor once per `anti_entropy_all_s`, one (table, stream)
per request so that no read transaction in legacy's SQLite exceeds a fraction of a second. Runs in the writer, only while its backlog is small."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable

from .config import Config
from .log import log
from .metrics import Metrics

TABLES = ("metrics", "pid_metrics", "srt_metrics")
RECENT_S = 2 * 3600
UPTO_MARGIN_S = 10.0
SRT_FINAL_S = 120


def build_request(table: str, digest: dict[tuple[str, int], tuple[int, int]], floor_ts: float, upto_ts: float, streams: list[str] | None,
                  request_id: str | None = None) -> dict[str, Any]:
    return {"request_id": request_id or uuid.uuid4().hex, "table": table, "floor_ts": floor_ts, "upto_ts": upto_ts, "streams": streams,
            "digest": [[s, h, c, v] for (s, h), (c, v) in sorted(digest.items())]}


class AntiEntropy:
    def __init__(self, cfg: Config, store: Any, source: Any, metrics: Metrics, clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.store, self.source, self.metrics, self.clock = cfg, store, source, metrics, clock
        self.last_recent = 0.0
        self.last_full = 0.0
        self.rotation = 0

    def upto(self, table: str, now: float) -> float:
        return float(int((now - SRT_FINAL_S) // 60) * 60) if table == "srt_metrics" else now - UPTO_MARGIN_S

    def floor(self, table: str, now: float, recent: bool) -> float:
        window = float(self.store.window_starts().get(table, 0.0))
        if table == "srt_metrics":
            window = float(int(window // 60) * 60)
        if recent:
            return max(window, now - RECENT_S)
        base = now - (self.cfg.raw_retention_hours * 3600 if table == "metrics" else self.cfg.retention_days * 86400)
        if table == "metrics":
            raw = self.store.raw_floor()
            base = max(base, raw) if raw > 0 else base
        return max(window, base)

    def tick(self, force: bool = False) -> None:
        if not force and self.cfg.anti_entropy_s <= 0:      # 0 = off (an installation without legacy has nobody to compare with)
            return
        now = self.clock()
        if force or now - self.last_recent >= self.cfg.anti_entropy_s:
            self.last_recent = now
            for table in TABLES:
                self.run(table, None, recent=True)
        pairs = [(t, s) for t in TABLES for s in self.store.source_ids()] if self.cfg.anti_entropy_all_s > 0 else []
        if pairs and now - self.last_full >= max(10.0, self.cfg.anti_entropy_all_s / len(pairs)):
            self.last_full = now
            table, sid = pairs[self.rotation % len(pairs)]
            self.rotation += 1
            self.run(table, [sid], recent=False)

    def run(self, table: str, streams: list[str] | None, recent: bool) -> bool:
        """-> True when the bridge accepted the request."""
        started = time.monotonic()
        now = self.clock()
        floor_, upto = self.floor(table, now, recent), self.upto(table, now)
        if upto <= floor_:
            return True
        digest = self.store.digest(table, floor_, upto, streams)
        request = build_request(table, digest, floor_, upto, streams)
        try:
            raw = self.source.request(self.cfg.resync_subject, json.dumps(request, separators=(",", ":")).encode(), 5.0)
            reply = json.loads(raw)
        except Exception as exc:                  # no responders (bridge down) or timeout: try again next period
            self.metrics.inc("antientropy_failures_total")
            log("antientropy.failed", level="warning", table=table, error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return False
        if not isinstance(reply, dict) or not reply.get("accepted"):
            self.metrics.inc("antientropy_failures_total")
            log("antientropy.rejected", level="warning", table=table, reply=str(reply)[:200])
            return False
        window = reply.get("window_start_ts")
        if isinstance(window, (int, float)) and window > 0:
            self.store.set_window_start(table, float(window))
        self.metrics.inc("antientropy_requests_total")
        self.metrics.observe("antientropy_digest_seconds", time.monotonic() - started)
        log("antientropy.requested", request_id=request["request_id"], table=table, blocks=len(digest), floor_ts=floor_, recent=recent)
        return True
