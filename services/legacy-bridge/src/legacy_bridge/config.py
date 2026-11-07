"""Environment configuration (BRIDGE_*)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"
TS_TABLES = ("metrics", "pid_metrics", "srt_metrics")      # 1.2.0 (cycle 9): bridged by `ts` per stream, see tstail.py


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("legacy-bridge")
    except Exception:
        return "0"


@dataclass(frozen=True)
class Config:
    db: str
    tables: tuple[str, ...]
    nats_url: str
    kv_bucket: str
    kv_key: str
    poll_s: float
    batch: int
    max_rows_per_pass: int
    start: str
    block: int
    http_port: int
    version: str
    test_exit_after_publish: bool
    resync_subject: str
    publish_timeout_s: float
    busy_timeout_ms: int
    tail_reset_margin_s: float
    max_sync_bytes: int
    ts_stream_limit: int = 2000          # 1.2.0: rows read per stream and pass in the ts-tail mode
    ts_mode: bool = False                # 1.2.0: BRIDGE_TABLES names the metrics tables

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        tables = tuple(t for t in re.split(r"[,\s]+", e.get("BRIDGE_TABLES", "alarms")) if t)
        start = e.get("BRIDGE_START", "latest")
        if start != "latest":
            # plan 9.0: no backfill. 'earliest' would publish legacy-core's whole table and needs the user's OK.
            raise ValueError("BRIDGE_START must be 'latest' (no backfill, plan 9.0)")
        ts_mode = any(t in TS_TABLES for t in tables)
        if ts_mode and not all(t in TS_TABLES for t in tables):
            raise ValueError(f"BRIDGE_TABLES must be either one of alarms/scte35 or a subset of {', '.join(TS_TABLES)}")
        block = int(e.get("BRIDGE_BLOCK", "1024"))
        if block != 1024:
            raise ValueError("BRIDGE_BLOCK must equal 1024: alarm-service digests are computed per 1,024 ids")
        kv_key = tables[0] if len(tables) == 1 else "alarms"      # the KV key is the table name (one table per process)
        default_resync = "si.v1.legacy.bridge.resync.metrics" if ts_mode else f"si.v1.legacy.bridge.resync.{kv_key}"
        return Config(
            db=e.get("BRIDGE_DB", "/var/lib/streamscope/streamscope.db"),
            tables=tables,
            nats_url=e.get("BRIDGE_NATS_URL", DEFAULT_NATS_URL),
            kv_bucket=e.get("BRIDGE_KV_BUCKET", "SI_LEGACY_BRIDGE"),
            kv_key=kv_key,
            poll_s=float(e.get("BRIDGE_POLL_S", "0.5")),
            batch=int(e.get("BRIDGE_BATCH", "1000")),
            max_rows_per_pass=int(e.get("BRIDGE_MAX_ROWS_PER_PASS", "5000")),
            start=start,
            block=block,
            http_port=int(e.get("BRIDGE_HTTP_PORT", "8080")),
            version=e.get("BRIDGE_VERSION") or _version(),
            test_exit_after_publish=e.get("BRIDGE_TEST_EXIT_AFTER_PUBLISH", "") not in ("", "0"),
            resync_subject=e.get("BRIDGE_RESYNC_SUBJECT") or default_resync,
            publish_timeout_s=float(e.get("BRIDGE_PUBLISH_TIMEOUT_S", "5")),
            busy_timeout_ms=int(e.get("BRIDGE_BUSY_TIMEOUT_MS", "2000")),
            tail_reset_margin_s=float(e.get("BRIDGE_TAIL_RESET_MARGIN_S", "5")),
            max_sync_bytes=int(e.get("BRIDGE_MAX_SYNC_BYTES", str(900_000))),
            ts_stream_limit=int(e.get("BRIDGE_TS_STREAM_LIMIT", "2000")),
            ts_mode=ts_mode,
        )
