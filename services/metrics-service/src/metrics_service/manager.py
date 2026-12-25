"""The part of MonitorManager that answers the history endpoints, COPIED VERBATIM from the baseline (streamscope 0.14.0, commit 1eab3b9,
src/streamscope/monitor.py: `bitrate_history`, `_worker`, `srt_report`). The merge of live and stored rows, the `round()` calls, the dict
order and the float summation order decide the JSON bytes, so the code is not reimplemented: tests/test_manager_verbatim.py compares the AST
of every method with the baseline's and fails on any difference.

`self.store` is the PostgreSQL `StoreAdapter` (store.PgStore); `self.workers.get(id)` returns a live adapter (live.py) or None.
"""
from __future__ import annotations

import time
from typing import Any

from streamscope import history
from streamscope.monitor import HISTORY_SECONDS, condense_pids


class HistoryManager:
    def __init__(self, store: Any, workers: Any) -> None:
        self.store = store
        self.workers = workers
        self.settings = {"access_log": False}          # read by ApiHandler.log_message

    def bitrate_history(self, stream_id: str, seconds: int, since: float | None = None,
                        until: float | None = None) -> dict[str, Any]:
        worker = self.workers.get(stream_id)
        now = time.time()
        until = until if until is not None else now
        since = since if since is not None else until - seconds
        resolution = max(60, int((until - since) / 900 / 60 + 0.999) * 60)
        if worker and since >= now - HISTORY_SECONDS:
            live = worker.bitrate_history(min(HISTORY_SECONDS, int(now - since) + 2))
            samples = [s for s in live["samples"] if since <= s["t"] <= until]
            # In-memory history restarts with the receiver; fill the earlier part from stored 1 s totals.
            start = samples[0]["t"] if samples else until
            stored = [
                {"t": row["t"], "ts": round(row["avg"]), "pids": {}, "stored": True}
                for row in self.store.bitrate_series(stream_id, since, min(start - 0.5, until), 1)
            ] if start - since > 2 else []
            live.update({"samples": stored + samples, "since": since, "until": until,
                         "stored_samples": len(stored)})
            return live
        rows = self.store.pid_rows(stream_id, since, until, resolution)
        samples: dict[float, dict[str, Any]] = {}
        for row in rows:
            item = samples.setdefault(row["ts"], {"t": row["ts"], "ts": 0, "pids": {}})
            item["pids"][row["pid"]] = round(row["bitrate"])
        # TS total comes from the 1 s table so a short outage still shows as the bucket minimum.
        for row in self.store.bitrate_series(stream_id, since, until, resolution):
            item = samples.setdefault(row["t"], {"t": row["t"], "pids": {}, "stored": True})
            item.update(ts=round(row["avg"]), ts_min=round(row["min"]), ts_max=round(row["max"]))
        for item in samples.values():
            item.setdefault("ts", sum(item["pids"].values()))
        result = condense_pids(
            sorted(samples.values(), key=lambda s: s["t"]),
            worker.pid_names() if worker else {},
            resolution,
        )
        result.update({"since": since, "until": until})
        return result

    def bitrate_columns(self, stream_id: str, since: float, until: float, step: float | None = None) -> dict[str, Any]:
        """Not copied: `?format=columns` is streamscope.history over this store. A probe condenses its history before replying."""
        worker = self.workers.get(stream_id)
        live = None
        if worker:
            live = getattr(worker, "bitrate_buckets", None) or (lambda seconds, _step: worker.bitrate_history(seconds))
        return history.bitrate_columns(self.store, stream_id, since, until, step, live,
                                       worker.pid_names() if worker else {}, time.time())

    def _worker(self, stream_id: str) -> ProcessWorker:
        worker = self.workers.get(stream_id)
        if not worker:
            raise ValueError("input is not running")
        return worker

    def srt_report(self, stream_id: str, since: float | None = None,
                   until: float | None = None) -> dict[str, Any]:
        report = self._worker(stream_id).srt_report()
        until = until if until is not None else time.time()
        since = since if since is not None else until - 900
        bucket = max(60, int((until - since) / 900 / 60 + 0.999) * 60)
        rows = self.store.srt_history(stream_id, since, until, bucket)
        totals = {key: sum(row[key] for row in rows) for key in (
            "packetsUnique", "packetsLost", "packetsDropped", "packetsRetransmitted", "packetsBelated")}
        received = totals["packetsUnique"] + totals["packetsLost"]
        rtts = [row for row in rows if row["rtt_ms"] is not None]
        rtt_samples = sum(row["rtt_samples"] for row in rtts)
        rtt = {"min": min((row["rtt_min_ms"] for row in rtts), default=None),
               "avg": sum(row["rtt_ms"] * row["rtt_samples"] for row in rtts) / rtt_samples if rtt_samples else None,
               "max": max((row["rtt_max_ms"] for row in rtts), default=None)}
        report.update({"history": rows, "since": since, "until": until, "resolution_s": bucket,
                   "window": {**totals, "rtt_ms": rtt, "loss_percent": totals["packetsLost"] * 100 / received if received else 0}})
        return report
