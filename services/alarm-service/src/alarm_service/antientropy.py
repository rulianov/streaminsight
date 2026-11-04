"""Anti-entropy, service side (design 3.4): send the per-block digest to the bridge; the bridge answers with `sync` messages
(through the stream, in order) for every mismatched block. Runs in the ingest pod every AL_ANTI_ENTROPY_S, immediately on a
gap / stream reset / POST /v1/admin/resync, and only while the ingest backlog is small."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable

from .config import Config
from .log import log
from .metrics import Metrics


def build_request(digest: dict[int, tuple[int, int]], floor_ts: float, upto_id: int, applied_seq: int, request_id: str | None = None) -> dict[str, Any]:
    return {"request_id": request_id or uuid.uuid4().hex, "floor_ts": floor_ts, "upto_id": upto_id, "applied_seq": applied_seq,
            "digest": {str(b): [c, s] for b, (c, s) in sorted(digest.items())}}


class AntiEntropy:
    def __init__(self, cfg: Config, store: Any, source: Any, metrics: Metrics, clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.store, self.source, self.metrics, self.clock = cfg, store, source, metrics, clock

    def floor(self) -> float:
        """max(window_start_ts, now - retention): both sides compare only rows at or above it."""
        window = float(self.store.get_meta("window_start_ts") or 0.0)
        return max(window, self.clock() - self.cfg.retention_days * 86400)

    def run(self) -> bool:
        """-> True when the bridge accepted the request."""
        started = time.monotonic()
        floor = self.floor()
        digest, upto = self.store.digest(floor)
        request = build_request(digest, floor, upto, self.store.last_seq())
        try:
            raw = self.source.request(self.cfg.resync_subject, json.dumps(request, separators=(",", ":")).encode(), 5.0)
            reply = json.loads(raw)
        except Exception as exc:                  # no responders (bridge down) or timeout: try again next period
            self.metrics.inc("antientropy_failures_total")
            log("antientropy.failed", level="warning", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return False
        if not isinstance(reply, dict) or not reply.get("accepted"):
            self.metrics.inc("antientropy_failures_total")
            log("antientropy.rejected", level="warning", reply=str(reply)[:200])
            return False
        if isinstance(reply.get("window_start_ts"), (int, float)) and reply["window_start_ts"] > 0:
            self.store.set_meta("window_start_ts", repr(float(reply["window_start_ts"])))
        self.store.set_meta("last_antientropy_at", repr(self.clock()))
        self.metrics.inc("antientropy_requests_total")
        self.metrics.observe("antientropy_digest_seconds", time.monotonic() - started)
        log("antientropy.requested", request_id=request["request_id"], blocks=len(digest), upto_id=upto, floor_ts=floor)
        return True
