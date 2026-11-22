"""Shared fixtures for the cycle 22 report tests: a temporary monolith Store and a small stand-in for MonitorManager."""
from __future__ import annotations

import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from streamscope.notify import Notifier
from streamscope.reporting.api import ReportService
from streamscope.store import Store

ROWCOLS = ("ts", "stream_id", "bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss",
           "pcr_interval_max_ms", "loss_ts_packets")


class FakeManager:
    def __init__(self, work: Path, streams: list[dict[str, Any]] | None = None, notifier: Notifier | None = None,
                 timezone: str = "America/New_York") -> None:
        self.settings = {"database": str(work / "streamscope.db"), "streams": streams or [], "timezone": timezone}
        self.store = Store(work / "streamscope.db")
        self.lock = threading.Lock()
        self.notifier = notifier or Notifier(work / "notifications.json", lambda: [], threaded=False)
        self.status: dict[str, str] = {}

    def streams(self) -> list[dict[str, Any]]:
        return [{"id": s["id"], "status": self.status.get(s["id"], "running" if s.get("enabled", True) else "disabled")}
                for s in self.settings["streams"]]


class Workdir:
    def __init__(self) -> None:
        self.path = Path(tempfile.mkdtemp(prefix="c22-"))

    def cleanup(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


def service(work: Path, streams: list[dict[str, Any]] | None = None, **kw: Any) -> tuple[FakeManager, ReportService]:
    m = FakeManager(work, streams, **kw)
    return m, ReportService(m)


def insert_rows(store: Store, rows: list[tuple]) -> None:
    """rows: (ts, stream_id, bitrate, cc, tei, sync, loss)"""
    with store.lock, store.db:
        store.db.executemany(
            f"INSERT INTO metrics({','.join(ROWCOLS)}) VALUES({','.join('?' * len(ROWCOLS))})",
            [(ts, sid, br, 0, cc, tei, sync, 0, 30.0, loss) for ts, sid, br, cc, tei, sync, loss in rows])


def stream(sid: str, enabled: bool = True, url: str = "udp://239.0.0.1:5000") -> dict[str, Any]:
    return {"id": sid, "name": sid.upper(), "url": url, "enabled": enabled}
