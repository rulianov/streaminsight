"""Column-format history for the Timeline graphs (docs/design/timeline-graphs.md section 6). Pure functions, no I/O of their own:
Docker (app.py, SQLite) and Kubernetes (metrics-service, alarm-service, PostgreSQL) call the same code over their stores, so the two
installs give the same answers. The old answer formats are built elsewhere and are not changed by anything here.

Buckets are aligned to the epoch: bucket i starts at t0 + i * step. A missing bucket is None (a gap); a measured zero is 0.
"""
from __future__ import annotations

import json
import math
from typing import Any, Callable

from . import alarm_catalog, tr101290

# Bucket widths the server answers with; a request is rounded up to one of them.
STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200)
MAX_BUCKETS = 2000
DEFAULT_BUCKETS = 1000
LIVE_SECONDS = 3600            # how far back the per-PID 1 s memory of a receiver reaches
LIVE_SLACK_S = 60
LIVE_REPLY_LIMIT = 900_000     # bytes: a probe reply travels in one NATS message (default limit 1 MiB)
OTHER = -1                     # monitor.OTHER_PIDS
ALARM_REPEAT_S = 10            # a continuing condition is stored at most this often (monitor.ALARM_REPEAT_S)
SPAN_GAP_S = 25                # events at most this far apart are one span: two repeats plus tolerance
MAX_SPANS = 5000
DEFAULT_EPISODES = 500
MAX_COLUMN_ROWS = 50_000        # ?format=columns: above this, neighbouring alarms are joined (never dropped)
EPISODE_LOOKBACK_S = 7 * 86400   # an episode running at the start of the window is followed back at most this far

# The per-second columns of a metrics row and the aggregate the graphs draw for each.
SERIES_FIELDS = {
    "bitrate_bps": "avg", "iat_jitter_ms": "max", "iat_max_ms": "max", "df_ms": "max", "mlr_pps": "max", "loss_ts_packets": "sum",
    "pcr_oj_ms": "max", "pcr_ac_ns": "max", "pcr_drift_ppm": "avg", "rtp_jitter_ms": "max", "receiver_lag_ms": "max",
    "sample_interval_s": "max", "socket_drops": "sum", "socket_drops_total": "max", "telemetry_drops": "max",
    "receiver_cpu_percent": "max", "receiver_rss_bytes": "max", "pcr_interval_max_ms": "max",
}


def choose_step(since: float, until: float, requested: float | None = None) -> int:
    """A listed step: the requested one rounded up, else the finest with at most 1000 buckets; never more than 2000 buckets."""
    span = max(until - since, 1.0)
    target = requested if requested is not None else span / DEFAULT_BUCKETS
    target = max(target, span / MAX_BUCKETS)
    return next((s for s in STEPS if s >= target - 1e-9), STEPS[-1])


def step_for(store: Any, since: float, until: float, requested: float | None = None) -> int:
    """choose_step, raised to what the store still holds there: only whole minutes once the 1 s rows are gone (Kubernetes)."""
    step = choose_step(since, until, requested)
    floor = getattr(store, "min_step", None)
    return max(step, floor(since)) if floor else step


def parse_step(query: dict[str, str]) -> float | None:
    raw = query.get("step")
    if raw in (None, ""):
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("step must be a number of seconds") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError("step must be a number of seconds")
    return value


def parse_fields(query: dict[str, str]) -> list[str]:
    fields = [f for f in (query.get("fields") or "").split(",") if f] or list(SERIES_FIELDS)
    unknown = [f for f in fields if f not in SERIES_FIELDS]
    if unknown:
        raise ValueError(f"unknown field {unknown[0]}")
    return list(dict.fromkeys(fields))


def grid(since: float, until: float, step: int) -> tuple[int, int]:
    """(t0, number of buckets) of the epoch-aligned grid that covers [since, until]."""
    t0 = math.floor(since / step) * step
    return t0, max(1, math.ceil(until / step) - math.floor(since / step))


def _rounded(value: float | None, digits: int) -> float | int | None:
    if value is None:
        return None
    return round(value) if digits == 0 else round(value, digits)


# ------------------------------------------------------------------ metric series
def series_columns(rows: list[dict[str, Any]], since: float, until: float, step: int, fields: list[str]) -> dict[str, Any]:
    """`rows` come from a store's column_rows: {"t", "n", "<field>.avg|min|max|sum"}. A statistic the store cannot give is None."""
    t0, n = grid(since, until, step)
    by_bucket = {int((r["t"] - t0) // step): r for r in rows}
    out: dict[str, Any] = {}
    for field in fields:
        kind = SERIES_FIELDS[field]
        stats = ("avg", "min", "max") if field == "bitrate_bps" else (kind,)
        column = {stat: [None] * n for stat in ("avg", "min", "max", *(("sum",) if kind == "sum" else ()))}
        several = False
        for i, row in by_bucket.items():
            if not 0 <= i < n:
                continue
            several = several or (row.get("n") or 0) > 1
            for stat in stats:
                column[stat][i] = _rounded(row.get(f"{field}.{stat}"), 0 if field == "bitrate_bps" else 4)
        for stat in list(column):
            if stat not in stats or (stat in ("min", "max") and field == "bitrate_bps" and not several):
                column[stat] = None
        out[field] = column
    return {"v": 2, "since": since, "until": until, "t0": t0, "step": step, "fields": out}


# ------------------------------------------------------------------ live (1 s memory) samples
def condense(samples: list[dict[str, Any]], step: int) -> list[dict[str, Any]]:
    """Per-bucket partial aggregates of live samples that carry per-PID detail: {"t", "n", "pids": {pid: [sum, min, max, count]}}."""
    buckets: dict[int, dict[str, Any]] = {}
    for sample in samples:
        if sample.get("stored"):
            continue
        t = int(sample["t"] // step) * step
        bucket = buckets.get(t)
        if bucket is None:
            bucket = buckets[t] = {"t": t, "n": 0, "ts": [0, None, None], "pids": {}}
        bucket["n"] += 1
        ts = sample["ts"]
        bucket["ts"] = [bucket["ts"][0] + ts, ts if bucket["ts"][1] is None else min(bucket["ts"][1], ts),
                        ts if bucket["ts"][2] is None else max(bucket["ts"][2], ts)]
        for pid, rate in sample["pids"].items():
            p = bucket["pids"].get(int(pid))
            if p is None:
                bucket["pids"][int(pid)] = [rate, rate, rate, 1]
            else:
                p[0] += rate
                p[1], p[2], p[3] = min(p[1], rate), max(p[2], rate), p[3] + 1
    return [buckets[t] for t in sorted(buckets)]


def condense_live(live: dict[str, Any], step: int, limit: int = LIVE_REPLY_LIMIT) -> dict[str, Any]:
    """A receiver's live history condensed before it leaves the receiver; the step grows until the reply fits one message."""
    index = STEPS.index(choose_step(0, 0, step))
    while True:
        out = {"resolution_s": STEPS[index], "buckets": condense(live.get("samples", []), STEPS[index]),
               "names": live.get("names", {}), "other_pids": live.get("other_pids", [])}
        if index == len(STEPS) - 1 or len(json.dumps(out, default=str)) <= limit:
            return out
        index += 1


def _pid_columns(buckets: list[dict[str, Any]], t0: int, n: int, step: int) -> list[dict[str, Any]]:
    """Merge partials onto the grid. In a bucket with per-PID data an absent PID counted 0 for those seconds."""
    total = [0] * n
    parts: dict[int, list[list[float] | None]] = {}
    for bucket in buckets:
        i = int((bucket["t"] - t0) // step)
        if not 0 <= i < n:
            continue
        total[i] += bucket["n"]
        for pid, (s, lo, hi, count) in bucket["pids"].items():
            column = parts.setdefault(int(pid), [None] * n)
            cell = column[i]
            column[i] = [s, lo, hi, count] if cell is None else [cell[0] + s, min(cell[1], lo), max(cell[2], hi), cell[3] + count]
    several = any(t > 1 for t in total)
    series = []
    for pid, column in parts.items():
        avg, low, high = [None] * n, [None] * n, [None] * n
        for i in range(n):
            if not total[i]:
                continue
            s, lo, hi, count = column[i] or [0, 0, 0, 0]
            avg[i] = round(s / total[i])
            low[i] = round(lo if count >= total[i] else 0)
            high[i] = round(hi)
        series.append({"pid": pid, "avg": avg, "min": low if several else None, "max": high if several else None})
    return series


def _named(series: list[dict[str, Any]], names: dict[Any, str]) -> list[dict[str, Any]]:
    lookup = {int(k): v for k, v in names.items()}
    for item in series:
        pid = item["pid"]
        item["name"] = lookup.get(pid) or ("Other PIDs" if pid == OTHER else "not in PSI")
    return sorted(series, key=lambda s: (s["pid"] < 0, s["pid"]))


def bitrate_columns(store: Any, stream_id: str, since: float, until: float, requested: float | None,
                    live: Callable[[int, int], dict[str, Any]] | None, names: dict[int, str], now: float) -> dict[str, Any]:
    """`?format=columns` of /api/streams/{id}/bitrates.

    store: column_rows(stream_id, lo, hi, step, fields) and pid_columns(stream_id, lo, hi, step, listed).
    live(seconds, step): the receiver's history, samples (step ignored) or condensed buckets; None when the input has no receiver.
    """
    step = step_for(store, since, until, requested)
    t0, n = grid(since, until, step)
    rows = store.column_rows(stream_id, t0, t0 + n * step, step, ["bitrate_bps"])

    reply = None
    if live is not None and since >= now - LIVE_SECONDS - LIVE_SLACK_S:
        reply = live(max(1, min(LIVE_SECONDS, int(now - since) + 2)), step)
    buckets: list[dict[str, Any]] = []
    pid_step = step
    if reply:
        if "buckets" in reply:
            pid_step, buckets = int(reply.get("resolution_s") or step), reply["buckets"]
        else:
            buckets = condense([s for s in reply.get("samples", []) if t0 <= s["t"] < t0 + n * step], step)
        buckets = [b for b in buckets if t0 <= b["t"] < t0 + n * step]

    # The memory covers the window when it starts no later than the window or the first stored sample (a new input), plus slack.
    # After a restart of the input it covers only part, and the per-PID graph uses the stored minutes for all of it.
    first = max(since, rows[0]["t"] + step) if rows else since
    covered = bool(buckets) and buckets[0]["t"] <= first + LIVE_SLACK_S + pid_step

    if covered:
        source = "live"
        p0, pn = grid(since, until, pid_step)
        series = _named(_pid_columns(buckets, p0, pn, pid_step), {**names, **reply.get("names", {})})
    else:
        source = "minute"
        pid_step = next(s for s in STEPS if s >= max(step, 60) and s % 60 == 0)
        p0, pn = grid(since, until, pid_step)
        listed = sorted(int(p) for p in names) or None
        partial = store.pid_columns(stream_id, p0, p0 + pn * pid_step, pid_step, listed)
        by_t: dict[int, dict[str, Any]] = {}
        for row in partial:
            bucket = by_t.setdefault(int(row["t"]), {"t": int(row["t"]), "n": row["total"], "pids": {}})
            bucket["pids"][int(row["pid"])] = [row["sum"], row["min"], row["max"], row["count"]]
        others = {OTHER: "Other PIDs"} if any(int(r["pid"]) == OTHER for r in partial) else {}
        series = _named(_pid_columns(list(by_t.values()), p0, pn, pid_step), {**names, **others})

    # TS total: the stored 1 s totals, so a short outage stays visible as the bucket minimum; live samples fill what is not stored yet.
    ts = series_columns(rows, since, until, step, ["bitrate_bps"])["fields"]["bitrate_bps"]
    if reply and pid_step == step:
        stored = {int((r["t"] - t0) // step) for r in rows}
        several = ts["min"] is not None
        for b in buckets:
            i = int((b["t"] - t0) // step)
            if 0 <= i < n and i not in stored and b.get("n"):
                ts["avg"][i] = round(b["ts"][0] / b["n"])
                if several:
                    ts["min"][i], ts["max"][i] = b["ts"][1], b["ts"][2]
    return {"v": 2, "since": since, "until": until,
            "ts": {"t0": t0, "step": step, **{k: ts[k] for k in ("avg", "min", "max")}},
            "pids": {"t0": p0, "step": pid_step, "source": source, "series": series}}


# ------------------------------------------------------------------ alarm spans
# One window query, valid in SQLite (3.25+) and PostgreSQL: a new span starts where the previous event of the same input, type and PID
# is more than SPAN_GAP_S older. `{where}` and the placeholder style are the store's own.
SPAN_SQL = """SELECT stream_id, code, pid, MIN(priority) AS priority, MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS count FROM (
 SELECT stream_id, code, pid, priority, ts, SUM(new_span) OVER (PARTITION BY stream_id, code, pid ORDER BY ts, id ROWS UNBOUNDED PRECEDING) AS span FROM (
  SELECT stream_id, code, pid, priority, ts, id,
   CASE WHEN ts - LAG(ts) OVER (PARTITION BY stream_id, code, pid ORDER BY ts, id) <= {gap} THEN 0 ELSE 1 END AS new_span
  FROM alarms{where}) AS events) AS numbered
GROUP BY stream_id, code, pid, span ORDER BY stream_id, code, pid, first_ts"""


def _join(spans: list[dict[str, Any]], distance: float) -> list[dict[str, Any]]:
    """Join neighbouring spans of one key whose pause is shorter than `distance`; `spans` is sorted by key, then start."""
    out: list[dict[str, Any]] = []
    for span in spans:
        last = out[-1] if out else None
        if last and (last["stream_id"], last["code"], last["pid"]) == (span["stream_id"], span["code"], span["pid"]) \
                and span["start"] - last["end"] < distance:
            last["end"] = max(last["end"], span["end"])
            last["count"] += span["count"]
            last["active_s"] += span["active_s"]
            last["priority"] = min(last["priority"], span["priority"])
        else:
            out.append(dict(span))
    return out


def spans_report(rows: list[dict[str, Any]], since: float, until: float, step: int, limit: int = MAX_SPANS) -> dict[str, Any]:
    """`/api/alarms/spans`: rows of SPAN_SQL (first/last event per span) to bars. Nothing is cut off: above `limit` rows the merge
    distance doubles until the answer fits (or every input, type and PID has one bar)."""
    spans = []
    for r in rows:
        start, end = round(r["first_ts"], 1), round(r["last_ts"] + ALARM_REPEAT_S, 1)
        if end < since or start > until:
            continue
        spans.append({"stream_id": r["stream_id"], "code": r["code"], "pid": r["pid"], "priority": r["priority"],
                      "start": start, "end": end, "count": r["count"], "active_s": round(end - start, 1)})
    spans.sort(key=lambda s: (s["stream_id"], s["code"], -1 if s["pid"] is None else s["pid"], s["start"]))
    distance = 2 * step if step > 1 else 0
    if distance:
        spans = _join(spans, distance)
    while len(spans) > limit and distance <= 2 * (until - since):
        distance = max(distance * 2, 2 * SPAN_GAP_S)
        spans = _join(spans, distance)
    for span in spans:
        span["active_s"] = round(span["active_s"], 1)
    return {"v": 1, "since": since, "until": until, "gap_s": SPAN_GAP_S, "bucket_s": max(step, round(distance / 2)), "rows": spans}


def spans_window(since: float, until: float) -> tuple[float, float]:
    """The event times to read for a window: an event up to 10 s before it still draws into it."""
    return since - ALARM_REPEAT_S, until


# ------------------------------------------------------------------ alarm episodes (2.2.0, product-implementation-plan.md 3.4)
# An episode is a run of SPAN_SQL: events of one input, code and PID at most SPAN_GAP_S apart. Unlike the bars above, runs are
# never joined. A store needs alarm_spans and alarm_list; alarm_messages (one query for many episodes) is used when it has it.
_CLASS_ORDER = {"viewer": 0, "monitor": 1, "technical": 2}


def _key(run: dict[str, Any]) -> tuple[str, str, Any]:
    return run["stream_id"], run["code"], run["pid"]


def _follow_back(store: Any, filters: dict[str, Any], runs: list[dict[str, Any]]) -> None:
    """Extend, in place, the runs that reach the start of the window with their older events. The history is read in growing
    steps (1 hour, 1 day, EPISODE_LOOKBACK_S), so only an episode that really is that old costs that much. A run still going
    at the limit starts exactly EPISODE_LOOKBACK_S before the window: "7 days or more"."""
    since = filters["since"]
    lower = spans_window(since, since)[0]
    pending: dict[tuple, dict[str, Any]] = {}
    for run in runs:                                        # the earliest run of each key
        if run["first_ts"] - lower <= SPAN_GAP_S:
            found = pending.get(_key(run))
            if found is None or run["first_ts"] < found["first_ts"]:
                pending[_key(run)] = run
    for back in (3600, 86400, EPISODE_LOOKBACK_S):
        if not pending:
            return
        older = {**filters, "since": since - back + ALARM_REPEAT_S, "until": math.nextafter(lower, -math.inf),
                 "stream_ids": sorted({k[0] for k in pending})}
        if not filters.get("priorities"):                   # codes and priorities are alternatives: narrowing would widen
            older["codes"] = sorted({k[1] for k in pending})
        lower = spans_window(older["since"], older["until"])[0]
        latest: dict[tuple, dict[str, Any]] = {}
        for run in store.alarm_spans(older):
            key = _key(run)
            if key in pending and (key not in latest or run["last_ts"] > latest[key]["last_ts"]):
                latest[key] = run
        for key, run in list(pending.items()):
            previous = latest.get(key)
            if previous and run["first_ts"] - previous["last_ts"] <= SPAN_GAP_S:
                run["first_ts"] = previous["first_ts"]
                run["count"] += previous["count"]
                run["priority"] = min(run["priority"], previous["priority"])
            if run["first_ts"] - lower > SPAN_GAP_S:        # a real pause before it: this is where it began
                del pending[key]
    for run in pending.values():
        run["first_ts"] = since - EPISODE_LOOKBACK_S


def _last_messages(store: Any, runs: list[dict[str, Any]]) -> list[str]:
    """The message of the newest event of every run, in the order of `runs`."""
    many = getattr(store, "alarm_messages", None)
    if many is not None:
        return many([(*_key(r), r["last_ts"]) for r in runs])
    out = []
    for run in runs:
        rows = store.alarm_list({"since": run["last_ts"], "until": run["last_ts"], "stream_id": run["stream_id"],
                                 "code": run["code"], "pid": run["pid"]}, -1)
        same = [r for r in rows if r["pid"] == run["pid"]]   # a None pid does not filter
        out.append(max(same, key=lambda r: r["id"])["message"] if same else "")
    return out


def _episodes(store: Any, filters: dict[str, Any], now: float) -> tuple[list[dict[str, Any]], dict[str, int], float]:
    """Every episode of the window (class and active set) with the totals and the moment "still going" is judged at."""
    since, until = filters["since"], filters["until"]
    horizon = min(until, now)                                # "running": at the end of the window, at the latest now
    runs = [r for r in store.alarm_spans(filters) if r["last_ts"] + ALARM_REPEAT_S >= since and r["first_ts"] <= until]
    _follow_back(store, filters, runs)
    totals = {"viewer": 0, "technical": 0, "monitor": 0, "records": 0}
    classes: dict[str, str] = {}
    for run in runs:
        cls = classes.get(run["code"]) or classes.setdefault(run["code"], alarm_catalog.alarm_class(run["code"]))
        run["class"] = cls
        run["active"] = run["last_ts"] >= horizon - SPAN_GAP_S
        totals[cls] += 1
        totals["records"] += run["count"]
    return runs, totals, horizon


def episodes_report(store: Any, filters: dict[str, Any], now: float, limit: int = DEFAULT_EPISODES) -> dict[str, Any]:
    """`/api/alarms/episodes`. `filters` as for the spans. Rows: viewer alarms first, then monitor, then technical; in a class
    the running ones first, then the newest. So `limit` never hides what viewers notice behind timing noise. `totals` count
    every episode (and `records` their events), listed or not."""
    since, until = filters["since"], filters["until"]
    runs, totals, horizon = _episodes(store, filters, now)
    runs.sort(key=lambda r: (_CLASS_ORDER[r["class"]], not r["active"], -r["last_ts"], r["stream_id"], r["code"],
                             -1 if r["pid"] is None else r["pid"], -r["first_ts"]))
    listed = runs[:limit]
    rows = []
    for run, message in zip(listed, _last_messages(store, listed)):
        start = round(run["first_ts"], 1)
        end = None if run["active"] else round(run["last_ts"] + ALARM_REPEAT_S, 1)
        rows.append({"stream_id": run["stream_id"], "code": run["code"], "pid": run["pid"], "priority": run["priority"],
                     "class": run["class"], "start": start, "end": end, "active": run["active"],
                     "duration_s": round(max((horizon if end is None else end) - start, 0), 1),
                     "records": run["count"], "last_message": message})
    return {"v": 1, "since": since, "until": until, "truncated": len(runs) > len(listed), "totals": totals,
            "rows": tr101290.annotate(rows)}


def _join_episodes(runs: list[dict[str, Any]], limit: int, span: float) -> tuple[list[dict[str, Any]], float]:
    """Above `limit` alarms, neighbours of one channel, type and PID are joined across pauses that double until they fit.
    Nothing is dropped: `alarms` counts what was joined and every channel, type and PID keeps a row."""
    distance = 0.0
    if len(runs) <= limit:
        return runs, distance
    runs = sorted(runs, key=lambda r: (r["stream_id"], r["code"], -1 if r["pid"] is None else r["pid"], r["first_ts"]))
    while len(runs) > limit and distance <= 2 * span:
        distance = max(distance * 2, 2 * SPAN_GAP_S)
        out: list[dict[str, Any]] = []
        for run in runs:
            last = out[-1] if out else None
            if last and _key(last) == _key(run) and run["first_ts"] - (last["last_ts"] + ALARM_REPEAT_S) < distance:
                last["last_ts"] = max(last["last_ts"], run["last_ts"])
                last["count"] += run["count"]
                last["alarms"] += run.get("alarms", 1)
                last["priority"] = min(last["priority"], run["priority"])
                last["active"] = last["active"] or run["active"]
            else:
                out.append({**run, "alarms": run.get("alarms", 1)})
        runs = out
    return runs, distance


def episodes_columns(store: Any, filters: dict[str, Any], now: float, limit: int = MAX_COLUMN_ROWS) -> dict[str, Any]:
    """`/api/alarms/episodes?format=columns` (2.10): every alarm of the window in a compact form, without messages.
    `start` and `end` are seconds after `since` (start can be negative; end null: still going)."""
    since, until = filters["since"], filters["until"]
    runs, totals, _horizon = _episodes(store, filters, now)
    by_code: dict[str, list[int]] = {}
    for run in runs:
        found = by_code.setdefault(run["code"], [0, 0])
        found[0] += 1
        found[1] += run["count"]
    runs, joined = _join_episodes(runs, limit, until - since + EPISODE_LOOKBACK_S)
    runs.sort(key=lambda r: (not r["active"], -r["last_ts"], r["stream_id"], r["code"], -1 if r["pid"] is None else r["pid"]))
    streams: dict[str, int] = {}
    codes: dict[str, int] = {}
    rows = [[streams.setdefault(r["stream_id"], len(streams)), codes.setdefault(r["code"], len(codes)), r["pid"],
             round(r["first_ts"] - since, 1), None if r["active"] else round(r["last_ts"] + ALARM_REPEAT_S - since, 1),
             r["count"], r.get("alarms", 1), r["priority"]] for r in runs]
    totals["by_code"] = [[code, *counts] for code, counts in sorted(by_code.items())]
    return {"v": 2, "since": since, "until": until, "joined_s": joined, "totals": totals, "streams": list(streams),
            "codes": list(codes), "columns": ["stream", "code", "pid", "start", "end", "records", "alarms", "priority"],
            "rows": rows}
