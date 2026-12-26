"""Test helpers: a legacy-shaped SQLite (WAL, same `alarms` DDL as streamscope/store.py:50-54), fake publisher, schema check."""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from legacy_bridge.config import Config
from legacy_bridge.envelopes import Message
from legacy_bridge.metrics import Metrics
from legacy_bridge.resync import ResyncQueue
from legacy_bridge.state import MemoryState
from legacy_bridge.tables import ALARMS, TableSpec
from legacy_bridge.tailer import Bridge

DDL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, stream_id TEXT NOT NULL,
    priority INTEGER NOT NULL, code TEXT NOT NULL, message TEXT NOT NULL,
    pid INTEGER, value REAL, acknowledged INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS alarms_stream_ts ON alarms(stream_id, ts);
CREATE TABLE IF NOT EXISTS metrics (
    ts REAL NOT NULL, stream_id TEXT NOT NULL, bitrate_bps REAL NOT NULL,
    packets INTEGER NOT NULL, cc_errors INTEGER NOT NULL, tei_errors INTEGER NOT NULL,
    sync_errors INTEGER NOT NULL, rtp_loss INTEGER NOT NULL, pcr_interval_max_ms REAL NOT NULL,
    iat_jitter_ms REAL, iat_max_ms REAL, df_ms REAL, mlr_pps REAL, loss_ts_packets REAL, pcr_oj_ms REAL, pcr_ac_ns REAL,
    pcr_drift_ppm REAL, rtp_jitter_ms REAL, receiver_lag_ms REAL, sample_interval_s REAL, socket_drops REAL,
    socket_drops_total REAL, telemetry_drops REAL, receiver_cpu_percent REAL, receiver_rss_bytes REAL
);
CREATE INDEX IF NOT EXISTS metrics_stream_ts ON metrics(stream_id, ts);
CREATE TABLE IF NOT EXISTS pid_metrics (ts REAL NOT NULL, stream_id TEXT NOT NULL, pid INTEGER NOT NULL, bitrate REAL NOT NULL);
CREATE INDEX IF NOT EXISTS pid_metrics_stream_ts ON pid_metrics(stream_id, ts);
CREATE TABLE IF NOT EXISTS srt_metrics (
    ts REAL NOT NULL, stream_id TEXT NOT NULL, samples INTEGER NOT NULL,
    rtt_sum REAL NOT NULL, rtt_n INTEGER NOT NULL, rtt_min REAL, rtt_max REAL,
    buffer_sum REAL NOT NULL, latency_sum REAL NOT NULL, rate_sum REAL NOT NULL,
    packets_unique INTEGER NOT NULL, packets_lost INTEGER NOT NULL,
    packets_dropped INTEGER NOT NULL, packets_retransmitted INTEGER NOT NULL,
    packets_belated INTEGER NOT NULL, PRIMARY KEY(stream_id, ts)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, severity TEXT NOT NULL, source TEXT NOT NULL, code TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS scte35 (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, stream_id TEXT NOT NULL,
    command TEXT NOT NULL, event_id INTEGER, pts_time INTEGER, data TEXT NOT NULL
);
"""


class LegacyDb:
    """The 'monolith side': a writer connection, like Store.alarm()."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(tempfile.mkdtemp(prefix="lb-legacy-")) / "streamscope.db"
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.executescript(DDL)
        self.now = 1_000.0

    def alarm(self, stream_id="S1", priority=2, code="NO_SIGNAL", message="m", pid=None, value=None, ts=None) -> int:
        ts = ts if ts is not None else self.now
        self.now = max(self.now, ts) + 0.001
        cur = self.db.execute("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)",
                              (ts, stream_id, priority, code, message, pid, value))
        self.db.commit()
        return cur.lastrowid

    def scte35(self, stream_id="S1", event=None, ts=None, command=None, event_id=None, pts_time=None, data=None) -> int:
        """Like Store.scte35: command/event_id/pts_time come from the event unless given; data = json.dumps(event)."""
        ts = ts if ts is not None else self.now
        event = event if event is not None else {"timestamp": ts, "command": "time_signal", "pid": 1010, "summary": {"event_id": 7, "pts_time": 90000}}
        self.now = max(self.now, ts) + 0.001
        summary = event.get("summary", {})
        cur = self.db.execute("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?)",
                              (ts, stream_id, command or event.get("command", "unknown"),
                               event_id if event_id is not None else summary.get("event_id"),
                               pts_time if pts_time is not None else summary.get("pts_time"),
                               data if data is not None else json.dumps(event)))
        self.db.commit()
        return cur.lastrowid

    def event(self, severity="warning", source="disk", code="DISK_LOW", message="Captures volume: 8% free", ts=None) -> int:
        """Like Store.event (store.py:288)."""
        ts = ts if ts is not None else self.now
        self.now = max(self.now, ts) + 0.001
        cur = self.db.execute("INSERT INTO events(ts,severity,source,code,message) VALUES(?,?,?,?,?)", (ts, severity, source, code, message))
        self.db.commit()
        return cur.lastrowid

    def metric(self, stream_id="S1", ts=None, bitrate=1_000_000.0, **extra) -> None:
        """Like Store.metric: the 9 fixed columns plus NETWORK_COLUMNS (None unless given)."""
        from legacy_bridge.tstail import NETWORK_COLUMNS
        ts = ts if ts is not None else self.now
        self.now = max(self.now, ts) + 0.001
        values = [ts, stream_id, bitrate, 7, 0, 0, 0, 0, 12.5, *[extra.get(c) for c in NETWORK_COLUMNS]]
        columns = ["ts", "stream_id", "bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss",
                   "pcr_interval_max_ms", *NETWORK_COLUMNS]     # named, as Store.metric does: later columns stay null
        self.db.execute(f"INSERT INTO metrics({','.join(columns)}) VALUES({','.join('?' * len(values))})", values)
        self.db.commit()

    def pids(self, stream_id="S1", ts=None, rates=None) -> None:
        ts = ts if ts is not None else self.now
        self.now = max(self.now, ts) + 0.001
        self.db.executemany("INSERT INTO pid_metrics VALUES(?,?,?,?)", [(ts, stream_id, p, r) for p, r in (rates or {256: 1000.5, 257: 99.0}).items()])
        self.db.commit()

    def srt(self, stream_id="S1", minute=960.0, rtt=20.0, lost=0) -> None:
        """Like Store.srt_metric for one point of the minute starting at `minute` (the same upsert)."""
        self.db.execute(
            "INSERT INTO srt_metrics VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(stream_id,ts) DO UPDATE SET samples=samples+1,"
            "rtt_sum=rtt_sum+excluded.rtt_sum,rtt_n=rtt_n+excluded.rtt_n,rtt_min=MIN(rtt_min,excluded.rtt_min),rtt_max=MAX(rtt_max,excluded.rtt_max),"
            "buffer_sum=buffer_sum+excluded.buffer_sum,latency_sum=latency_sum+excluded.latency_sum,rate_sum=rate_sum+excluded.rate_sum,"
            "packets_unique=packets_unique+excluded.packets_unique,packets_lost=packets_lost+excluded.packets_lost,"
            "packets_dropped=packets_dropped+excluded.packets_dropped,packets_retransmitted=packets_retransmitted+excluded.packets_retransmitted,"
            "packets_belated=packets_belated+excluded.packets_belated",
            (minute, stream_id, 1, rtt, 1, rtt, rtt, 120.0, 120.0, 5.0, 1000, lost, 0, 0, 0))
        self.db.commit()

    def delete(self, where: str, *params: Any, table: str = "alarms") -> None:
        self.db.execute(f"DELETE FROM {table} WHERE {where}", params)
        self.db.commit()

    def rows(self) -> list[tuple]:
        return self.db.execute("SELECT id, ts, stream_id, priority, code, message, pid, value, acknowledged FROM alarms ORDER BY id").fetchall()


class FakePublisher:
    def __init__(self) -> None:
        self.messages: list[Message] = []
        self.fail: Exception | None = None
        self.seen: set[str] = set()
        self.calls = 0

    def publish(self, messages: list[Message]) -> None:
        self.calls += 1
        if self.fail:
            raise self.fail
        self.messages.extend(messages)

    def unique(self) -> list[Message]:
        """What a stream with a duplicate window would keep: first message per Nats-Msg-Id."""
        out, seen = [], set()
        for m in self.messages:
            if m.msg_id not in seen:
                seen.add(m.msg_id)
                out.append(m)
        return out

    def subjects(self, name: str) -> list[Message]:
        return [m for m in self.messages if m.subject == name]


class Clock:
    def __init__(self, t: float = 1_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def make_cfg(db: Path, **env: str) -> Config:
    e = {"BRIDGE_DB": str(db), "BRIDGE_VERSION": "1.0.0-test"}
    e.update(env)
    return Config.from_env(e)


def make_bridge(legacy: LegacyDb, clock: Clock | None = None, states: MemoryState | None = None, pub: FakePublisher | None = None,
                exits: list | None = None, spec: TableSpec = ALARMS, **env: str):
    clock = clock or Clock(legacy.now)
    states, pub = states or MemoryState(), pub or FakePublisher()
    exits = exits if exits is not None else []

    def exit_fn(code: int) -> None:
        exits.append(code)
        raise SystemExit(code)

    bridge = Bridge(make_cfg(legacy.path, **env), spec, pub, states, ResyncQueue(), Metrics("bridge_"), clock, exit_fn)
    return bridge, pub, states, clock


def check_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """The JSON Schema subset used by api/events/*.schema.json: type, const, enum, required, properties, items, pattern, minItems."""
    import re
    errors: list[str] = []
    types = {"string": str, "integer": int, "number": (int, float), "object": dict, "array": list, "boolean": bool, "null": type(None)}
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        ok = any(isinstance(instance, types[n]) and not (n in ("integer", "number") and isinstance(instance, bool)) for n in names)
        if not ok:
            return [f"{path}: expected {names}, got {type(instance).__name__}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in enum")
    if "pattern" in schema and isinstance(instance, str) and not re.search(schema["pattern"], instance):
        errors.append(f"{path}: {instance!r} does not match {schema['pattern']}")
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing {key}")
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                errors += check_schema(instance[key], sub, f"{path}.{key}")
    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            errors.append(f"{path}: too few items")
        if "items" in schema:
            for i, item in enumerate(instance):
                errors += check_schema(item, schema["items"], f"{path}[{i}]")
    return errors


def load_schema(name: str) -> dict[str, Any]:
    here = Path(__file__).resolve().parent.parent / "api" / "events" / name
    return json.loads(here.read_text())
