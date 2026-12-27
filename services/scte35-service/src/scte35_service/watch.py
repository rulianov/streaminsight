"""Ad marker supervision (2.7.0): the rules of `streamscope.scte35_watch` over PostgreSQL, run by the ingest pod every 5 s.

Settings come from source-registry `/api/channel-markers`, channel states from health-service `/api/status`; a look is skipped when
a needed call fails or while the ingest is behind (a marker not yet stored is not a missing one). An advisory lock keeps one writer
during a rollout. Each alarm is published as si.alarm.raised with an id made from its occurrence, before the state is saved:
a stop in between publishes the same id again, which alarm-service stores once.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from streamscope import incidents, scte35_watch

from .config import Config
from .log import log
from .store import PgStore

SUBJECT = "si.v1.alarm.raised"
LOCK = "scte35-service:watch"
MAX_LAG_S = 60.0            # ingest further behind than this (or its status older than 30 s): do not judge
STATUS_STALE_S = 30.0


class PgWatch:
    """The store of `scte35_watch.tick`. `publish(subject, data, message_id)` returns only when the event is stored in the stream."""

    def __init__(self, store: PgStore, publish: Callable[[str, bytes, str], None], version: str) -> None:
        self.store, self.publish, self.version = store, publish, version

    @contextmanager
    def locked(self) -> Iterator[bool]:
        with self.store._conn() as conn, conn.transaction():
            yield conn.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", (LOCK,)).fetchone()[0]

    def load(self) -> dict[str, dict[str, Any]]:
        return self.store.watch_states()

    def events(self, stream_id: str, since: float) -> list[dict[str, Any]]:
        with self.store._conn() as conn:
            rows = conn.execute("SELECT id, ts, data FROM scte35 WHERE stream_id=%s AND ts >= %s ORDER BY ts DESC, id LIMIT %s",
                                (stream_id, since, scte35_watch.MAX_EVENTS)).fetchall()
        out = []
        for row_id, ts, text in rows:
            try:
                out.append({"id": row_id, "ts": ts, "data": json.loads(text)})
            except ValueError:
                pass                                # a legacy row that is not JSON: not a readable marker
        return out

    def commit(self, stream_id: str, state: dict[str, Any], alarms: list[dict[str, Any]]) -> None:
        for alarm in alarms:
            self._raise(stream_id, alarm)
        with self.store._conn() as conn:
            conn.execute("INSERT INTO scte35_watch (stream_id, data) VALUES (%s, %s) "
                         "ON CONFLICT (stream_id) DO UPDATE SET data=excluded.data", (stream_id, json.dumps(state)))

    def delete(self, stream_id: str) -> None:
        with self.store._conn() as conn:
            conn.execute("DELETE FROM scte35_watch WHERE stream_id=%s", (stream_id,))

    def _raise(self, stream_id: str, alarm: dict[str, Any]) -> None:
        key = f"scte35-watch/{stream_id}/{alarm['code']}/{alarm['occurrence']!r}"
        envelope = {"schema": "si.alarm.raised", "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)), "ts": alarm["at"],
                    "source_id": stream_id, "producer": f"scte35-service@{self.version}",
                    "data": {"origin": "probe", "priority": scte35_watch.PRIORITY, "code": alarm["code"], "message": alarm["text"],
                             "pid": None, "value": None, "shadow": False}}
        self.publish(SUBJECT, json.dumps(envelope, separators=(",", ":")).encode(), key)


def fetch(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def behind(store: PgStore, now: float) -> bool:
    status = json.loads(store.get_meta("ingest_status") or "{}")
    return bool(status) and (now - status.get("updated", 0) > STATUS_STALE_S or (status.get("ingest_lag_s") or 0) > MAX_LAG_S)


def look(watch: PgWatch, cfg: Config, now: float, get: Callable[[str], Any] = fetch) -> bool:
    """One round; False when it was skipped. A failed call raises, so nothing is judged on half of the information."""
    with watch.locked() as mine:
        if not mine or behind(watch.store, now):
            return False
        markers = get(cfg.registry_url.rstrip("/") + "/api/channel-markers")["markers"]
        channels = {}
        if markers:
            streams = get(cfg.health_url.rstrip("/") + "/api/status?lite=1")["streams"]
            channels = {c["id"]: c for c in incidents.channels_from_status(streams)}
        scte35_watch.tick(watch, markers, channels, now)
    return True


def run(watch: PgWatch, cfg: Config, stop: threading.Event) -> None:
    failing = False
    while not stop.wait(scte35_watch.INTERVAL_S):
        try:
            look(watch, cfg, time.time())
            failing = False
        except Exception as exc:                    # noqa: BLE001  never take the ingest down
            if not failing:
                log("watch.failed", level="warning", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            failing = True
