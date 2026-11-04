"""Table specs: the tailer is generic, cycle 8 adds `scte35` by values (design section 6). Only `alarms` is wired in cycle 7."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[str, ...]           # SELECT list, in the order the envelope carries them
    key: str = "id"                    # INTEGER PRIMARY KEY (rowid)
    ts: str = "ts"
    raised_subject: str = ""
    sync_subject: str = ""
    schema_raised: str = ""
    schema_sync: str = ""
    msg_prefix: str = ""               # Nats-Msg-Id: <msg_prefix>/<id>/<repr(ts)>

    @property
    def select(self) -> str:
        return ", ".join(self.columns)


ALARMS = TableSpec(
    name="alarms",
    columns=("id", "ts", "stream_id", "priority", "code", "message", "pid", "value", "acknowledged"),
    raised_subject="si.v1.alarm.raised",
    sync_subject="si.v1.alarm.sync",
    schema_raised="si.alarm.raised",
    schema_sync="si.alarm.sync",
    msg_prefix="legacy-core/alarms",
)

TABLES = {"alarms": ALARMS}


def spec_for(name: str) -> TableSpec:
    if name not in TABLES:
        raise ValueError(f"table {name!r} is not bridged in this release (supported: {', '.join(TABLES)})")
    return TABLES[name]
