"""Pure functions: how a stored row is derived from an event.

`native_columns` follows Store.scte35 (store.py:338-352) plus SQLite's column affinity; `derive` computes the columns used by facets and /v1
with the VERBATIM legacy label function (streamscope.store.Store._scte_labels is called, not copied).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

from streamscope.store import Store

INT64_MIN, INT64_MAX = -(2 ** 63), 2 ** 63 - 1
INT32_MIN, INT32_MAX = -(2 ** 31), 2 ** 31 - 1


class BadValue(ValueError):
    """A value the monolith could not have stored either (or one PostgreSQL cannot hold). The caller skips the event."""


def clean_text(value: Any, name: str) -> str:
    """A str that PostgreSQL text can hold: no NUL and encodable as UTF-8 (a lone surrogate from a JSON \\ud800 is not)."""
    if not isinstance(value, str):
        raise BadValue(f"{name} must be a string")
    if "\x00" in value:
        raise BadValue(f"{name} contains NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BadValue(f"{name} is not valid UTF-8 text") from exc
    return value


def text_affinity(value: Any, name: str) -> str:
    """SQLite TEXT affinity for the NOT NULL `command`: numbers are stored as their text, NULL is a constraint error."""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (int, float)):
        return clean_text(str(value), name)
    return clean_text(value, name)


def int_affinity(value: Any) -> tuple[int | None, bool]:
    """SQLite INTEGER affinity for event_id / pts_time -> (value for bigint, mismatch).
    int stays, bool becomes 0/1, an integral float or an integer-looking string becomes an int. Anything else would be stored by
    SQLite with its own type, which a bigint column cannot hold: NULL and `mismatch=True` (logged and counted, never seen in practice)."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return int(value), False
    if isinstance(value, int):
        return (value, False) if INT64_MIN <= value <= INT64_MAX else (None, True)
    if isinstance(value, float):
        if math.isfinite(value) and value == int(value) and INT64_MIN <= int(value) <= INT64_MAX:
            return int(value), False
        return None, True
    if isinstance(value, str):
        try:
            number = int(value.strip())
        except ValueError:
            return None, True
        return (number, False) if INT64_MIN <= number <= INT64_MAX and value.strip() == str(number) else (None, True)
    return None, True


@dataclass(frozen=True)
class Derived:
    pid: int | None
    crc_ok: bool | None
    splice_immediate: bool | None
    out_of_network: bool | None
    seg_labels: list[str] = field(default_factory=list)
    exact: bool = True            # False: facets must parse `data` (pid not a plain int, odd descriptors)


def derive(event: Any) -> Derived:
    if not isinstance(event, dict):
        return Derived(None, None, None, None, [], False)
    exact = True
    pid = event.get("pid")
    pid_col: int | None = None
    if pid is not None:
        if type(pid) is int and INT32_MIN <= pid <= INT32_MAX:
            pid_col = pid
        else:
            exact = False
    crc = event.get("crc_ok")
    crc_col = crc if isinstance(crc, bool) else None
    detail = event.get("detail") or {}
    if isinstance(detail, dict):
        immediate, oon = bool(detail.get("splice_immediate")), bool(detail.get("out_of_network"))
    else:
        immediate = oon = None
    try:
        labels = Store._scte_labels(event)
        for label in labels:
            clean_text(label, "label")
    except Exception:             # AttributeError for a non-dict descriptor, BadValue for NUL: parse `data` at read time instead
        labels, exact = [], False
    return Derived(pid_col, crc_col, immediate, oon, labels, exact)


def loads_event(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None
