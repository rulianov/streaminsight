"""Per-second input state from the stored 1 s samples (cycle 22 W1, design docs/cycle22-live-stream-reports.md 3.1).

Pure: no database, no clock. The rollup (monolith) and, later, metrics-service feed it the `metrics` rows of one input in time
order and store what it returns. Every function here works on one *window* [start, end) of one input, so a window can be
computed on its own (backfill, live rollup and the report's live tail all call the same code).

States of a second (the timeline of an input is partitioned into intervals of these):

* ``up``: a sample exists and it carried TS packets (``bitrate_bps > 0``).
* ``no_signal``: a sample exists and it carried no TS packets (UDP silence, SRT/RIST reconnecting, input failed).
* ``unknown``: no sample: the monitor or the receiver was not running (a gap of more than ``GAP_S`` between samples).
* time before an input's first sample and after it was disabled/removed is not covered at all (``disabled`` is applied
  by the report from the source history).

Each row covers the time since the previous row (``delta``) when ``delta <= GAP_S``, otherwise only its last
``SAMPLE_S`` second; the rest of a long gap is ``unknown``. Seconds are measured from timestamps, never from row counts
(rows jitter around 1 s).

Errored second (flag on ``up`` time): ``loss_ts_packets > 0`` or a positive delta of ``cc_errors``, ``tei_errors`` or
``sync_errors``. A negative delta of a cumulative counter is a receiver restart and counts 0.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

GAP_S = 5.0          # a longer distance between two samples means the monitor was not running
SAMPLE_S = 1.0       # what one sample covers after a gap (and for the first sample of an input)
BUCKET_S = 900       # 15 minutes: every IANA offset is a multiple of it, so local days start on a bucket edge

UP, NO_SIGNAL, UNKNOWN = "up", "no_signal", "unknown"
STATES = (UP, NO_SIGNAL, UNKNOWN)

# Columns of a sample row as the rollup selects them (order matters, rows are plain tuples for speed).
ROW_COLUMNS = ("ts", "bitrate_bps", "cc_errors", "tei_errors", "sync_errors", "loss_ts_packets", "socket_drops",
               "df_ms", "mlr_pps", "pcr_oj_ms")

BUCKET_FIELDS = ("up_s", "no_signal_s", "unknown_s", "errored_s", "br_n", "br_sum", "br_min", "br_max", "loss_ts", "cc",
                 "tei", "sync", "socket_drops", "df_max", "mlr_max", "pcr_oj_max")


def bucket_of(ts: float) -> int:
    return int(math.floor(ts / BUCKET_S)) * BUCKET_S


def _new_bucket() -> dict[str, Any]:
    return {"up_s": 0.0, "no_signal_s": 0.0, "unknown_s": 0.0, "errored_s": 0.0, "br_n": 0, "br_sum": 0.0,
            "br_min": None, "br_max": None, "loss_ts": 0, "cc": 0, "tei": 0, "sync": 0, "socket_drops": 0,
            "df_max": None, "mlr_max": None, "pcr_oj_max": None}


@dataclass
class Window:
    """Result of one window: intervals (start, end, state), clipped to [start, end) and merged when they touch, and the
    15-minute counters keyed by bucket start."""
    start: float
    end: float
    intervals: list[list[Any]] = field(default_factory=list)
    buckets: dict[int, dict[str, Any]] = field(default_factory=dict)
    rows: int = 0

    def add(self, s: float, e: float, state: str) -> None:
        s, e = max(s, self.start), min(e, self.end)
        if e <= s:
            return
        if self.intervals:
            last = self.intervals[-1]
            if s < last[1]:          # clock went backwards between two rows: never overlap
                s = last[1]
                if e <= s:
                    return
            if last[2] == state and s - last[1] < 1e-6:
                last[1] = e
                return
        self.intervals.append([s, e, state])

    def seconds(self) -> dict[str, float]:
        out = dict.fromkeys(STATES, 0.0)
        for s, e, state in self.intervals:
            out[state] += e - s
        return out


def _delta(cur: Any, prev: Any) -> int:
    if cur is None or prev is None:
        return 0
    d = int(cur) - int(prev)
    return d if d > 0 else 0


def _max(a: Any, b: Any) -> Any:
    if b is None:
        return a
    return b if a is None or b > a else a


def classify(rows: Sequence[Sequence[Any]], start: float, end: float, prev: Sequence[Any] | None = None,
             trailing_unknown: bool = False) -> Window:
    """States and counters of one input for the window [start, end).

    ``rows``: samples with ``start < ts`` in time order (``ROW_COLUMNS``); rows up to ``end + GAP_S + 1`` should be passed
    so the window's last seconds are attributed to the row that covers them. Counters count rows with
    ``start < ts <= end``. ``prev``: the last sample at or before ``start`` (counter baseline and gap detection), or None
    when the input has no earlier sample. ``trailing_unknown``: when no row after ``end`` was passed, whether the time from
    the last sample to ``end`` is unknown (later samples exist, or the input is enabled now) or not covered (input disabled
    or removed)."""
    w = Window(start, end)
    buckets = w.buckets
    last = prev
    seen_after_end = False
    for row in rows:
        ts = row[0]
        if last is not None:
            delta = ts - last[0]
            if delta <= 0:
                continue  # duplicate timestamp
            cover = delta if delta <= GAP_S else SAMPLE_S
            if delta > GAP_S:
                w.add(last[0], ts - cover, UNKNOWN)
        else:
            cover = SAMPLE_S
        bitrate = row[1] or 0.0
        state = UP if bitrate > 0 else NO_SIGNAL
        w.add(ts - cover, ts, state)
        if ts > end:
            seen_after_end = True
            if ts - cover >= end:
                break
            last = row
            continue
        w.rows += 1
        b = buckets.get(bucket_of(ts - 1e-6))
        if b is None:
            b = buckets[bucket_of(ts - 1e-6)] = _new_bucket()
        if last is not None:
            dcc, dtei, dsync = _delta(row[2], last[2]), _delta(row[3], last[3]), _delta(row[4], last[4])
        else:
            dcc = dtei = dsync = 0
        loss = int(row[5] or 0)
        b["cc"] += dcc
        b["tei"] += dtei
        b["sync"] += dsync
        b["loss_ts"] += loss if loss > 0 else 0
        b["socket_drops"] += int(row[6] or 0) if (row[6] or 0) > 0 else 0
        b["df_max"] = _max(b["df_max"], row[7])
        b["mlr_max"] = _max(b["mlr_max"], row[8])
        b["pcr_oj_max"] = _max(b["pcr_oj_max"], row[9])
        if state == UP:
            b["br_n"] += 1
            b["br_sum"] += bitrate
            b["br_min"] = bitrate if b["br_min"] is None or bitrate < b["br_min"] else b["br_min"]
            b["br_max"] = bitrate if b["br_max"] is None or bitrate > b["br_max"] else b["br_max"]
            if loss > 0 or dcc or dtei or dsync:
                # the errored time is what this row covers (counted with the row, so each row once across windows)
                b["errored_s"] += cover
        last = row
    if not seen_after_end and last is not None and trailing_unknown:
        w.add(last[0], end, UNKNOWN)
    # state seconds per bucket, exact (intervals split at bucket edges)
    for s, e, state in w.intervals:
        key = f"{state}_s"
        t = s
        while t < e:
            edge = bucket_of(t) + BUCKET_S
            piece = min(e, edge) - t
            b = buckets.get(bucket_of(t))
            if b is None:
                b = buckets[bucket_of(t)] = _new_bucket()
            b[key] += piece
            t += piece
    return w


# ---------------------------------------------------------------------------------------------- intervals -> outages
def merge_touching(intervals: Iterable[Sequence[Any]], tolerance: float = 1e-6) -> list[list[Any]]:
    """Merge consecutive intervals of the same state that touch (stored pieces meet at window edges)."""
    out: list[list[Any]] = []
    for item in sorted(intervals, key=lambda x: x[0]):
        s, e, state = item[0], item[1], item[2]
        reason = item[3] if len(item) > 3 else ""
        if out and out[-1][2] == state and s - out[-1][1] <= tolerance:
            out[-1][1] = max(out[-1][1], e)
            continue
        out.append([s, e, state, reason])
    return out


def no_signal_runs(intervals: Iterable[Sequence[Any]], merge_gap_s: float) -> list[dict[str, Any]]:
    """Runs of ``no_signal`` with flaps closer than ``merge_gap_s`` of ``up`` merged into one run. The merged ``up`` seconds
    stay up (``down_s`` counts only no-signal seconds). A gap of ``unknown`` time never merges two runs."""
    merged = merge_touching(intervals)
    runs: list[dict[str, Any]] = []
    pending_up = None  # (start, end) of the up interval after the current run
    for s, e, state, reason in merged:
        if state == NO_SIGNAL:
            if runs and pending_up is not None and pending_up[1] - pending_up[0] < merge_gap_s and \
                    abs(pending_up[0] - runs[-1]["end"]) < 1e-6 and abs(pending_up[1] - s) < 1e-6:
                runs[-1]["end"] = e
                runs[-1]["down_s"] += e - s
                runs[-1]["flaps"] += 1
            else:
                runs.append({"start": s, "end": e, "down_s": e - s, "flaps": 0, "reason": reason or ""})
            pending_up = None
        elif state == UP:
            pending_up = (s, e)
        else:
            pending_up = None
    return runs


def split_runs(runs: list[dict[str, Any]], outage_min_s: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(outages, glitches): a run is an outage when it lasts at least ``outage_min_s`` (start to end)."""
    outages = [r for r in runs if r["end"] - r["start"] >= outage_min_s]
    glitches = [r for r in runs if r["end"] - r["start"] < outage_min_s]
    return outages, glitches
