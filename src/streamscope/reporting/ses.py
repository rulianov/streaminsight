"""Availability method 2 (2.2.0): the per-second flags of stored samples, for reports.

Pure: no database, no clock. The monolith rollup and metrics-service call `classify` on raw `metrics` / `samples_1s`
rows; the report reads the stored pieces back through `fill` and builds Down periods with `down_periods`. The rules are
those of `service_state` (the contract the live wall uses).

A stored **piece** is ``(start, end, flags)``:

* ``flags`` has severe bits: these seconds were severe;
* ``flags == 0``: signal was there, but the samples had no per-second flags (older version or older probe), so missing
  PAT, PMT, picture and sound could not be seen.

Time without a piece is not severe. A 15-minute row with ``err_only_s`` NULL was written before 2.2.0 (or by 2.1.0 after
a rollback): its pieces are derived from the stored no-signal intervals (`fill`).
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

from .. import service_state as ss
from .state import BUCKET_S, NO_SIGNAL, UP, bucket_of

# Columns of a sample row as `classify` reads them (order matters).
COLUMNS = ("ts", "bitrate_bps", "cc_errors", "tei_errors", "sync_errors", "loss_ts_packets", "socket_drops", "packets",
           "ses_flags")
MARGIN_S = 3600.0       # Down state is computed this far around the reported period
CAUSES = {"NO_SIGNAL": "no signal", "SYNC_LOSS": "sync loss", "NO_PAT": "no PAT", "NO_PMT": "no PMT",
          "NO_VIDEO": "no picture", "NO_AUDIO": "no sound", "HEAVY_LOSS": "heavy loss"}


def _delta(cur: Any, prev: Any) -> int:
    if cur is None or prev is None:
        return 0
    return max(int(cur) - int(prev), 0)


def derived_flags(row: Sequence[Any], prev: Sequence[Any] | None) -> int:
    """Flags of a sample without `ses_flags`: signal, heavy loss and errors, as far as the counters tell. ``packets`` and
    the error counters are cumulative; ``loss_ts_packets`` is per sample. Sync errors count as errors only."""
    _, bitrate, cc, tei, sync, loss, drops = row[:7]
    packets = row[7]
    if not (bitrate or 0) > 0:
        return ss.NO_SIGNAL
    if (drops or 0) > 0:
        return ss.MONITOR
    loss = max(int(loss or 0), 0)
    last = prev or (None,) * len(COLUMNS)
    dcc, dtei, dsync, got = (_delta(cc, last[2]), _delta(tei, last[3]), _delta(sync, last[4]), _delta(packets, last[7]))
    bad = loss + dtei
    if bad and got and bad / (got + loss) >= ss.HEAVY_LOSS_RATIO:
        return ss.HEAVY_LOSS
    return ss.ERRORED if bad or dcc or dsync else 0


def classify(rows: Sequence[Sequence[Any]], start: float, end: float, prev: Sequence[Any] | None = None
             ) -> tuple[list[list[Any]], dict[int, float]]:
    """``(pieces, err_only)`` of the window [start, end): pieces clipped to it, and the seconds with an error but not
    severe per 15-minute bucket. ``rows`` / ``prev`` as `state.classify`, with `COLUMNS`."""
    marked = []
    last = prev
    for row in rows:
        if last is not None and row[0] <= last[0]:
            continue
        stored = row[8]
        flags = derived_flags(row, last) if stored is None else int(stored)
        marked.append((row[0], (flags, stored is None)))
        last = row
    pieces: list[list[Any]] = []
    err_only: dict[int, float] = {}
    for s, e, value in ss.segments(marked, None if prev is None else prev[0]):
        if value is None:
            continue
        flags, unflagged = value
        if start < e <= end and ss.is_errored(flags):
            bucket = bucket_of(e - 1e-6)
            err_only[bucket] = err_only.get(bucket, 0.0) + (e - s)
        severe = flags & ss.SEVERE
        if severe or unflagged:
            _append(pieces, max(s, start), min(e, end), severe)
    return pieces, err_only


def _append(pieces: list[list[Any]], s: float, e: float, flags: int) -> None:
    if e <= s:
        return
    if pieces and pieces[-1][2] == flags and abs(s - pieces[-1][1]) < 1e-6:
        pieces[-1][1] = e
    else:
        pieces.append([s, e, flags])


def fill(pieces: Iterable[Sequence[Any]], intervals: Iterable[Sequence[Any]], processed: Iterable[int],
         start: float, end: float) -> list[list[Any]]:
    """All pieces of one input in [start, end): the stored ones, and outside the ``processed`` 15-minute buckets the ones
    the stored no-signal/up intervals give."""
    done = sorted(set(processed))
    out = [(max(p[0], start), min(p[1], end), int(p[2])) for p in pieces if min(p[1], end) > max(p[0], start)]
    spans: list[list[float]] = []
    for b in done:
        if spans and spans[-1][1] == b:
            spans[-1][1] = b + BUCKET_S
        else:
            spans.append([b, b + BUCKET_S])
    for item in intervals:
        s, e, state = max(item[0], start), min(item[1], end), item[2]
        if e <= s or state not in (UP, NO_SIGNAL):
            continue
        flags = ss.NO_SIGNAL if state == NO_SIGNAL else 0
        for a, b in spans:
            if b <= s or a >= e:
                continue
            if a > s:
                out.append((s, a, flags))
            s = b
        if s < e:
            out.append((s, e, flags))
    merged: list[list[Any]] = []
    for s, e, flags in sorted(out):
        _append(merged, max(s, merged[-1][1]) if merged else s, e, flags)
    return merged


def unknown_spans(intervals: Iterable[Sequence[Any]], start: float, end: float) -> list[tuple[float, float]]:
    """Time of [start, end) that is neither up nor no-signal."""
    out, t = [], start
    for item in sorted(intervals, key=lambda x: x[0]):
        if item[2] not in (UP, NO_SIGNAL):
            continue
        if item[0] > t + 1e-6 and t < end:
            out.append((t, min(item[0], end)))
        t = max(t, item[1])
    if end > t + 1e-6:
        out.append((t, end))
    return out


class _Machine(ss._Machine):
    """`service_state._Machine` with another number of seconds for entry and exit."""

    def __init__(self, n: float) -> None:
        super().__init__()
        self.n = n

    def feed(self, start: float, end: float, flags: int | None) -> tuple[float, float, int] | None:
        if flags is None or flags & ss.SEVERE:
            if flags is not None:
                self.good_start, self.good_len = None, 0.0
                if self.severe_start is None:
                    self.severe_start, self.severe_flags = start, 0
                self.severe_len += end - start
                self.severe_flags |= flags & ss.SEVERE
                if self.down:
                    self.down_flags |= flags & ss.SEVERE
                elif self.severe_len >= self.n - ss.TOLERANCE_S:
                    self.down, self.down_start, self.down_flags = True, self.severe_start, self.severe_flags
                return None
            return super().feed(start, end, None)
        self.severe_start, self.severe_len = None, 0.0
        if self.good_start is None:
            self.good_start = start
        self.good_len += end - start
        if self.down and self.good_len >= self.n - ss.TOLERANCE_S:
            self.down = False
            return self.down_start, self.good_start, self.down_flags
        return None


def down_periods(severe: Sequence[Sequence[Any]], start: float, end: float, unknown: Sequence[Sequence[Any]] = (),
                 n: float = ss.DOWN_AFTER_S) -> list[dict[str, Any]]:
    """`service_state.down_periods` with ``n`` severe seconds to start Down and ``n`` good ones to end it."""
    if n == ss.DOWN_AFTER_S:
        return ss.down_periods(severe, start, end, unknown)
    bad = sorted((max(s[0], start), min(s[1], end), int(s[2])) for s in severe if min(s[1], end) > max(s[0], start))
    gaps = sorted((max(u[0], start), min(u[1], end)) for u in unknown if min(u[1], end) > max(u[0], start))
    marks = sorted({start, end, *(x for item in bad for x in item[:2]), *(x for item in gaps for x in item)})
    machine, found, i, j = _Machine(n), [], 0, 0
    for a, b in zip(marks, marks[1:]):
        while i < len(gaps) and gaps[i][1] <= a:
            i += 1
        while j < len(bad) and bad[j][1] <= a:
            j += 1
        if i < len(gaps) and gaps[i][0] <= a:
            flags = None
        else:
            flags = bad[j][2] if j < len(bad) and bad[j][0] <= a else 0
        done = machine.feed(a, b, flags)
        if done:
            found.append((*done, False))
    if machine.down:
        found.append((machine.down_start, end, machine.down_flags, True))
    periods = []
    for s, e, flags, ongoing in found:
        pieces, cursor = [], s
        for g0, g1 in gaps:
            if g1 <= cursor or g0 >= e:
                continue
            if g0 > cursor:
                pieces.append((cursor, g0))
            cursor = g1
        if cursor < e:
            pieces.append((cursor, e))
        periods.append({"start": s, "end": e, "flags": flags, "pieces": pieces,
                        "down_s": sum(b - a for a, b in pieces), "ongoing": ongoing})
    return periods


def cause_text(flags: int, signal_reason: str = "") -> str:
    """"no sound", "SRT/RIST reconnecting", "no PMT, no picture" ...; ``signal_reason`` replaces "no signal"."""
    return ", ".join(signal_reason if name == "NO_SIGNAL" and signal_reason else CAUSES[name]
                     for name in ss.cause_names(flags & ss.SEVERE))
