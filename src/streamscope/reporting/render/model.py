"""Format-neutral table model and value formatting shared by HTML, CSV and XLSX.

A report builds `Table` objects once; `html.table()`, `tables.to_csv()` and `tables.to_xlsx()` all render the same object, so
the formats cannot disagree. Values stay raw (numbers, epoch seconds) in the model; each format decides how to show them.

Column kinds and the value they expect:

    text      any value, shown with str()
    int       integer
    float     number, `digits` decimals
    pct       percent as a number 0..100 (99.95 means 99.95 %), `digits` decimals; XLSX stores the fraction with a % format
    duration  seconds (number); HTML H:MM:SS (days as "2 d 03:04:05"); CSV seconds; XLSX Excel time [h]:mm:ss
    datetime  epoch seconds (UTC); shown in the report zone; CSV adds a "<label> (epoch)" column
    bool      truthy/falsy, shown yes/no

None, NaN and infinities are "no value": a dash in HTML, an empty cell in CSV and XLSX.
"""
from __future__ import annotations

import datetime as _dt
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

KINDS = ("text", "int", "float", "pct", "duration", "datetime", "bool")
STATUSES = ("ok", "warn", "bad", "unknown", "neutral")
DASH = "–"


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    kind: str = "text"
    digits: int = 2
    unit: str = ""  # shown in the HTML header and the CSV/XLSX header as "label (unit)"
    width: int = 0  # XLSX column width in characters; 0 = estimated

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown column kind {self.kind!r}")
        if not 0 <= self.digits <= 9:
            raise ValueError("digits must be 0..9")

    @property
    def heading(self) -> str:
        return f"{self.label} ({self.unit})" if self.unit else self.label

    @property
    def numeric(self) -> bool:
        return self.kind in ("int", "float", "pct", "duration")


@dataclass(frozen=True)
class Cell:
    """A value with an optional status (colours the HTML cell, adds a label for colour-blind readers) and display text.

    `display` replaces the formatted value in HTML only; CSV and XLSX always get the raw value."""

    value: Any
    status: str = ""
    display: str | None = None

    def __post_init__(self) -> None:
        if self.status and self.status not in STATUSES:
            raise ValueError(f"unknown status {self.status!r}")


@dataclass
class Table:
    """`name` is the CSV file stem and the XLSX sheet name (sanitised by the writers); `title` is the HTML caption.

    `rows` are mappings (looked up by column key) or sequences (by position). A value may be a `Cell`."""

    name: str
    columns: Sequence[Column]
    rows: Iterable[Mapping[str, Any] | Sequence[Any]]
    title: str = ""
    note: str = ""  # shown under the HTML table
    freeze: bool = True
    _cached: list | None = field(default=None, repr=False, compare=False)

    def materialised(self) -> list[list[Any]]:
        """Rows as lists aligned with `columns` (generators are consumed once and cached)."""
        if self._cached is None:
            out = []
            keys = [c.key for c in self.columns]
            for row in self.rows:
                if isinstance(row, Mapping):
                    out.append([row.get(k) for k in keys])
                else:
                    seq = list(row)
                    if len(seq) != len(keys):
                        raise ValueError(f"table {self.name!r}: row has {len(seq)} values for {len(keys)} columns")
                    out.append(seq)
            self._cached = out
        return self._cached


def kv_table(name: str, pairs: Iterable[tuple[str, Any]], title: str = "", key_label: str = "Item",
             value_label: str = "Value") -> Table:
    """Two-column table for summaries and definitions (values formatted as text)."""
    return Table(name, [Column("k", key_label), Column("v", value_label)], [[k, v] for k, v in pairs], title=title)


_UNSAFE_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def clean_text(text: str) -> str:
    """Replace C0 controls and bidi embedding/override/isolate characters with U+FFFD: a user-supplied name cannot
    visually reorder the text around it (or break XML/PDF output)."""
    return _UNSAFE_CHARS.sub("\ufffd", text)


def raw(value: Any) -> Any:
    """The value inside a Cell, with NaN/inf mapped to None."""
    if isinstance(value, Cell):
        value = value.value
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def zone(name: str | None) -> _dt.tzinfo:
    """ZoneInfo for an IANA name; None or "" or "UTC" is UTC. Unknown names raise ValueError."""
    if not name or name == "UTC":
        return _dt.timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown time zone {name!r}") from exc


def local_dt(epoch: float, tz: str | _dt.tzinfo | None) -> _dt.datetime:
    tzinfo = tz if isinstance(tz, _dt.tzinfo) else zone(tz)
    return _dt.datetime.fromtimestamp(float(epoch), tz=_dt.timezone.utc).astimezone(tzinfo)


def iso_local(epoch: float, tz: str | _dt.tzinfo | None) -> str:
    """2026-11-21T22:24:00-05:00 (seconds precision)."""
    return local_dt(epoch, tz).replace(microsecond=0).isoformat()


def fmt_datetime(epoch: float, tz: str | _dt.tzinfo | None, seconds: bool = True) -> str:
    return local_dt(epoch, tz).strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def fmt_duration(seconds: float) -> str:
    neg = seconds < 0
    total = int(round(abs(seconds)))
    days, rest = divmod(total, 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    text = f"{days} d {h:02d}:{m:02d}:{s:02d}" if days else f"{h}:{m:02d}:{s:02d}"
    return "-" + text if neg else text


def fmt_number(value: float, digits: int) -> str:
    return f"{value:,.{digits}f}"


def format_value(value: Any, column: Column, tz: str | _dt.tzinfo | None = None) -> str:
    """Human text for HTML (and for text cells of CSV). Never raises on odd input: falls back to str()."""
    value = raw(value)
    if value is None or value == "":
        return DASH
    try:
        if column.kind == "int":
            return f"{int(value):,}"
        if column.kind == "float":
            return fmt_number(float(value), column.digits)
        if column.kind == "pct":
            return fmt_number(float(value), column.digits) + " %"
        if column.kind == "duration":
            return fmt_duration(float(value))
        if column.kind == "datetime":
            return fmt_datetime(float(value), tz)
        if column.kind == "bool":
            return "yes" if value else "no"
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)
    return str(value)
