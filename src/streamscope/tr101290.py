"""ETSI TR 101 290 grouping and the alarm search rules (2.10.0, docs/design/release-2.10.0.md sections 2 to 4). Pure.

The table is the ``tr101290`` part of ``static/ui/alarm-catalog.json``; ``static/ui/tr101290.js`` has the same functions and
``tests/r2_10/fixtures/search.json`` is run by both. The group (P1, P2, P3, other) comes from the alarm code alone. The number a
record stores as ``priority`` is its urgency (1 critical, 2 warning, 3 information) and says nothing about the group.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from . import alarm_catalog

GROUPS = ("P1", "P2", "P3", "other")
# Codes split off an old one in 2.10: a rule or recording that names the old code also matches the new one.
ALIASES = {"SYNC_BYTE_ERROR": "TS_SYNC_LOSS", "PCR_INTERVAL_40MS": "PCR_REPETITION_ERROR", "TABLE_CRC_ERROR": "CRC_ERROR"}
# New checks of 2.10: they send a message or start a recording only when a rule names them.
QUIET_CODES = frozenset({
    "CAT_ERROR", "NIT_ACTUAL_ERROR", "NIT_OTHER_ERROR", "SI_REPETITION_ERROR", "BUFFER_ERROR", "SDT_OTHER_ERROR",
    "EIT_ACTUAL_ERROR", "EIT_OTHER_ERROR", "EIT_PF_ERROR", "RST_ERROR", "TDT_ERROR", "DATA_DELAY_ERROR"})
# Timing findings of the TS Analyzer (timing.CHECKS) that are a TR 101 290 indicator; every other one is "other".
TIMING_INDICATORS = {"PCR_REPETITION": "2.3a", "PCR_DISCONTINUITY": "2.3b", "PCR_ACCURACY": "2.4", "PTS_REPETITION": "2.5",
                     "BUFFER_UNDERFLOW": "3.3", "BUFFER_OVERFLOW_RISK": "3.10"}
NUMBER_WORD = re.compile(r"\d\.\d{1,2}[abc]?\Z")
MESSAGE_MIN_CHARS = 3


def indicators() -> list[dict[str, Any]]:
    """All 27 current indicators in table order, the one without a code (3.9) too."""
    return alarm_catalog.load()["tr101290"]["indicators"]


@lru_cache(maxsize=1)
def _by_code() -> dict[str, dict[str, Any]]:
    return {row["code"]: row for row in indicators() if row["code"]}


def indicator(code: str) -> dict[str, Any] | None:
    return _by_code().get(code)


def number(code: str) -> str | None:
    found = indicator(code)
    return found["no"] if found else None


def group(code: str) -> str:
    """"P1", "P2", "P3" or "other"; an unknown code is "other"."""
    found = indicator(code)
    return f"P{found['priority']}" if found else "other"


def label(code: str) -> str:
    """What a badge says: P1, P2, P3 or Other."""
    text = group(code)
    return "Other" if text == "other" else text


def codes(wanted: str) -> list[str]:
    """The codes of one group. "other": every catalogue code outside the table (unknown codes belong to it too)."""
    if wanted == "other":
        return [code for code in alarm_catalog.load()["alarms"] if code not in _by_code()]
    return [code for code, row in _by_code().items() if f"P{row['priority']}" == wanted]


def all_tr_codes() -> list[str]:
    return list(_by_code())


def title(code: str, variant: str | None = None) -> str:
    """"1.4 Continuity count error" for a TR code, else the plain name."""
    found = indicator(code)
    return f"{found['no']} {found['name']}" if found else alarm_catalog.name(code, variant)


def annotate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every alarm row an API answers with keeps `priority` (urgency, as stored) and gets `group` and `tr`."""
    for row in rows:
        row["group"], row["tr"] = group(row["code"]), number(row["code"])
    return rows


# ------------------------------------------------------------------ search (section 4)
def words(text: str) -> list[str]:
    return str(text or "").lower().split()


@lru_cache(maxsize=4096)
def _word_re(word: str) -> re.Pattern[str]:
    # a word matches at the start of a word: "cc" finds CC_ERROR, not "accuracy". "_" separates words.
    start = r"(?<![^\W_])" if word[:1].isalnum() else ""
    return re.compile(start + re.escape(word), re.IGNORECASE)


def starts_word(text: str | None, word: str) -> bool:
    return bool(text) and _word_re(word).search(text) is not None


def searches_messages(word: str) -> bool:
    return len(word) >= MESSAGE_MIN_CHARS and not NUMBER_WORD.match(word)


def code_texts(code: str) -> list[str]:
    """Standard name, plain names, code and extra words of one alarm type."""
    entry = alarm_catalog.load()["alarms"].get(code, {})
    found = indicator(code)
    texts = [code, entry.get("name", ""), entry.get("search", ""),
             *(v.get("name", "") for v in entry.get("variants", {}).values())]
    if found:
        texts += [found["indicator"], found["name"]]
    return [t for t in texts if t]


def code_matches(code: str, word: str) -> bool:
    """The part of a word's match that depends on the alarm type only: number, old number, names, code, words, group."""
    if NUMBER_WORD.match(word):
        found = indicator(code)
        return bool(found) and (word == found["no"] or word in found["old"])
    if word in ("p1", "p2", "p3", "other") and group(code).lower() == word:
        return True
    return any(starts_word(text, word) for text in code_texts(code))


def pid_of_word(word: str) -> int | None:
    """The PID a word names ("101", "0x65", "0x0065"): whole numbers only."""
    if word.isascii() and word.isdigit():
        value = int(word)
    elif word.startswith("0x"):
        try:
            value = int(word, 16)
        except ValueError:
            return None
    else:
        return None
    return value if value <= 0x1FFF else None


def word_matches(row: dict[str, Any], word: str, channel_name: str = "", messages: tuple[str, ...] | list[str] = ()) -> bool:
    """One lower-case word against one alarm: `row` has code, pid and stream_id."""
    pid = row.get("pid")
    if code_matches(row["code"], word):
        return True
    if pid is not None and (word == "pid" or pid_of_word(word) == pid):
        return True
    if starts_word(channel_name, word) or starts_word(str(row.get("stream_id") or ""), word):
        return True
    return searches_messages(word) and any(starts_word(m, word) for m in messages)


def matches(row: dict[str, Any], text: str, channel_name: str = "", messages: tuple[str, ...] | list[str] = ()) -> bool:
    """Every word of the search must match."""
    return all(word_matches(row, word, channel_name, messages) for word in words(text))
