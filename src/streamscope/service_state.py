"""One classification per second and the Down state machine (2.2.0, docs/design/product-implementation-plan.md 3.1).

Pure: no database, no clock. The receiver (live, ``ServiceTracker``) and the report rollups (history, ``segments`` and
``down_periods``) use the same rules, so the wall, the messages and the reports agree.

Each 1-second sample gets ``ses_flags``, an integer of the bits below. ``None`` means "not measured", never "good".

Down starts after ``DOWN_AFTER_S`` consecutive severe seconds, and those count as down. It ends after ``UP_AFTER_S``
consecutive non-severe seconds, and those count as up. Shorter good stretches inside a Down period are part of it.
Different severe causes add up. A gap of more than ``GAP_S`` between samples is unknown: it neither starts nor ends Down
and is not counted as down.
"""
from __future__ import annotations

from collections import deque
from typing import Any, Collection, Iterable, Iterator, Sequence

NO_SIGNAL, SYNC_LOSS, HEAVY_LOSS, NO_PAT, NO_PMT = 1, 2, 4, 8, 16
NO_VIDEO, NO_AUDIO, PARTIAL, ERRORED, MONITOR = 32, 64, 128, 256, 512

SEVERE = NO_SIGNAL | SYNC_LOSS | HEAVY_LOSS | NO_PAT | NO_PMT | NO_VIDEO | NO_AUDIO
DEGRADED = PARTIAL | ERRORED          # an error in a second that is still available

NAMES = {NO_SIGNAL: "NO_SIGNAL", SYNC_LOSS: "SYNC_LOSS", HEAVY_LOSS: "HEAVY_LOSS", NO_PAT: "NO_PAT", NO_PMT: "NO_PMT",
         NO_VIDEO: "NO_VIDEO", NO_AUDIO: "NO_AUDIO", PARTIAL: "PARTIAL", ERRORED: "ERRORED", MONITOR: "MONITOR"}
BITS = {name: bit for bit, name in NAMES.items()}
# The order in which causes are named. MONITOR is a problem of the monitor, never a cause.
CAUSE_ORDER = ("NO_SIGNAL", "SYNC_LOSS", "NO_PAT", "NO_PMT", "NO_VIDEO", "NO_AUDIO", "HEAVY_LOSS", "PARTIAL", "ERRORED")

DOWN_AFTER_S = 10
UP_AFTER_S = 10
GAP_S = 5.0                 # as reporting/state.py
SAMPLE_S = 1.0              # what one sample covers after a gap and at the start
HEAVY_LOSS_RATIO = 0.30     # G.826 convention
TOLERANCE_S = 0.5           # samples jitter around 1 s: nine are under, ten reach the limit
ERRORED_WINDOW_S = 60


def cause_names(flags: int | None) -> list[str]:
    """Names of the causes set in ``flags``, in ``CAUSE_ORDER`` (MONITOR is left out)."""
    return [name for name in CAUSE_ORDER if (flags or 0) & BITS[name]]


def is_severe(flags: int | None) -> bool:
    return bool((flags or 0) & SEVERE)


def is_errored(flags: int | None) -> bool:
    """An error in a second that is not severe (the reports' ``err_only_s``)."""
    return bool((flags or 0) & DEGRADED) and not is_severe(flags)


def second_flags(*, packets: int, sync_errors: int = 0, lost: int = 0, tei: int = 0, cc: int = 0, pat: bool = True,
                 pmt: bool = True, video: Collection[int] = (), audio: Collection[int] = (),
                 active: Collection[int] = (), socket_drops: int = 0) -> int:
    """``ses_flags`` of one second. All counts are those of this second only (deltas, not totals).

    ``packets``: TS packets received (TEI packets included). ``sync_errors``: TS_sync_loss increase. ``lost``: TS packets
    lost. ``tei``: transport error packets. ``cc``: continuity errors. ``pat``/``pmt``: a valid PAT section, and a valid
    PMT section of any program, arrived. ``video``/``audio``: the PIDs the last known PMTs list. ``active``: the PIDs
    that carried a packet. ``socket_drops``: datagrams the monitor itself dropped."""
    monitor = MONITOR if socket_drops > 0 else 0
    if packets <= 0:
        return NO_SIGNAL | monitor
    flags = monitor
    if sync_errors > 0:
        flags |= SYNC_LOSS
    if not pat:
        flags |= NO_PAT
    if not pmt:
        flags |= NO_PMT
    for pids, none_left in ((video, NO_VIDEO), (audio, NO_AUDIO)):
        pids = set(pids)
        missing = sum(1 for pid in pids if pid not in active)
        if missing:
            flags |= none_left if missing == len(pids) else PARTIAL
    if not monitor:         # with drops inside the monitor the input is not blamed for loss
        bad = max(lost, 0) + max(tei, 0)
        if bad and bad / (packets + max(lost, 0)) >= HEAVY_LOSS_RATIO:
            flags |= HEAVY_LOSS
        elif bad or cc > 0 or sync_errors > 0:
            flags |= ERRORED
    return flags


def track_counts(video: Collection[int], audio: Collection[int], active: Collection[int]) -> dict[str, list[int]]:
    """``{"video": [missing, listed], "audio": [missing, listed]}``, for sentences like "1 of 3 sound tracks"."""
    return {kind: [sum(1 for pid in set(pids) if pid not in active), len(set(pids))]
            for kind, pids in (("video", video), ("audio", audio))}


def segments(rows: Iterable[Sequence[Any]], prev_ts: float | None = None) -> Iterator[tuple[float, float, int | None]]:
    """``(start, end, flags)`` pieces of samples ``(ts, flags)`` in time order. A sample covers the time since the one
    before it when that is at most ``GAP_S``, else its last ``SAMPLE_S``; the rest of a gap is ``(start, end, None)``.
    The same attribution as ``reporting.state.classify``."""
    for row in rows:
        ts, flags = row[0], row[1]
        cover = SAMPLE_S
        if prev_ts is not None:
            delta = ts - prev_ts
            if delta <= 0:
                continue
            if delta <= GAP_S:
                cover = delta
            elif ts - cover > prev_ts:
                yield prev_ts, ts - cover, None
        yield ts - cover, ts, flags
        prev_ts = ts


class _Machine:
    """The Down state machine over contiguous (start, end, flags|None) pieces."""

    def __init__(self) -> None:
        self.down = False
        self.down_start: float | None = None
        self.down_flags = 0
        self.severe_start: float | None = None
        self.severe_len = 0.0
        self.severe_flags = 0                   # of the current or latest run of severe seconds
        self.good_start: float | None = None
        self.good_len = 0.0

    def feed(self, start: float, end: float, flags: int | None) -> tuple[float, float, int] | None:
        """Returns ``(start, end, flags)`` of a Down period when this piece ends it."""
        if flags is None:
            self.severe_start = self.good_start = None
            self.severe_len = self.good_len = 0.0
            return None
        if flags & SEVERE:
            self.good_start, self.good_len = None, 0.0
            if self.severe_start is None:
                self.severe_start, self.severe_flags = start, 0
            self.severe_len += end - start
            self.severe_flags |= flags & SEVERE
            if self.down:
                self.down_flags |= flags & SEVERE
            elif self.severe_len >= DOWN_AFTER_S - TOLERANCE_S:
                self.down, self.down_start, self.down_flags = True, self.severe_start, self.severe_flags
            return None
        self.severe_start, self.severe_len = None, 0.0
        if self.good_start is None:
            self.good_start = start
        self.good_len += end - start
        if self.down and self.good_len >= UP_AFTER_S - TOLERANCE_S:
            self.down = False
            return self.down_start, self.good_start, self.down_flags
        return None


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def down_periods(severe: Iterable[Sequence[Any]], start: float, end: float,
                 unknown: Iterable[Sequence[Any]] = ()) -> list[dict[str, Any]]:
    """Down periods in the window [start, end) from stored intervals. Include a margin before and after the reported
    period in the window, then cut the result with ``down_seconds``.

    ``severe``: ``(start, end, flags)`` of the severe seconds. ``unknown``: ``(start, end)`` without measurements. All
    other time of the window is non-severe. Each result has ``start``, ``end``, ``flags`` (all severe causes), ``pieces``
    (the period without its unknown parts), ``down_s`` (their length) and ``ongoing`` (still Down at ``end``)."""
    bad = sorted((max(s[0], start), min(s[1], end), int(s[2])) for s in severe if min(s[1], end) > max(s[0], start))
    gaps = sorted((max(u[0], start), min(u[1], end)) for u in unknown if min(u[1], end) > max(u[0], start))
    marks = sorted({start, end, *(x for item in bad for x in item[:2]), *(x for item in gaps for x in item)})
    machine, periods, i, j = _Machine(), [], 0, 0

    def close(s: float, e: float, flags: int, ongoing: bool) -> None:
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
            close(*done, False)
    if machine.down:
        close(machine.down_start, end, machine.down_flags, True)
    return periods


def down_seconds(periods: Iterable[dict[str, Any]], start: float, end: float) -> float:
    """Down seconds of ``down_periods`` results inside [start, end); the days of a period add up to the period."""
    return sum(_overlap(a, b, start, end) for p in periods for a, b in p["pieces"])


class ServiceTracker:
    """Live state of one input. ``update`` once per sample; ``snapshot`` is the ``service`` object of the input state."""

    def __init__(self) -> None:
        self.machine = _Machine()
        self.at: float | None = None
        self.flags: int | None = None
        self.samples = 0
        self.up_since: float | None = None
        self.severe_at: float | None = None
        self.severe_since: float | None = None
        self.partial_since: float | None = None
        self.errored: deque[tuple[float, float]] = deque()      # (end, start) of seconds with the ERRORED bit, not severe
        self.tracks: dict[str, list[int]] | None = None

    def update(self, ts: float, flags: int | None, tracks: dict[str, list[int]] | None = None) -> None:
        """``ts``: end of the sampled second. ``flags``: its ``second_flags``. ``tracks``: ``track_counts`` of it."""
        for start, end, value in segments([(ts, flags)], self.at):
            done = self.machine.feed(start, end, value)
            if done:
                self.up_since = done[1]
            if value is None:
                self.partial_since = None
                continue
            self.samples += 1
            if self.up_since is None:
                self.up_since = start
            if value & SEVERE:
                self.severe_at, self.severe_since = end, self.machine.severe_start
            elif value & ERRORED:
                self.errored.append((end, start))
            if not value & PARTIAL:
                self.partial_since = None
            elif self.partial_since is None:
                self.partial_since = start
        if self.at is not None and ts <= self.at:
            return
        self.at, self.flags = ts, flags
        if tracks is not None:
            self.tracks = tracks
        while self.errored and self.errored[0][0] <= ts - ERRORED_WINDOW_S:
            self.errored.popleft()

    def snapshot(self) -> dict[str, Any]:
        machine = self.machine

        def stamp(value: float | None) -> float | None:
            return None if value is None else round(value, 3)

        return {
            "v": 1,
            "state": "down" if machine.down else "up",
            "since": stamp(machine.down_start if machine.down else self.up_since),
            "flags": self.flags,
            "severe_s": round(machine.severe_len),
            "good_s": round(machine.good_len),
            "errored_60s": len(self.errored),
            "partial_since": stamp(self.partial_since),
            "samples": self.samples,
            # additions to the plan's contract, used for the sentence
            "at": stamp(self.at),
            "severe_at": stamp(self.severe_at),
            "severe_since": stamp(self.severe_since),
            "severe_flags": machine.down_flags if machine.down else machine.severe_flags,
            "errored_since": stamp(self.errored[0][1]) if self.errored else None,
            "tracks": self.tracks,
        }
