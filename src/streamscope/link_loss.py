"""Where did continuity errors come from: the SRT/RIST link, or the stream itself? (2.8.0, docs/design/release-2.8.0.md 4)

``GET /api/link-loss?channel=<id>&since=<s>&until=<s>[&step=<s>]``, the same in both forms (the single application and
metrics-service). Nothing is stored about causes: they are worked out on reading from the 1 s samples, which carry the
link counters of their second (``link_lost``, ``link_dropped``, ``link_rtt_ms``), and for older data from the SRT/RIST
minute rows.

The store gives (streamscope.store.Store and metrics-service's PgStore):

* ``link_errors(channel, since, until)``: times of the seconds that may hold errors;
* ``link_samples(channel, ranges)``: the samples (`ROW`) of the ``(from, to)`` ranges and the one before each range;
* ``link_buckets(channel, since, until, step)``: ``(t, lost, dropped, rtt_max)`` of the samples with link values;
* ``srt_history(channel, since, until, bucket)``: the minute rows.

It imports neither app.py nor api_ext; everything but the store calls and `handle` is pure.
"""
from __future__ import annotations

import math
import time
from bisect import bisect_left, bisect_right
from typing import Any, Sequence
from urllib.parse import urlsplit

from . import service_state as ss
from .reporting import channel_history

PATH = "/api/link-loss"
COLUMNS = ("link_lost", "link_dropped", "link_rtt_ms")
# One sample as the stores give it to the rule.
ROW = ("ts", "cc_errors", "loss_ts_packets", "socket_drops", "rtp_loss", "ses_flags", *COLUMNS)
ERROR_FLAGS = ss.ERRORED | ss.HEAVY_LOSS
CAUSES = ("link", "source", "mixed", "interrupted", "network", "monitor", "unknown")
LINK_PROTOCOLS = ("srt", "rist")

DEFAULT_WINDOW_S = 900.0
MAX_WINDOW_S = 30 * 86400.0
CAUSE_WINDOW_S = 7 * 86400.0
MAX_EVENTS = 500
MAX_BUCKETS = 10_000

BEFORE_S = 2.0              # the link window: from t - 2 s ...
AFTER_S = 2.0               # ... to t + 2 s
EXTEND_S = 10.0             # or to the next second with a report, at most t + 10 s
EDGE_S = 0.5                # samples are "about" one second apart: a second this close to an edge is inside
INTERRUPTED_S = 5.0
GAP_S = 5.0
MERGE_S = 10.0
ARRIVE_S = 5.0              # a sample may reach the database this long after its second
TS_PER_PACKET = 7           # TS packets in a usual SRT or RIST packet (1316 bytes)
MIXED_FACTOR = 2
READ_BEFORE_S = 12.0
READ_AFTER_S = 11.0
MAX_RANGES = 3000           # two indexed queries each: cheaper than reading the hours between them


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not 0 <= value < 2 ** 31:
        return None
    return int(value)


def columns(point: Any) -> tuple[int | None, int | None, float | None]:
    """``(link_lost, link_dropped, link_rtt_ms)`` of the 1 s SRT/RIST point of a sample; nulls when there is no point,
    the link is not connected, or no report arrived in that second ("not reported" is not "zero")."""
    if not isinstance(point, dict) or not point.get("connected") or point.get("stale"):
        return None, None, None
    rtt = point.get("rtt_ms")
    if isinstance(rtt, bool) or not isinstance(rtt, (int, float)) or not math.isfinite(rtt) or abs(rtt) > 1e9:
        rtt = None
    return (_count(point.get("packetsLost", 0)), _count(point.get("packetsDropped", 0)),
            None if rtt is None else float(rtt))


def protocol_of(url: Any) -> str:
    try:
        scheme = urlsplit(str(url or "")).scheme.lower()
    except ValueError:
        return ""
    return scheme if scheme in ("srt", "rist", "rtp", "udp") else ""


def parse(query: dict[str, str], now: float) -> tuple[str, float, float, int]:
    """``(channel, since, until, step)`` of a request; ValueError for a bad window."""
    channel = query.get("channel") or ""
    if not channel or len(channel) > 512 or "\x00" in channel:
        raise ValueError("choose a channel")

    def number(key: str, default: float) -> float:
        raw = query.get(key)
        if raw in (None, ""):
            return default
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{key} must be a number") from None
        if not math.isfinite(value):
            raise ValueError(f"{key} must be a number")
        return value

    until = number("until", now)
    since = number("since", until - DEFAULT_WINDOW_S)
    if since < 0 or until <= since:
        raise ValueError("time range is empty")
    if until - since > MAX_WINDOW_S:
        raise ValueError("choose a time window of up to 30 days")
    step = number("step", float(max(1, int((until - since) / 900))))
    if step < 1 or step != int(step):
        raise ValueError("step must be a whole number of seconds, at least 1")
    return channel, since, until, max(int(step), math.ceil((until - since) / MAX_BUCKETS))


def read_ranges(times: Sequence[float]) -> list[tuple[float, float]]:
    """What to read around the error seconds ``times`` (ascending): at most `MAX_RANGES` ranges. Reading more than
    needed changes nothing, so near ranges are joined."""
    gap = 60.0
    while True:
        out: list[list[float]] = []
        for t in times:
            if out and t - READ_BEFORE_S <= out[-1][1] + gap:
                out[-1][1] = max(out[-1][1], t + READ_AFTER_S)
            else:
                out.append([t - READ_BEFORE_S, t + READ_AFTER_S])
        if len(out) <= MAX_RANGES:
            return [(a, b) for a, b in out]
        gap *= 4


# ---------------------------------------------------------------------------------------------------------- the rule
def _minutes_cause(minutes: dict[int, tuple[int, float | None]], t: float) -> tuple[str, str, float | None]:
    """Data without 1 s link values: ``(cause, reason, rtt_max)`` from the minutes that touch the window."""
    found = [minutes[m] for m in range(int((t - BEFORE_S) // 60) * 60, int((t + AFTER_S) // 60) * 60 + 1, 60)
             if m in minutes]
    if not found:
        return "unknown", "no_statistics", None
    rtt = max((r for _, r in found if r is not None), default=None)
    if any(dropped > 0 for dropped, _ in found):
        return "unknown", "minute_only", rtt
    return "source", "", rtt


def error_seconds(rows: Sequence[Sequence[Any]], protocol: str, minutes: dict[int, tuple[int, float | None]],
                  since: float, until: float, now: float) -> list[dict[str, Any]]:
    """Every error second in [since, until] with its cause. ``rows``: samples (`ROW`) in time order, without repeats;
    ``minutes``: ``{minute: (dropped, rtt_max)}``."""
    times = [r[0] for r in rows]
    out: list[dict[str, Any]] = []
    for i in range(bisect_left(times, since), bisect_right(times, until)):
        t, cc_total, lost_ts, drops, rtp_total, _ = rows[i][:6]
        before = rows[i - 1] if i else None

        def rise(total: Any, at: int) -> int:
            if before is None:
                return 0
            value, old = int(total or 0), int(before[at] or 0)
            return value - old if value >= old else value           # lower: the receiver restarted

        cc, lost_ts, rtp = rise(cc_total, 1), int(lost_ts or 0), rise(rtp_total, 4)
        if cc <= 0 and lost_ts <= 0:
            continue
        first = bisect_left(times, t - BEFORE_S - EDGE_S)
        last = bisect_right(times, t + AFTER_S + EDGE_S)            # rows[first:last]: the link window
        link = protocol in LINK_PROTOCOLS
        closing = False
        if link:
            for j in range(bisect_left(times, t + AFTER_S - EDGE_S), bisect_right(times, t + EXTEND_S + EDGE_S)):
                if rows[j][7] is not None:
                    closing, last = True, max(last, j + 1)
                    break
        window = rows[first:last] if link else []
        reported = [r for r in window if r[7] is not None]
        lost = sum(int(r[6] or 0) for r in reported) if reported else None
        dropped = sum(int(r[7]) for r in reported) if reported else None
        rtt = max((r[8] for r in reported if r[8] is not None), default=None)
        cause, reason, rtp_gap, counted = "unknown", "", False, reported
        if (drops or 0) > 0:
            cause = "monitor"
        elif link and _interrupted(rows, times, i):
            cause = "interrupted"
        elif link and dropped:
            cause = "mixed" if lost_ts > MIXED_FACTOR * TS_PER_PACKET * dropped else "link"
        elif link and closing:
            cause, rtp_gap = "source", rtp > 0
        elif link and now < t + EXTEND_S + ARRIVE_S:
            reason = "waiting"
        elif link and not reported:
            cause, reason, rtt = _minutes_cause(minutes, t)
            rtp_gap = cause == "source" and rtp > 0
        elif link:
            reason = "no_statistics"
        elif protocol == "rtp":
            cause = "network" if rtp > 0 else "source"
        else:
            reason = "plain_udp" if protocol == "udp" else "no_channel_info"
        out.append({"t": t, "cause": cause, "reason": reason, "cc": max(cc, 0), "lost_ts": lost_ts,
                    "rows": [(r[0], int(r[6] or 0), int(r[7])) for r in counted], "rtt": rtt, "rtp_gap": rtp_gap})
    return out


def _interrupted(rows: Sequence[Sequence[Any]], times: Sequence[float], i: int) -> bool:
    """A no-signal second, or a gap between samples, in the 5 s before the error second ``rows[i]``."""
    start = times[i] - INTERRUPTED_S - EDGE_S
    j = i
    while j >= 0 and times[j] >= start:
        if (rows[j][5] or 0) & ss.NO_SIGNAL:
            return True
        if j and times[j] - times[j - 1] > GAP_S:
            return True
        j -= 1
    return False


def events(seconds: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Neighbouring error seconds with the same cause, at most `MERGE_S` apart, as one event."""
    out: list[dict[str, Any]] = []
    seen: dict[float, tuple[int, int]] = {}             # link values of the current event, each sample once

    def close() -> None:
        if out:
            out[-1]["link_lost"] = sum(v[0] for v in seen.values()) if seen else None
            out[-1]["link_dropped"] = sum(v[1] for v in seen.values()) if seen else None
            seen.clear()

    for item in seconds:
        event = out[-1] if out else None
        if (event is None or event["cause"] != item["cause"] or event["reason"] != item["reason"]
                or item["t"] - event["end"] > MERGE_S + EDGE_S):
            close()
            event = {"start": round(item["t"] - 1.0, 3), "end": item["t"], "cause": item["cause"],
                     "reason": item["reason"], "seconds": 0, "cc": 0, "lost_ts": 0, "link_lost": None,
                     "link_dropped": None, "rtt_max_ms": None, "rtp_gap": False}
            out.append(event)
        event["end"] = item["t"]
        event["seconds"] += 1
        event["cc"] += item["cc"]
        event["lost_ts"] += item["lost_ts"]
        event["rtp_gap"] = event["rtp_gap"] or item["rtp_gap"]
        if item["rtt"] is not None:
            event["rtt_max_ms"] = max(item["rtt"], event["rtt_max_ms"] or 0)
        for ts, lost, dropped in item["rows"]:
            seen[ts] = (lost, dropped)
    close()
    for event in out:
        event["end"] = round(event["end"], 3)
    return out


# ------------------------------------------------------------------------------------------------------- the answer
def _minute_rows(store: Any, channel: str, since: float, until: float, bucket: int) -> list[dict[str, Any]]:
    return store.srt_history(channel, since, until, bucket)


def report(store: Any, channel: str, protocol: str | None, since: float, until: float, step: int,
           now: float | None = None, gone: float = 0.0) -> dict[str, Any]:
    """The answer. ``protocol`` None: it cannot be told (source-registry did not answer). ``gone``: when an earlier
    channel with this id was deleted; its samples are not this channel's."""
    now = time.time() if now is None else now
    lo = max(since, gone)
    if protocol is None:
        protocol = "srt" if lo < until and _minute_rows(store, channel, lo, until, 3600) else ""
    link = protocol in LINK_PROTOCOLS
    values: dict[str, list | None] = dict.fromkeys(("lost", "dropped", "rtt_ms", "buffer_ms", "latency_ms"))
    t0, resolution = int(since // step) * step, "none"
    if link and lo < until:
        found = store.link_buckets(channel, lo, until, step) if step < 60 else []
        if found:
            resolution = "second"
            values.update(_series(t0, until, step, ("lost", "dropped", "rtt_ms"),
                                  ((t, (lost, dropped, rtt)) for t, lost, dropped, rtt in found)))
        else:
            minute_step = -(-step // 60) * 60
            rows = _minute_rows(store, channel, lo, until, minute_step)
            if rows:
                resolution, step, t0 = "minute", minute_step, int(since // minute_step) * minute_step
                values.update(_series(t0, until, step, tuple(values), (
                    (r["t"], (r["packetsLost"], r["packetsDropped"], r["rtt_max_ms"], r["buffer_ms"], r["latency_ms"]))
                    for r in rows)))
    causes: dict[str, Any] = {"available": True, "reason": "", "truncated": False,
                              "totals": dict.fromkeys(CAUSES, 0), "events": []}
    if until - since > CAUSE_WINDOW_S:
        causes.update(available=False, reason="range")
    elif lo < until:
        seconds = _find(store, channel, protocol, lo, until, now, gone)
        for item in seconds:
            causes["totals"][item["cause"]] += 1
        found_events = events(seconds)
        causes.update(events=found_events[-MAX_EVENTS:], truncated=len(found_events) > MAX_EVENTS)
    return {"v": 1, "channel": channel, "protocol": protocol, "since": since, "until": until, "t0": t0, "step": step,
            "resolution": resolution, "columns": values, "causes": causes}


def _series(t0: int, until: float, step: int, names: Sequence[str], items: Any) -> dict[str, list]:
    size = int((until - t0) // step) + 1
    out: dict[str, list] = {name: [None] * size for name in names}
    for t, row in items:
        i = int((t - t0) // step)
        if 0 <= i < size:
            for name, value in zip(names, row):
                out[name][i] = None if value is None else round(value, 3) if isinstance(value, float) else value
    return out


def _find(store: Any, channel: str, protocol: str, since: float, until: float, now: float,
          gone: float) -> list[dict[str, Any]]:
    times = store.link_errors(channel, since, until)
    if not times:
        return []
    rows: list[Sequence[Any]] = []
    for row in store.link_samples(channel, read_ranges(times)):
        if row[0] > gone and (not rows or row[0] > rows[-1][0]):
            rows.append(row)
    minutes: dict[int, tuple[int, float | None]] = {}
    if protocol in LINK_PROTOCOLS:
        for r in _minute_rows(store, channel, max(since - 60, gone), until + 60, 60):
            minutes[int(r["t"])] = (int(r["packetsDropped"] or 0), r["rtt_max_ms"])
    return error_seconds(rows, protocol, minutes, since, until, now)


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if path != PATH or method != "GET":
        return False
    now = time.time()
    channel, since, until, step = parse(query, now)
    manager = handler.manager
    item = next((s for s in manager.settings.get("streams", []) if str(s.get("id")) == channel), None)
    if item is None:
        handler._json({"error": "unknown input"}, 404)
        return True
    handler._json(report(manager.store, channel, protocol_of(item.get("url")), since, until, step, now,
                         channel_history.removed(manager).get(channel, 0.0)))
    return True
