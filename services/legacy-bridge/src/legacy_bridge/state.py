"""Bridge state: {window_start_ts, cursor_id, cursor_ts} in NATS KV bucket SI_LEGACY_BRIDGE, key `alarms`, written with a
revision check (CAS). A revision conflict means a second bridge is running: the caller exits 1."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Protocol


@dataclass(frozen=True)
class State:
    window_start_ts: float
    cursor_id: int
    cursor_ts: float

    def dumps(self) -> bytes:
        return json.dumps(asdict(self), separators=(",", ":")).encode()

    @staticmethod
    def loads(raw: bytes) -> "State":
        d = json.loads(raw)
        return State(float(d["window_start_ts"]), int(d["cursor_id"]), float(d["cursor_ts"]))


@dataclass(frozen=True)
class TsState:
    """1.2.0 (ts-tail tables): one KV key per table. cursors: stream_id -> ts of the last row handled (metrics, pid_metrics) or the
    first minute that may still change (srt_metrics). A stream without a cursor starts at window_start_ts."""
    window_start_ts: float
    cursors: dict

    def dumps(self) -> bytes:
        return json.dumps({"window_start_ts": self.window_start_ts, "cursors": self.cursors}, separators=(",", ":")).encode()

    @staticmethod
    def loads(raw: bytes) -> "TsState":
        d = json.loads(raw)
        return TsState(float(d["window_start_ts"]), {str(k): float(v) for k, v in d.get("cursors", {}).items()})


class RevisionConflict(Exception):
    """Another bridge wrote the key (or created it first)."""


class StateStore(Protocol):
    def load(self) -> tuple[State, int] | None: ...
    def create(self, state: State) -> int: ...
    def update(self, state: State, revision: int) -> int: ...      # State or TsState (1.2.0)


class MemoryState:
    """Test double with the same CAS semantics as the KV bucket."""

    def __init__(self) -> None:
        self.state: State | None = None
        self.revision = 0
        self.writes = 0

    def load(self) -> tuple[State, int] | None:
        return (self.state, self.revision) if self.state else None

    def create(self, state: State) -> int:
        if self.state is not None:
            raise RevisionConflict("exists")
        self.state, self.revision, self.writes = state, 1, self.writes + 1
        return self.revision

    def update(self, state: State, revision: int) -> int:
        if revision != self.revision:
            raise RevisionConflict(f"revision {revision} != {self.revision}")
        self.state, self.revision, self.writes = state, self.revision + 1, self.writes + 1
        return self.revision
