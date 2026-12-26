"""``GET /api/channels/history?hours=24`` (2.5.0): per channel the history bar of the last hours.

The answer, the same in both forms (the single application and metrics-service)::

    {"v": 1, "hours": 24, "since": 1798000000.0, "until": 1798086400.0,
     "channels": {"<input id>": [[start, end, state, cause], ...]}, "coarsened": ["<input id>"]}

* The pieces of a channel cover [since, until] in time order without gaps or overlaps.
* ``state``: ``ok``; ``degraded`` (severe seconds that did not make the channel Down); ``down`` (the Down rule of
  `service_state`: 10 severe seconds start it, 10 good ones end it); ``unknown`` (no measurement).
* ``cause``: a code of `service_state.CAUSE_ORDER` for ``down`` and ``degraded``, else ``""``.
* A channel without any measurement in the window is not listed.
* ``coarsened``: channels with more than `MAX_PIECES` pieces, shown on a grid of `MAX_PIECES` steps; each step has the
  worst state in it.

Only the severe seconds are read: a missing sound track among several and small losses do not show here.

2.6.0: a channel created again with the id of a deleted one starts its own bar; what is older than the deletion shows
as ``unknown`` (`forget_before`). Only an explicit deletion is recorded, so imported or migrated history is never cut.
The single application keeps the times in ``rpt_meta`` (`mark_removed`, `removed`); on Kubernetes source-registry tells
metrics-service, which keeps them in ``report_meta``. Reports about past periods are not affected.

Pure except `handle`, the route module of the single application, and the functions that keep the deletion times.
"""
from __future__ import annotations

import time
from typing import Any, Iterable, Sequence

from .. import service_state as ss
from . import ses

PATH = "/api/channels/history"
DEFAULT_HOURS = 24
MAX_HOURS = 168
MAX_IDS = 1000
MAX_PIECES = 200
MARGIN_S = 900.0            # Down state is computed from this long before the window
LAG_S = 5.0                 # the window ends this long before now: newer samples may still be on the way
TAIL_MAX_S = 7200.0         # raw samples read per channel at most (the rollup is normally 15 to 25 minutes behind)
PREV_S = 10.0               # samples read before the tail, for the counters and gaps of its first row

REMOVED_KEY = "gone:"          # rpt_meta / report_meta: when the input with this id was last deleted
SETTLE_S = 60.0             # Kubernetes: the receiver of a deleted input may run this long after the deletion
OK, DEGRADED, DOWN, UNKNOWN = "ok", "degraded", "down", "unknown"
_RANK = {OK: 0, UNKNOWN: 1, DEGRADED: 2, DOWN: 3}


def parse(query: dict[str, str]) -> tuple[int, list[str] | None]:
    """``(hours, ids)`` of a request; ``ids`` None means every channel."""
    raw = query.get("hours") or str(DEFAULT_HOURS)
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= MAX_HOURS:
        raise ValueError(f"hours must be a whole number from 1 to {MAX_HOURS}")
    ids = [item for item in (query.get("ids") or "").split(",") if item]
    if len(ids) > MAX_IDS or any(len(item) > 253 or "\x00" in item for item in ids):
        raise ValueError(f"ids: at most {MAX_IDS} valid input ids")
    return int(raw), ids or None


def window(hours: int, now: float) -> tuple[float, float, float]:
    """``(lo, since, until)``: ``lo`` is where reading starts."""
    until = float(int(now - LAG_S))
    since = until - 3600.0 * hours
    return since - MARGIN_S, since, until


def sample_spans(rows: Sequence[Sequence[Any]], start: float, end: float) -> tuple[list[tuple], list[tuple]]:
    """``(known, severe)`` of [start, end) from raw samples with the columns `ses.COLUMNS` in time order; rows at or
    before ``start`` only serve as the baseline of the first one."""
    at = 0
    while at < len(rows) and rows[at][0] <= start:
        at += 1
    prev, rows = (rows[at - 1] if at else None), rows[at:]
    pieces, _ = ses.classify(rows, start, end, prev)
    known = [(max(a, start), min(b, end)) for a, b, seen in
             ss.segments([(row[0], True) for row in rows], None if prev is None else prev[0]) if seen]
    return [(a, b) for a, b in known if b > a], [tuple(p) for p in pieces if p[2]]


def _union(spans: Iterable[Sequence[float]], lo: float, hi: float) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted((max(s[0], lo), min(s[1], hi)) for s in spans):
        if b <= a:
            continue
        if out and a <= out[-1][1] + 1e-3:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _flatten(severe: Iterable[Sequence[Any]], lo: float, hi: float) -> list[tuple[float, float, int]]:
    """Overlapping severe pieces (stored flags and stored no-signal intervals) as disjoint ones with the flags joined."""
    edges: dict[float, list[tuple[int, int]]] = {}
    for a, b, flags in severe:
        a, b = max(a, lo), min(b, hi)
        flags = int(flags) & ss.SEVERE
        if b > a and flags:
            edges.setdefault(a, []).append((flags, 1))
            edges.setdefault(b, []).append((flags, -1))
    out: list[tuple[float, float, int]] = []
    count: dict[int, int] = {}
    last = None
    for t in sorted(edges):
        flags = 0
        for value, n in count.items():
            if n > 0:
                flags |= value
        if flags and last is not None:
            out.append((last, t, flags))
        for value, n in edges[t]:
            count[value] = count.get(value, 0) + n
        last = t
    return out


def _cause(flags: int) -> str:
    names = ss.cause_names(flags)
    return names[0] if names else ""


def pieces(known: Iterable[Sequence[float]], severe: Iterable[Sequence[Any]], since: float, until: float
           ) -> list[list[Any]] | None:
    """The ``[start, end, state, cause]`` pieces of one channel, None when nothing was measured in the window.
    ``known``: measured time; ``severe``: ``(start, end, flags)``. Both may start before ``since``."""
    lo = since - MARGIN_S
    measured = _union(known, lo, until)
    if not any(b > since for _, b in measured):
        return None
    unknown, t = [], lo
    for a, b in measured:
        if a > t:
            unknown.append((t, a))
        t = b
    if t < until:
        unknown.append((t, until))
    bad = _flatten(severe, lo, until)
    downs = ss.down_periods(bad, lo, until, unknown)
    down = [(a, b, _cause(p["flags"])) for p in downs for a, b in p["pieces"]]
    marks = sorted({since, until, *(x for spans in (measured, bad, down) for item in spans for x in item[:2]
                                    if since < x < until)})
    out: list[list[Any]] = []
    i = j = k = 0
    for a, b in zip(marks, marks[1:]):
        while i < len(measured) and measured[i][1] <= a:
            i += 1
        while j < len(down) and down[j][1] <= a:
            j += 1
        while k < len(bad) and bad[k][1] <= a:
            k += 1
        if not (i < len(measured) and measured[i][0] <= a):
            state, cause = UNKNOWN, ""
        elif j < len(down) and down[j][0] <= a:
            state, cause = DOWN, down[j][2]
        elif k < len(bad) and bad[k][0] <= a:
            state, cause = DEGRADED, _cause(bad[k][2])
        else:
            state, cause = OK, ""
        _add(out, a, b, state, cause)
    # the last seconds before `until` may not have arrived yet: not worth a grey end of the bar
    if len(out) > 1 and out[-1][2] == UNKNOWN and out[-1][1] - out[-1][0] < ss.UP_AFTER_S:
        out.pop()
        out[-1][1] = until
    return out


def _add(out: list[list[Any]], start: float, end: float, state: str, cause: str) -> None:
    if out and out[-1][2] == state and out[-1][3] == cause:
        out[-1][1] = end
    else:
        out.append([start, end, state, cause])


def coarsen(items: list[list[Any]], since: float, until: float, steps: int = MAX_PIECES) -> list[list[Any]]:
    """At most ``steps`` pieces: a grid over the window, each step with the worst state in it."""
    width = (until - since) / steps
    worst: list[tuple[str, str]] = [(OK, "")] * steps
    for start, end, state, cause in items:
        for n in range(max(0, int((start - since) / width)), min(steps, int((end - since - 1e-6) / width) + 1)):
            if _RANK[state] > _RANK[worst[n][0]]:
                worst[n] = (state, cause)
    out: list[list[Any]] = []
    for n, (state, cause) in enumerate(worst):
        _add(out, since + n * width, until if n == steps - 1 else since + (n + 1) * width, state, cause)
    return out


def document(channels: dict[str, tuple[Iterable[Sequence[float]], Iterable[Sequence[Any]]]], hours: int, since: float,
             until: float) -> dict[str, Any]:
    """The answer from ``{input id: (known, severe)}``."""
    out: dict[str, list[list[Any]]] = {}
    coarsened = []
    for sid, (known, severe) in channels.items():
        items = pieces(known, severe, since, until)
        if items is None:
            continue
        if len(items) > MAX_PIECES:
            items = coarsen(items, since, until)
            coarsened.append(sid)
        out[sid] = [[round(a, 1), round(b, 1), state, cause] for a, b, state, cause in items]
    return {"v": 1, "hours": hours, "since": since, "until": until, "channels": out, "coarsened": sorted(coarsened)}


def mark_removed(manager: Any, ids: Iterable[str], now: float | None = None) -> None:
    """Keep when these inputs were deleted: their stored samples must not count for a later input with the same id."""
    now = time.time() if now is None else now
    values = {REMOVED_KEY + sid: now for sid in ids}
    reports = getattr(manager, "reports", None)
    if values and reports:
        reports.rs.set_meta(values)


def removed(manager: Any) -> dict[str, float]:
    """``{input id: time of its last deletion}``."""
    reports = getattr(manager, "reports", None)
    if not reports:
        return {}
    return removal_times(reports.rs.meta_prefix(REMOVED_KEY))


def removal_times(meta: dict[str, Any]) -> dict[str, float]:
    """``{input id: time}`` from the entries of a meta table."""
    return {key[len(REMOVED_KEY):]: float(value) for key, value in meta.items() if key.startswith(REMOVED_KEY)}


def forget_before(doc: dict[str, Any], gone: dict[str, float]) -> dict[str, Any]:
    """The answer without what was measured before an input's deletion: that was another channel."""
    channels = {}
    for sid, items in doc["channels"].items():
        cut = round(gone.get(sid, 0.0), 1)
        if cut <= doc["since"]:
            channels[sid] = items
            continue
        kept = [[max(start, cut), end, state, cause] for start, end, state, cause in items if end > cut]
        if not any(item[2] != UNKNOWN for item in kept):
            continue
        out: list[list[Any]] = []
        for item in ([doc["since"], kept[0][0], UNKNOWN, ""], *kept):
            _add(out, *item)
        channels[sid] = out
    return {**doc, "channels": channels, "coarsened": [sid for sid in doc["coarsened"] if sid in channels]}


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if path != PATH or method != "GET":
        return False
    hours, ids = parse(query)
    handler._json(handler.manager.reports.channel_history(hours, ids))
    return True
