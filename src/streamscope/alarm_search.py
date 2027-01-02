"""Search over the stored alarm records (2.10.0, docs/design/release-2.10.0.md section 5): messages, Records and CSV.

    GET /api/alarms/matches?q=           per word: the periods per channel, type and PID with a matching message
    GET /api/alarms/records?q=&limit=&before=<ts>,<id>   records, newest first, with `next` and `total`
    GET /api/alarms/export.csv?q=        all matching records

Filters of all three: since, until (or minutes), stream_ids, groups (P1,P2,P3,other), codes, exclude_codes, pid (number or
none). They all apply together. `q_streams=0:a,b;1:c` names the channels whose name matches the word with that index.

A store offers `alarm_query(sql, params)` (`?` placeholders, tuple rows) and `alarm_text_match(column, word)`. The Docker
application calls `handle`; alarm-service calls `serve` over its own store. Every value travels as a parameter.
"""
from __future__ import annotations

import csv
import io
import json
import math
import time
from datetime import datetime, timezone
from typing import Any

from . import alarm_catalog, history, tr101290

PATHS = ("/api/alarms/matches", "/api/alarms/records", "/api/alarms/export.csv")
MAX_TEXT = 200
MAX_WORDS = 10
MAX_RECORDS = 5000
CSV_PAGE = 5000
CSV_HEADER = ["time_utc", "priority", "input", "input_name", "alarm", "pid", "message", "value", "tr_number", "tr_name", "urgency"]
_COLUMNS = ("id", "ts", "stream_id", "priority", "code", "message", "pid", "value")


def like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _split(value: str | None) -> list[str]:
    return [item for item in (value or "").split(",") if item]


def _in(column: str, values: list[Any], negate: bool = False) -> tuple[str, list[Any]]:
    if not values:
        return ("1=1" if negate else "1=0"), []
    return f"{column} {'NOT IN' if negate else 'IN'} ({','.join('?' * len(values))})", list(values)


def filters(query: dict[str, str], now: float) -> dict[str, Any]:
    until = float(query["until"]) if query.get("until") else now
    since = float(query["since"]) if query.get("since") else until - 60 * float(query.get("minutes", 15))
    if not (math.isfinite(since) and math.isfinite(until)):
        raise ValueError("time range is not a number")
    if since >= until:
        raise ValueError("time range is empty")
    groups = _split(query.get("groups"))
    if any(g not in tr101290.GROUPS for g in groups):
        raise ValueError("groups must be P1, P2, P3 or other")
    pid = query.get("pid") or ""
    if pid not in ("", "none"):
        pid = int(pid)
    text = query.get("q") or ""
    if len(text) > MAX_TEXT:
        raise ValueError(f"search text is longer than {MAX_TEXT} characters")
    words = tr101290.words(text)
    if len(words) > MAX_WORDS:
        raise ValueError(f"search has more than {MAX_WORDS} words")
    channels: dict[int, list[str]] = {}
    for part in (query.get("q_streams") or "").split(";"):
        if part:
            index, _, ids = part.partition(":")
            channels[int(index)] = _split(ids)
    return {"since": since, "until": until, "stream_ids": _split(query.get("stream_ids")), "groups": groups,
            "codes": _split(query.get("codes")), "exclude_codes": _split(query.get("exclude_codes")), "pid": pid,
            "words": words, "channels": channels}


def _base_where(f: dict[str, Any], since: float | None = None) -> tuple[list[str], list[Any]]:
    """Everything but the search words."""
    clauses, values = ["ts>=?", "ts<=?"], [f["since"] if since is None else since, f["until"]]

    def add(part: tuple[str, list[Any]]) -> None:
        clauses.append(part[0])
        values.extend(part[1])

    if f["stream_ids"]:
        add(_in("stream_id", f["stream_ids"]))
    if f["groups"]:
        parts, params = [], []
        for group in f["groups"]:
            sql, more = _in("code", tr101290.all_tr_codes(), True) if group == "other" else _in("code", tr101290.codes(group))
            parts.append(sql)
            params += more
        add(("(" + " OR ".join(parts) + ")", params))
    if f["codes"]:
        add(_in("code", f["codes"]))
    if f["exclude_codes"]:
        add(_in("code", f["exclude_codes"], True))
    if f["pid"] == "none":
        clauses.append("pid IS NULL")
    elif f["pid"] != "":
        add(("pid=?", [f["pid"]]))
    return clauses, values


def _word_where(store: Any, f: dict[str, Any], index: int, word: str) -> tuple[str, list[Any]]:
    """The records one word matches: by type, channel, PID or message."""
    parts: list[str] = []
    values: list[Any] = []

    def add(part: tuple[str, list[Any]]) -> None:
        parts.append(part[0])
        values.extend(part[1])

    codes = [code for code in alarm_catalog.load()["alarms"] if tr101290.code_matches(code, word)]
    if codes:
        add(_in("code", codes))
    if word == "other":
        add(_in("code", tr101290.all_tr_codes(), True))
    if not tr101290.NUMBER_WORD.match(word):
        add(store.alarm_text_match("code", word))       # also codes the catalogue does not know
    add(store.alarm_text_match("stream_id", word))
    if f["channels"].get(index):
        add(_in("stream_id", f["channels"][index]))
    if (pid := tr101290.pid_of_word(word)) is not None:
        add(("pid=?", [pid]))
    if word == "pid":
        parts.append("pid IS NOT NULL")
    if tr101290.searches_messages(word):
        add(store.alarm_text_match("message", word))
    return "(" + " OR ".join(parts) + ")", values


def _where(store: Any, f: dict[str, Any]) -> tuple[str, list[Any]]:
    clauses, values = _base_where(f)
    for index, word in enumerate(f["words"]):
        sql, more = _word_where(store, f, index, word)
        clauses.append(sql)
        values += more
    return " WHERE " + " AND ".join(clauses), values


def matches_report(store: Any, query: dict[str, str]) -> dict[str, Any]:
    f = filters(query, time.time())
    found = []
    for word in f["words"]:
        periods: list[list[Any]] = []
        if tr101290.searches_messages(word):
            clauses, values = _base_where(f, history.spans_window(f["since"], f["until"])[0])
            sql, more = store.alarm_text_match("message", word)
            rows = store.alarm_query(history.SPAN_SQL.format(where=" WHERE " + " AND ".join(clauses + [sql]),
                                                             gap=history.SPAN_GAP_S), values + more)
            periods = sorted(([r[0], r[1], r[2], round(r[4], 1), round(r[5], 1)] for r in rows),   # not the database's order
                             key=lambda p: (p[0], p[1], -1 if p[2] is None else p[2], p[3]))
        found.append({"word": word, "periods": periods})
    return {"v": 1, "since": f["since"], "until": f["until"], "words": found}


def _cursor(text: str | None) -> tuple[float, int] | None:
    if not text:
        return None
    ts, _, number = text.partition(",")
    return float(ts), int(number)


def _page(store: Any, where: str, values: list[Any], before: tuple[float, int] | None, limit: int) -> list[dict[str, Any]]:
    if before:
        where += " AND (ts<? OR (ts=? AND id<?))"
        values = [*values, before[0], before[0], before[1]]
    rows = store.alarm_query(f"SELECT {','.join(_COLUMNS)} FROM alarms{where} ORDER BY ts DESC, id DESC LIMIT ?", [*values, limit])
    return [dict(zip(_COLUMNS, row)) for row in rows]


def _count(store: Any, where: str, values: list[Any]) -> int:
    return store.alarm_query(f"SELECT COUNT(*) FROM alarms{where}", values)[0][0]


def records_report(store: Any, query: dict[str, str]) -> dict[str, Any]:
    f = filters(query, time.time())
    limit = int(query.get("limit") or 500)
    if limit < 0:
        raise ValueError("limit must not be negative")
    limit = min(limit, MAX_RECORDS)
    where, values = _where(store, f)
    rows = _page(store, where, values, _cursor(query.get("before")), limit + 1)
    following = None
    if len(rows) > limit:
        rows = rows[:limit]
        following = f"{rows[-1]['ts']!r},{rows[-1]['id']}" if rows else None
    return {"v": 1, "since": f["since"], "until": f["until"], "total": _count(store, where, values), "next": following,
            "rows": tr101290.annotate(rows)}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def csv_row(a: dict[str, Any], names: dict[str, str]) -> list[Any]:
    found = tr101290.indicator(a["code"])
    value = a["value"]
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return [_iso(a["ts"]), tr101290.label(a["code"]), a["stream_id"], names.get(a["stream_id"], a["stream_id"]), a["code"],
            "" if a["pid"] is None else a["pid"], a["message"], "" if value is None else value,
            found["no"] if found else "", found["name"] if found else "", a["priority"]]


def _csv_text(rows: list[list[Any]]) -> bytes:
    out = io.StringIO()
    csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\n").writerows(rows)
    return out.getvalue().encode()


def export_csv(handler: Any, store: Any, query: dict[str, str]) -> None:
    """All matching records, read in short pages and streamed; X-Total-Count says how many there are."""
    f = filters(query, time.time())
    names = json.loads(query.get("names") or "{}")
    if not isinstance(names, dict):
        raise ValueError("names must be an object")
    manager = getattr(handler, "manager", None)
    for item in (getattr(manager, "settings", None) or {}).get("streams", []):
        names.setdefault(str(item.get("id")), item.get("name") or str(item.get("id")))
    where, values = _where(store, f)
    total = _count(store, where, values)
    page = _page(store, where, values, None, CSV_PAGE)      # the first read before the headers: a database error is a 503
    chunked = handler.request_version == "HTTP/1.1"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/csv; charset=utf-8")
    handler.send_header("Content-Disposition", 'attachment; filename="alarms_%s.csv"'
                        % datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Total-Count", str(total))
    if chunked:
        handler.send_header("Transfer-Encoding", "chunked")
    else:
        handler.close_connection = True
        handler.send_header("Connection", "close")
    handler.end_headers()
    if handler.command == "HEAD":
        return

    def write(data: bytes) -> None:
        handler.wfile.write(b"%x\r\n%s\r\n" % (len(data), data) if chunked else data)

    try:
        write(_csv_text([CSV_HEADER]))
        while page:
            write(_csv_text([csv_row(row, names) for row in page]))
            if len(page) < CSV_PAGE:
                break
            page = _page(store, where, values, (page[-1]["ts"], page[-1]["id"]), CSV_PAGE)
        if chunked:
            handler.wfile.write(b"0\r\n\r\n")
    except Exception:
        # the answer has started: the only honest end is a broken transfer, never a short file that looks complete
        handler.close_connection = True


def serve(handler: Any, store: Any, path: str, query: dict[str, str]) -> None:
    if path.endswith("/matches"):
        handler._json(matches_report(store, query))
    elif path.endswith("/records"):
        handler._json(records_report(store, query))
    else:
        export_csv(handler, store, query)


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    if method != "GET" or path not in PATHS:
        return False
    serve(handler, handler.manager.store, path, query)
    return True
