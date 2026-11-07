"""`python -m legacy_bridge` (a single role: the tailer)."""
from __future__ import annotations

import signal
import sqlite3
import sys
import threading
from typing import Any

from .config import Config
from .log import log


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        print("usage: python -m legacy_bridge", file=sys.stderr)
        return 2
    if sqlite3.sqlite_version_info < (3, 22, 0):
        # read-only WAL access needs 3.22.0 (https://www.sqlite.org/wal.html section 5)
        print(f"sqlite {sqlite3.sqlite_version} is older than 3.22.0", file=sys.stderr)
        return 3
    cfg = Config.from_env()
    from . import http as bridge_http
    from .metrics import Metrics
    from .nats_io import KvState, NatsIO
    from .resync import ResyncQueue, reply_for
    from .tables import spec_for
    from .tailer import Bridge

    metrics = Metrics("bridge_")
    io = NatsIO(cfg.nats_url, publish_timeout=cfg.publish_timeout_s)
    on_resync = None
    if cfg.status_mode:                     # 1.3.0 (cycle 10): legacy /api/status -> KV SOURCE_STATE, no SQLite, no resync
        from .status import KubeCrs, LegacyStatus, StatusBridge
        bridge: Any = StatusBridge(cfg, io, LegacyStatus(cfg.status_url, cfg.status_timeout_s), KubeCrs(cfg.cr_namespace), metrics)
    elif cfg.ts_mode:                         # 1.2.0 (cycle 9): metrics, pid_metrics, srt_metrics in one process
        from .state import TsState
        from .tstail import TsBridge, TsResyncQueue, ts_reply_for
        ts_queue = TsResyncQueue()
        bridge = TsBridge(cfg, io, {t: KvState(io, cfg.kv_bucket, t, TsState) for t in cfg.tables}, ts_queue, metrics)
        on_resync = lambda raw: ts_reply_for(raw, ts_queue, cfg.tables, bridge.window_start_ts)       # noqa: E731
    else:
        if len(cfg.tables) != 1:
            print("a bridge process handles exactly one table (BRIDGE_TABLES=alarms or scte35)", file=sys.stderr)
            return 2
        spec = spec_for(cfg.tables[0])
        resyncs = ResyncQueue()
        bridge = Bridge(cfg, spec, io, KvState(io, cfg.kv_bucket, cfg.kv_key), resyncs, metrics)
        on_resync = lambda raw: reply_for(raw, resyncs, bridge.state.window_start_ts if bridge.state else 0.0)[0]      # noqa: E731
    bridge.started_at = bridge.clock()
    httpd = bridge_http.serve(bridge, metrics, cfg.http_port)
    stop = threading.Event()

    def on_signal(_signum: int, _frame: object) -> None:
        log("bridge.stopping")
        stop.set()                      # SIGTERM finishes the current pass

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log("bridge.starting", db=cfg.db, tables=list(cfg.tables), sqlite=sqlite3.sqlite_version, nats=cfg.nats_url)
    while not stop.is_set():                    # NATS may not be reachable yet: keep trying, stay alive
        try:
            io.connect()
            if on_resync is not None:
                io.subscribe(cfg.resync_subject, on_resync)
            break
        except Exception as exc:
            log("nats.unavailable", level="warning", error=str(exc)[:200])
            stop.wait(2.0)
    bridge.run_forever(stop)
    httpd.shutdown()
    io.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
