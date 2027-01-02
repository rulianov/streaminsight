"""Report JSON from the aggregates (cycle 22 W2, design 3 and 5.4). Pure: no database, no clock.

`compute(definition, period, zone, data)` returns the single intermediate document every format is rendered from (in-app
view, HTML, PDF, CSV, XLSX, email summary), so all formats agree. `data` is what `api.ReportService.load()` reads: stored
intervals and 15-minute rows plus the live tail, source history, maintenance windows, sets, health events.
"""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Any, Iterable

from .. import tr101290
from . import onepage, periods, ses
from .render.model import fmt_datetime
from .state import BUCKET_S, NO_SIGNAL, UNKNOWN, UP, merge_touching, no_signal_runs, split_runs

SECTIONS = ("summary", "availability", "outages", "incidents", "daily", "alarms", "tr101290", "bitrate", "network",
            "transport", "scte35", "monitoring")
DEFAULT_SECTIONS = list(SECTIONS)          # of a definition without a list (and of the stored method-1 figures)
SECTIONS = (onepage.SECTION, *SECTIONS)
NEW_SECTIONS = list(SECTIONS)              # of a report defined from 2.5.0 on: the one page first
INCIDENT_WINDOW_S = 60.0
TR101290_CODES = {row["code"]: (row["priority"], row["no"]) for row in tr101290.indicators() if row["code"]}  # code -> (P, no.)
DEFINITIONS = [
    ("Up", "A second with a sample that carried TS packets."),
    ("No signal", "A second with a sample that carried no TS packets (UDP silence, SRT/RIST reconnecting, input failed)."),
    ("Unknown", "No sample: the monitor or the receiver was not running (gap of more than 5 s between samples). "
                "Excluded from availability unless 'count unknown as down' is set; shown as monitoring coverage."),
    ("Outage", "A run of no-signal seconds lasting at least the outage threshold (default 10 s, ITU-T G.826 convention); "
               "runs separated by less than the merge gap (default 5 s) of signal are one outage."),
    ("Glitch", "A no-signal run shorter than the outage threshold: counted, charged to health, not to availability."),
    ("Incident", "Outages of two or more inputs starting within 60 s of each other (common cause); display only."),
    ("Monitored time M", "Up + no-signal seconds."),
    ("Planned P", "Monitored seconds inside maintenance windows (excluded from availability)."),
    ("Down D", "No-signal seconds inside unplanned outages (plus unknown time when it counts as down)."),
    ("Availability", "(M - P - D) / (M - P) x 100."),
    ("Monitoring coverage", "M / (M + unknown) x 100: how much of the period the system could see."),
    ("Health (error-free)", "(Up - errored) / up x 100; an errored second has lost TS packets or new CC/TEI/sync errors."),
    ("MTBF", "(M - P - D) / outages: mean up time between failures."),
    ("MTTR", "D / outages: mean outage duration."),
    ("Alarm events", "Stored alarm rows. Alarms are rate-limited to one row per code and PID per 10 s, so they measure how "
                     "long a condition persisted, not how many errors occurred."),
    ("TR 101 290 counts", "Exact counter increments per code where recorded (from this version on); earlier periods use "
                          "alarm events of TR 101 290 codes and are marked approximate."),
    ("Bitrate", "Minimum, mean and maximum of the 1 s values while up; p95 of 15-minute means."),
    ("Transport loss %", "SRT/RIST lost / (unique + lost); unrecovered % = dropped / unique."),
]


# Availability method 2 (2.2.0). Method 1 is the calculation of 2.1.0; its definitions are DEFINITIONS above.
DEFINITIONS_2 = [
    ("Severe second", "No TS packets, sync loss, 30 % or more packets lost, no PAT or PMT, or all picture or all sound "
                      "missing."),
    ("Down / outage", "Starts after N consecutive severe seconds (N = outage threshold, default 10; those count as down) and "
                      "ends after N consecutive seconds that are not severe (those count as up)."),
    ("Glitch", "Severe seconds that did not start an outage: counted in error-free time, not in availability."),
    ("Incident", "Outages of two or more inputs starting within 60 s of each other (common cause); display only."),
    ("Monitored time M", "Seconds with a sample."),
    ("Unknown", "No sample: the monitor or the receiver was not running (gap of more than 5 s between samples). "
                "Excluded from availability unless 'count unknown as down' is set; shown as monitoring coverage."),
    ("Planned P", "Monitored seconds inside maintenance windows (excluded from availability)."),
    ("Unavailable U", "Down seconds outside maintenance (plus unknown time when it counts as down)."),
    ("Availability", "(M - P - U) / (M - P) x 100. Percentages are cut off, never rounded up."),
    ("Error-free time", "(M - P - U - ES) / (M - P - U) x 100; ES: seconds with any error in available time (loss, "
                        "continuity or transport errors, a missing program or sound track, short severe bursts)."),
    ("Monitoring coverage", "M / (M + unknown) x 100. Below 95 % the figures have low confidence."),
    ("Average availability", "Time-weighted over all inputs of the report."),
    ("MTBF", "(M - P - U) / outages: mean up time between failures."),
    ("MTTR", "U / outages: mean outage duration."),
    *[d for d in DEFINITIONS if d[0] in ("Alarm events", "TR 101 290 counts", "Bitrate", "Transport loss %")],
]
LOW_COVERAGE_PCT = 95.0


# ------------------------------------------------------------------------------------------------ span arithmetic
def _merge_spans(spans: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[list[float]] = []
    for s, e in sorted(spans):
        if e <= s:
            continue
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(a, b) for a, b in out]


def _overlap(s: float, e: float, spans: list[tuple[float, float]]) -> float:
    total = 0.0
    for a, b in spans:
        if b <= s:
            continue
        if a >= e:
            break
        total += min(b, e) - max(a, s)
    return total


def _subtract(s: float, e: float, spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out, t = [], s
    for a, b in spans:
        if b <= t or a >= e:
            continue
        if a > t:
            out.append((t, a))
        t = max(t, b)
    if t < e:
        out.append((t, e))
    return out


def _intersect(s: float, e: float, spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(max(a, s), min(b, e)) for a, b in spans if b > s and a < e]


# ------------------------------------------------------------------------------------------------ maintenance
def maintenance_spans(windows: list[dict[str, Any]], stream_id: str, sets: dict[str, set[str]], start: float, end: float
                      ) -> list[tuple[float, float]]:
    spans = []
    for w in windows:
        scope = w.get("scope") or {}
        members = set(scope.get("inputs") or [])
        for set_id in scope.get("sets") or []:
            members |= sets.get(set_id, set())
        if not scope.get("all") and stream_id not in members:
            continue
        if w.get("recurrence", "none") == "weekly":
            tz = periods.zone(w.get("zone") or "UTC")
            hh, mm = periods._hhmm(w.get("at"))
            dur = float(w.get("duration_s") or 0)
            day = periods.local_date(start - dur, tz)
            last = periods.local_date(end, tz)
            while day <= last:
                if day.isoweekday() == int(w.get("weekday") or 1):
                    t = periods.local_instant(day.year, day.month, day.day, hh, mm, tz)
                    spans.append((t, t + dur))
                day += timedelta(days=1)
        else:
            spans.append((float(w.get("start") or 0), float(w.get("end") or 0)))
    return _merge_spans((max(a, start), min(b, end)) for a, b in spans if b > start and a < end)


def disabled_spans(history: list[dict[str, Any]], start: float, end: float) -> list[tuple[float, float]]:
    """Periods in which the input was disabled or removed, from its source history (forward only)."""
    spans = []
    for i, row in enumerate(history):
        nxt = history[i + 1]["ts"] if i + 1 < len(history) else math.inf
        if not row.get("enabled", 1) or row.get("removed"):
            spans.append((row["ts"], nxt))
    return _merge_spans((max(a, start), min(b, end)) for a, b in spans if b > start and a < end)


# ------------------------------------------------------------------------------------------------ helpers
def _pct(num: float, den: float) -> float | None:
    return None if den <= 0 else max(0.0, min(100.0, 100.0 * num / den))


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = max(0, math.ceil(0.95 * len(values)) - 1)
    return values[k]


def _sum_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for r in rows:
        for k, v in r.items():
            if k in ("stream_id", "bucket") or v is None:
                continue
            if k.endswith("_min") or k == "br_min":
                out[k] = v if out.get(k) is None else min(out[k], v)
            elif k.endswith("_max"):
                out[k] = v if out.get(k) is None else max(out[k], v)
            else:
                out[k] = out.get(k, 0) + v
    return out


def _cut(value: float | None, digits: int) -> float | None:
    """Truncate, never round up (the small term undoes binary noise: 99.9 stays 99.9)."""
    if value is None:
        return None
    scale = 10 ** digits
    return math.floor(value * scale + 1e-6) / scale


def _figures(s: dict[str, float], target: float, method: int = 1) -> dict[str, Any]:
    """Availability figures from summed seconds (one input or an aggregate)."""
    m, p, d, u = s["monitored_s"], s["planned_s"], s["down_s"], s["unknown_s"]
    avail = _pct(m - p - d, m - p)
    n = s["outages"]
    if method == 2:
        coverage = _cut(_pct(s["observed_s"], s["observed_s"] + s["unknown_raw_s"]), 2)
        avail = _cut(avail, 3)
        return {
            **s, "availability_pct": avail, "coverage_pct": coverage,
            "health_pct": _cut(_pct(m - p - d - s["errored_s"], m - p - d), 3),
            "mtbf_s": (m - p - d) / n if n else None, "mttr_s": d / n if n else None,
            "sla_met": None if avail is None else avail >= target,
            "low_confidence": coverage is not None and coverage < LOW_COVERAGE_PCT,
        }
    return {
        **s,
        "availability_pct": avail,
        "coverage_pct": _pct(s["observed_s"], s["observed_s"] + s["unknown_raw_s"]),
        "health_pct": _pct(s["up_s"] - s["errored_s"], s["up_s"]),
        "mtbf_s": (m - p - d) / n if n else None,
        "mttr_s": d / n if n else None,
        "sla_met": None if avail is None else avail >= target,
    }


# ------------------------------------------------------------------------------------------------ method 2
def _down_state(data: dict[str, Any], sid: str, ivs: list[list[Any]], start: float, end: float, n: float
                ) -> tuple[list[list[Any]], list[dict[str, Any]]]:
    """(pieces, Down periods) of one input, computed with a margin around the period. `data["wide"]` are the intervals of
    that wider window, `data["ses"]` its pieces (`ses.fill`); without them the period's intervals serve."""
    lo, hi = start - ses.MARGIN_S, end + ses.MARGIN_S
    wide = (data.get("wide") or {}).get(sid)
    if wide is None:
        wide = ivs
    pieces = (data.get("ses") or {}).get(sid)
    if pieces is None:
        pieces = ses.fill([], wide, [], lo, hi)
    hi = min(hi, max([i[1] for i in wide] + [end]))         # nothing is known after the last interval
    severe = [p for p in pieces if p[2]]
    return pieces, ses.down_periods(severe, lo, hi, ses.unknown_spans(wide, lo, hi), n)


def _down_parts(period: dict[str, Any], start: float, end: float) -> list[tuple[float, float]]:
    return [(max(a, start), min(b, end)) for a, b in period["pieces"] if min(b, end) > max(a, start)]


def _input_method2(data: dict[str, Any], sid: str, name: str, ivs: list[list[Any]], maint: list[tuple[float, float]],
                   rows: list[dict[str, Any]], start: float, end: float, now: float, n: float) -> dict[str, Any]:
    """Outages, down time and errored time of one input by availability method 2."""
    pieces, downs = _down_state(data, sid, ivs, start, end, n)
    severe = _merge_spans((max(p[0], start), min(p[1], end)) for p in pieces if p[2])
    out: dict[str, Any] = {"downs": downs, "rows": [], "down_s": 0.0, "outages": 0, "longest": 0.0, "timeline": [],
                           "unflagged": any(p[2] == 0 and p[1] > start and p[0] < end for p in pieces)}
    for period in downs:
        parts = _down_parts(period, start, end)
        if not parts:
            continue
        a, b = max(period["start"], start), min(period["end"], end)
        down_s = sum(y - x for x, y in parts)
        planned_down = sum(_overlap(x, y, maint) for x, y in parts) if maint else 0.0
        unplanned = down_s - planned_down
        ongoing = period["end"] >= end - 1e-6 and end >= now - 180
        reason = next((i[3] for i in ivs if i[2] == NO_SIGNAL and i[3] and i[0] < b and i[1] > a), "")
        runs = [s for s in severe if s[1] > a and s[0] < b]
        out["rows"].append({"input": sid, "name": name, "start": a, "end": None if ongoing else b, "duration_s": b - a,
                            "down_s": down_s, "flaps": max(0, len(runs) - 1),
                            "planned": "yes" if unplanned <= 0.5 else ("partly" if planned_down > 0.5 else "no"),
                            "reason": ses.cause_text(period["flags"], reason), "ongoing": ongoing})
        out["timeline"].append((a, b, NO_SIGNAL))
        if unplanned > 0.5:
            out["down_s"] += unplanned
            out["outages"] += 1
            out["longest"] = max(out["longest"], b - a)
    covered = _merge_spans((p["start"], p["end"]) for p in downs)
    glitches = [(a, b) for a, b in severe if not _overlap(a, b, covered)]
    short = [piece for a, b in severe for piece in _subtract(a, b, covered)]
    out.update(glitches=len(glitches), glitch_s=sum(b - a for a, b in glitches))
    out["errored_s"] = sum(b - a - (_overlap(a, b, maint) if maint else 0.0) for a, b in short)
    for row in rows:        # errored seconds that are not severe, per quarter hour
        mid = row["bucket"] + BUCKET_S / 2
        if not any(a <= mid < b for a, b in maint):
            value = row.get("err_only_s")
            out["errored_s"] += float((row.get("errored_s") if value is None else value) or 0.0)
    return out


# ------------------------------------------------------------------------------------------------ main
def compute(defn: dict[str, Any], period: dict[str, Any], zone: str, data: dict[str, Any]) -> dict[str, Any]:
    start, end = float(period["from"]), float(period["to"])
    opts = {"outage_min_s": 10, "merge_gap_s": 5, "unknown_as": "excluded", "maintenance": "exclude", "sla_target_pct": 99.9,
            "top_n": 10, "availability_method": 2, **(defn.get("options") or {})}
    method = 1 if str(opts["availability_method"]) == "1" else 2
    opts["availability_method"] = method
    sections = [s for s in (defn.get("sections") or DEFAULT_SECTIONS) if s in SECTIONS]
    if "summary" not in sections:
        sections.insert(0, "summary")
    if onepage.SECTION in sections:          # the one page leads, whatever order the definition has
        sections.sort(key=lambda s: s != onepage.SECTION)
    target = float(opts["sla_target_pct"])
    streams: dict[str, dict[str, Any]] = data.get("streams") or {}
    sets = {s["id"]: s for s in data.get("sets") or []}
    set_members = {sid: set(s.get("inputs") or []) for sid, s in sets.items()}
    intervals: dict[str, list[list[Any]]] = data.get("intervals") or {}
    history = data.get("history") or {}
    now = float(data.get("now") or end)

    # scope
    scope = defn.get("scope") or {}
    if scope.get("all") or not (scope.get("inputs") or scope.get("sets")):
        ids = set(intervals) | {sid for sid, s in streams.items() if not s.get("removed")}
    else:
        ids = set(scope.get("inputs") or [])
        for set_id in scope.get("sets") or []:
            ids |= set_members.get(set_id, set())
    ids = sorted(ids, key=lambda i: (str(streams.get(i, {}).get("name") or i).lower(), i))

    # bucket rows per input (counters), rounded to quarter hours: a bucket counts when its midpoint is inside the period
    rows_by: dict[str, list[dict[str, Any]]] = {}
    for r in data.get("buckets") or []:
        if start <= r["bucket"] + BUCKET_S / 2 < end or (end - start < BUCKET_S and r["bucket"] < end and
                                                          r["bucket"] + BUCKET_S > start):
            rows_by.setdefault(r["stream_id"], []).append(r)
    codes = [c for c in data.get("codes") or [] if start <= c[1] + BUCKET_S / 2 < end or
             (end - start < BUCKET_S and c[1] < end and c[1] + BUCKET_S > start)]

    windows = data.get("maintenance") or [] if opts["maintenance"] == "exclude" else []
    inputs, outages_all, glitches_n = [], [], 0
    downs: dict[str, list[dict[str, Any]]] = {}
    unflagged = False
    timeline = []
    for sid in ids:
        info = streams.get(sid) or {"id": sid, "name": sid, "removed": True}
        raw = merge_touching(intervals.get(sid, []))
        off = disabled_spans(history.get(sid, []), start, end)
        maint = maintenance_spans(windows, sid, set_members, start, end)
        ivs: list[list[Any]] = []
        for s, e, state, reason in raw:
            if state == UNKNOWN and off:
                for a, b in _subtract(s, e, off):
                    ivs.append([a, b, UNKNOWN, reason])
            else:
                ivs.append([s, e, state, reason])
        sec = {UP: 0.0, NO_SIGNAL: 0.0, UNKNOWN: 0.0}
        for s, e, state, _ in ivs:
            sec[state] += e - s
        observed = sec[UP] + sec[NO_SIGNAL]
        planned = sum(_overlap(s, e, maint) for s, e, state, _ in ivs if state in (UP, NO_SIGNAL)) if maint else 0.0
        m2 = None
        if method == 2:
            m2 = _input_method2(data, sid, info.get("name") or sid, ivs, maint, rows_by.get(sid, []), start, end, now,
                                float(opts["outage_min_s"]))
            downs[sid] = m2["downs"]
            unflagged = unflagged or m2["unflagged"]
        runs = [] if m2 else no_signal_runs(ivs, float(opts["merge_gap_s"]))
        outs, glitches = split_runs(runs, float(opts["outage_min_s"]))
        ns_spans = [(s, e) for s, e, state, _ in ivs if state == NO_SIGNAL]
        down = 0.0
        n_out = 0
        longest = 0.0
        if m2:
            outages_all += m2["rows"]
            down, n_out, longest = m2["down_s"], m2["outages"], m2["longest"]
        for o in outs:
            parts = _intersect(o["start"], o["end"], ns_spans)
            planned_down = sum(_overlap(a, b, maint) for a, b in parts) if maint else 0.0
            unplanned = o["down_s"] - planned_down
            ongoing = o["end"] >= end - 1e-6 and end >= now - 180
            row = {"input": sid, "name": info.get("name") or sid, "start": o["start"], "end": None if ongoing else o["end"],
                   "duration_s": o["end"] - o["start"], "down_s": o["down_s"], "flaps": o["flaps"],
                   "planned": "yes" if unplanned <= 0.5 else ("partly" if planned_down > 0.5 else "no"),
                   "reason": o["reason"] or "no packets", "ongoing": ongoing}
            outages_all.append(row)
            if unplanned > 0.5:
                down += unplanned
                n_out += 1
                longest = max(longest, o["end"] - o["start"])
        unknown = sec[UNKNOWN]
        unknown_unplanned = sum(e - s - _overlap(s, e, maint) for s, e, st_, _ in ivs if st_ == UNKNOWN) if maint else unknown
        counters = _sum_rows(rows_by.get(sid, []))
        s = {"up_s": sec[UP], "no_signal_s": sec[NO_SIGNAL], "unknown_raw_s": unknown, "observed_s": observed,
             "monitored_s": observed, "planned_s": planned, "down_s": down, "unknown_s": unknown, "outages": n_out,
             "longest_outage_s": longest, "glitches": len(glitches), "glitch_s": sum(g["down_s"] for g in glitches),
             "errored_s": min(float(counters.get("errored_s", 0.0)), sec[UP])}
        if m2:
            s.update(glitches=m2["glitches"], glitch_s=m2["glitch_s"],
                     errored_s=min(m2["errored_s"], max(0.0, observed - planned - down)))
        if opts["unknown_as"] == "down":
            s["down_s"] += unknown_unplanned
            s["monitored_s"] += unknown
            s["planned_s"] += unknown - unknown_unplanned
        glitches_n += len(glitches)
        fig = _figures(s, target, method)
        fig.update(id=sid, name=info.get("name") or sid, removed=bool(info.get("removed")),
                   protocol=info.get("protocol") or "", counters=counters,
                   status_now=info.get("status_now") if end >= now - 180 else None,
                   has_data=bool(ivs))
        inputs.append(fig)
        states = _timeline_states(ivs, outs)
        if m2:
            states = sorted(states + m2["timeline"])
        timeline.append((fig["name"], [(s0, e0, "down" if st_ == NO_SIGNAL else "unknown") for s0, e0, st_ in states]
                                      + [(a, b, "maint") for a, b in maint]))

    def aggregate(members: list[dict[str, Any]]) -> dict[str, Any]:
        keys = ("up_s", "no_signal_s", "unknown_raw_s", "observed_s", "monitored_s", "planned_s", "down_s", "unknown_s",
                "outages", "glitches", "glitch_s", "errored_s")
        tot = {k: sum(m[k] for m in members) for k in keys}
        tot["longest_outage_s"] = max([m["longest_outage_s"] for m in members] or [0.0])
        fig = _figures(tot, target, method)
        with_sla = [m for m in members if m["sla_met"] is not None]
        worst = min(with_sla, key=lambda m: m["availability_pct"], default=None)
        fig.update(inputs=len(members), inputs_meeting_sla=sum(1 for m in with_sla if m["sla_met"]), inputs_with_data=len(with_sla),
                   worst_input=worst["name"] if worst else None, worst_availability_pct=worst["availability_pct"] if worst else None)
        return fig

    by_id = {i["id"]: i for i in inputs}
    summary = aggregate(inputs)
    set_rows = []
    for set_id in (scope.get("sets") or []) if not scope.get("all") else []:
        if set_id in sets:
            members = [by_id[i] for i in sorted(set_members[set_id]) if i in by_id]
            set_rows.append({"id": set_id, "name": sets[set_id].get("name") or set_id, **aggregate(members)})

    # incidents: outages of >= 2 inputs starting within 60 s
    incidents = []
    unplanned = sorted((o for o in outages_all if o["planned"] != "yes"), key=lambda o: o["start"])
    group: list[dict[str, Any]] = []
    for o in unplanned + [None]:
        if o is not None and group and o["start"] - group[0]["start"] <= INCIDENT_WINDOW_S:
            group.append(o)
            continue
        if len({g["input"] for g in group}) >= 2:
            ends = [g["end"] for g in group]
            end_t = None if any(e is None for e in ends) else max(ends)
            incidents.append({"start": group[0]["start"], "end": end_t,
                              "duration_s": (end_t if end_t is not None else end) - group[0]["start"],
                              "inputs": sorted({g["name"] for g in group}), "count": len({g["input"] for g in group})})
        group = [o] if o is not None else []
    summary["incidents"] = len(incidents)
    summary["outage_rows"] = len(outages_all)

    report: dict[str, Any] = {
        "meta": _meta(defn, period, zone, data, opts, sections, start, end),
        "summary": summary,
        "inputs": inputs,
        "sets": set_rows,
        "outages": sorted(outages_all, key=lambda o: (o["start"], o["name"])),
        "incidents": incidents,
        "timeline": {"from": start, "to": end, "lanes": timeline},
    }
    report["daily"] = _daily(inputs, intervals, history, ids, windows, set_members, start, end, zone, opts,
                             downs if method == 2 else None)
    report["alarms"] = _alarms(codes, by_id, streams, opts)
    report["tr101290"] = _tr101290(codes, by_id, streams, data, start, end)
    report["bitrate"] = _bitrate(rows_by, by_id, streams)
    report["network"] = _network(inputs)
    report["transport"] = _transport(inputs)
    report["scte35"] = _scte35(codes, by_id, streams)
    report["monitoring"] = _monitoring(data, summary)
    report["top"] = _top(inputs, report["alarms"], int(opts["top_n"]))
    report["meta"]["data_notes"] = _notes(report, data, start, end, opts)
    if method == 2:
        report["meta"]["data_notes"] += _notes2(report, data, start, unflagged, zone)
    for i in inputs:
        i.pop("counters", None)
    if onepage.SECTION in sections:
        report["onepage"] = onepage.build(report)
    return report


def _timeline_states(ivs: list[list[Any]], outs: list[dict[str, Any]]) -> list[tuple[float, float, str]]:
    """Segments for the outage timeline: outages (merged runs) and unknown time; glitches are too short to draw."""
    out = [(o["start"], o["end"], NO_SIGNAL) for o in outs]
    out += [(s, e, UNKNOWN) for s, e, state, _ in ivs if state == UNKNOWN]
    return sorted(out)


def _meta(defn: dict[str, Any], period: dict[str, Any], zone: str, data: dict[str, Any], opts: dict[str, Any],
          sections: list[str], start: float, end: float) -> dict[str, Any]:
    return {
        "id": defn.get("id") or "", "name": defn.get("name") or "Report",
        "period": {"from": start, "to": end, "zone": zone, "offsets": periods.offsets(start, end, zone),
                   "hours": round((end - start) / 3600, 2), "label": period.get("label") or "",
                   "preset": period.get("preset") or "custom",
                   "rounded": bool(start % BUCKET_S or end % BUCKET_S)},
        "generated": data.get("now"), "instance": data.get("instance") or "", "version": data.get("version") or "",
        "options": opts, "sections": sections, "scope": defn.get("scope") or {"all": True},
        "definitions": [list(p) for p in (DEFINITIONS_2 if opts["availability_method"] == 2 else DEFINITIONS)],
        "data_notes": [],
    }


def _daily(inputs: list[dict[str, Any]], intervals: dict[str, list[list[Any]]], history: dict[str, Any], ids: list[str],
           windows: list[dict[str, Any]], set_members: dict[str, set[str]], start: float, end: float, zone: str,
           opts: dict[str, Any], downs: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    """Availability per local day for the whole scope (time-weighted), and per input."""
    days = periods.day_edges(start, end, zone)
    if len(days) > 400:
        return []
    out = []
    merged = {sid: merge_touching(intervals.get(sid, [])) for sid in ids}
    for label, a, b in days:
        tot = {"m": 0.0, "p": 0.0, "d": 0.0, "u": 0.0}
        per = {}
        for sid in ids:
            ivs = [[max(s, a), min(e, b), st_, r] for s, e, st_, r in merged[sid] if e > a and s < b]
            off = disabled_spans(history.get(sid, []), a, b)
            maint = maintenance_spans(windows, sid, set_members, a, b)
            if off:
                ivs = [[x, y, st_, r] for s, e, st_, r in ivs for x, y in ((_subtract(s, e, off) if st_ == UNKNOWN else [(s, e)]))]
            m = sum(e - s for s, e, st_, _ in ivs if st_ in (UP, NO_SIGNAL))
            u = sum(e - s for s, e, st_, _ in ivs if st_ == UNKNOWN)
            p = sum(_overlap(s, e, maint) for s, e, st_, _ in ivs if st_ in (UP, NO_SIGNAL)) if maint else 0.0
            runs = [] if downs is not None else no_signal_runs(ivs, float(opts["merge_gap_s"]))
            outs, _ = split_runs(runs, float(opts["outage_min_s"]))
            ns = [(s, e) for s, e, st_, _ in ivs if st_ == NO_SIGNAL]
            d = 0.0
            for period in (downs or {}).get(sid, []):       # method 2: the period's state, cut into days
                parts = _down_parts(period, a, b)
                d += sum(y - x for x, y in parts) - (sum(_overlap(x, y, maint) for x, y in parts) if maint else 0.0)
            for o in outs:
                parts = _intersect(o["start"], o["end"], ns)
                d += o["down_s"] - (sum(_overlap(x, y, maint) for x, y in parts) if maint else 0.0)
            if opts["unknown_as"] == "down":
                uu = u - (sum(_overlap(s, e, maint) for s, e, st_, _ in ivs if st_ == UNKNOWN) if maint else 0.0)
                d += uu
                m += u
                p += u - uu
            per[sid] = _pct(m - p - d, m - p) if downs is None else _cut(_pct(m - p - d, m - p), 3)
            for k, v in (("m", m), ("p", p), ("d", d), ("u", u)):
                tot[k] += v
        out.append({"day": label, "from": a, "to": b, "hours": round((b - a) / 3600, 2),
                    "availability_pct": (lambda v: v if downs is None else _cut(v, 3))(
                        _pct(tot["m"] - tot["p"] - tot["d"], tot["m"] - tot["p"])),
                    "down_s": tot["d"], "unknown_s": tot["u"], "per_input": per})
    return out


def _name(sid: str, by_id: dict[str, Any], streams: dict[str, Any]) -> str:
    return (by_id.get(sid) or streams.get(sid) or {}).get("name") or sid


def _alarms(codes: list[tuple], by_id: dict[str, Any], streams: dict[str, Any], opts: dict[str, Any]) -> dict[str, Any]:
    """P1, P2, P3 and Other by the alarm code (TR 101 290), so records of older releases are grouped right too."""
    groups = {"P1": "p1", "P2": "p2", "P3": "p3", "other": "other"}
    sev = {key: 0 for key in groups.values()}
    by_code: dict[str, dict[str, Any]] = {}
    per_input: dict[str, dict[str, int]] = {}
    for sid, _, kind, code, prio, n in codes:
        if kind != "alarm" or sid not in by_id:
            continue
        key = groups[tr101290.group(code)]
        sev[key] += n
        row = by_code.setdefault(code, {"code": code, "priority": tr101290.label(code), "urgency": prio, "events": 0,
                                        "inputs": set()})
        row["urgency"] = min(row["urgency"], prio)
        row["events"] += n
        row["inputs"].add(sid)
        found = per_input.setdefault(sid, {name: 0 for name in groups.values()})
        found[key] += n
    order = {"P1": 0, "P2": 1, "P3": 2, "Other": 3}
    rows = sorted(({**r, "inputs": len(r["inputs"])} for r in by_code.values()),
                  key=lambda r: (order[r["priority"]], r["urgency"], -r["events"]))
    inputs = sorted(({"input": sid, "name": _name(sid, by_id, streams), **v, "total": sum(v.values())}
                     for sid, v in per_input.items()), key=lambda r: (-r["p1"], -r["total"], r["name"]))
    return {"by_severity": sev, "by_code": rows, "by_input": inputs, "total": sum(sev.values())}


def _tr101290(codes: list[tuple], by_id: dict[str, Any], streams: dict[str, Any], data: dict[str, Any], start: float,
              end: float) -> dict[str, Any]:
    exact_from = float((data.get("coverage") or {}).get("tr101290_exact_from") or end)
    exact: dict[str, dict[str, Any]] = {}
    approx: dict[str, dict[str, Any]] = {}
    for sid, bucket, kind, code, prio, n in codes:
        if sid not in by_id:
            continue
        if kind == "tr101290" and bucket + BUCKET_S > exact_from:
            row = exact.setdefault(code, {"count": 0, "inputs": set()})
        elif kind == "alarm" and code in TR101290_CODES and bucket < exact_from:
            row = approx.setdefault(code, {"count": 0, "inputs": set()})
        else:
            continue
        row["count"] += n
        row["inputs"].add(sid)
    rows = []
    for item in tr101290.indicators():          # all 27, the one that is not monitored too
        code = item["code"]
        e = exact.get(code) or {"count": 0, "inputs": set()}
        a = approx.get(code) or {"count": 0, "inputs": set()}
        rows.append({"code": code or "not monitored", "priority": f"P{item['priority']}", "reference": item["no"],
                     "name": item["name"], "exact": e["count"] if code else None, "approx_events": a["count"] if code else None,
                     "inputs": len(e["inputs"] | a["inputs"])})
    for code, e in exact.items():               # counted checks outside the standard
        if code not in TR101290_CODES:
            rows.append({"code": code, "priority": "Other", "reference": "", "name": "", "exact": e["count"],
                         "approx_events": 0, "inputs": len(e["inputs"])})
    return {"exact_from": exact_from, "approximate": start < exact_from, "rows": rows}


def _bitrate(rows_by: dict[str, list[dict[str, Any]]], by_id: dict[str, Any], streams: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for sid, fig in by_id.items():
        rows = rows_by.get(sid, [])
        n = sum(r.get("br_n") or 0 for r in rows)
        means = [r["br_sum"] / r["br_n"] for r in rows if r.get("br_n")]
        mins = [r["br_min"] for r in rows if r.get("br_min") is not None]
        maxs = [r["br_max"] for r in rows if r.get("br_max") is not None]
        expected = (streams.get(sid) or {}).get("expected_bitrate_bps") or None
        out.append({"input": sid, "name": fig["name"], "seconds": n,
                    "min_mbps": min(mins) / 1e6 if mins else None,
                    "mean_mbps": sum(r.get("br_sum") or 0 for r in rows) / n / 1e6 if n else None,
                    "max_mbps": max(maxs) / 1e6 if maxs else None,
                    "p95_mbps": _p95(means) / 1e6 if means else None,
                    "expected_mbps": expected / 1e6 if expected else None,
                    "series": [(r["bucket"] + BUCKET_S / 2, r["br_sum"] / r["br_n"] / 1e6) for r in rows if r.get("br_n")]})
    return out


def _network(inputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for i in inputs:
        c = i.get("counters") or {}
        out.append({"input": i["id"], "name": i["name"], "lost_ts": int(c.get("loss_ts") or 0), "cc": int(c.get("cc") or 0),
                    "tei": int(c.get("tei") or 0), "sync": int(c.get("sync") or 0),
                    "socket_drops": int(c.get("socket_drops") or 0), "errored_s": i["errored_s"],
                    "df_max_ms": c.get("df_max"), "mlr_max_pps": c.get("mlr_max"), "pcr_oj_max_ms": c.get("pcr_oj_max")})
    return out


def _transport(inputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for i in inputs:
        c = i.get("counters") or {}
        if not c.get("srt_n"):
            continue
        unique, lost, dropped = int(c.get("srt_unique") or 0), int(c.get("srt_lost") or 0), int(c.get("srt_dropped") or 0)
        out.append({"input": i["id"], "name": i["name"], "protocol": i.get("protocol") or "", "seconds": int(c["srt_n"]),
                    "unique": unique, "lost": lost, "retransmitted": int(c.get("srt_retx") or 0), "dropped": dropped,
                    "belated": int(c.get("srt_belated") or 0), "loss_pct": _pct(lost, unique + lost),
                    "unrecovered_pct": _pct(dropped, unique),
                    "rtt_avg_ms": c["rtt_sum"] / c["rtt_n"] if c.get("rtt_n") else None,
                    "rtt_min_ms": c.get("rtt_min"), "rtt_max_ms": c.get("rtt_max")})
    return out


def _scte35(codes: list[tuple], by_id: dict[str, Any], streams: dict[str, Any]) -> dict[str, Any]:
    per: dict[tuple[str, str], int] = {}
    for sid, _, kind, code, _, n in codes:
        if kind == "scte35" and sid in by_id:
            per[(sid, code)] = per.get((sid, code), 0) + n
    rows = sorted(({"input": sid, "name": _name(sid, by_id, streams), "command": cmd, "events": n}
                   for (sid, cmd), n in per.items()), key=lambda r: (r["name"], r["command"]))
    return {"rows": rows, "total": sum(per.values())}


def _monitoring(data: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    events = data.get("events") or []
    counts: dict[str, int] = {}
    for e in events:
        counts[e["code"]] = counts.get(e["code"], 0) + 1
    host = data.get("host") or {}
    return {"starts": counts.get("SERVICE_START", 0), "stops": counts.get("SERVICE_STOP", 0),
            "unclean_starts": max(0, counts.get("SERVICE_START", 0) - counts.get("SERVICE_STOP", 0)),
            "events": [{"code": c, "count": n} for c, n in sorted(counts.items())],
            "event_list": [{"ts": e["ts"], "severity": e.get("severity", ""), "code": e["code"],
                            "message": e.get("message", "")} for e in events[-200:]],
            "cpu_p95": host.get("cpu_p95"), "cpu_max": host.get("cpu_max"), "memory_max": host.get("memory_max"),
            "host_samples": host.get("n", 0), "unknown_s": summary.get("unknown_raw_s", 0.0),
            "coverage_pct": summary.get("coverage_pct")}


def _top(inputs: list[dict[str, Any]], alarms: dict[str, Any], n: int) -> dict[str, Any]:
    def top(key: str) -> list[dict[str, Any]]:
        return [{"input": i["id"], "name": i["name"], "value": i[key]} for i in
                sorted(inputs, key=lambda i: (-(i[key] or 0), i["name"])) if (i[key] or 0) > 0][:n]
    p1 = [{"input": r["input"], "name": r["name"], "value": r["p1"]} for r in alarms["by_input"] if r["p1"]][:n]
    return {"down": top("down_s"), "outages": top("outages"), "errored": top("errored_s"), "p1": p1}


def _notes(report: dict[str, Any], data: dict[str, Any], start: float, end: float, opts: dict[str, Any]) -> list[str]:
    notes = []
    cov = data.get("coverage") or {}
    summary = report["summary"]
    if report["meta"]["period"]["rounded"]:
        notes.append("Counters (errored seconds, alarms, TR 101 290, bitrate, transport) use 15-minute aggregates: the "
                     "custom start/end is rounded to the nearest quarter hour. Availability and outages are exact to the second.")
    backfill = cov.get("backfill") or {}
    if not backfill.get("done", True) and start < float(backfill.get("covered_from") or 0):
        notes.append(f"History is still being prepared ({backfill.get('pct', 0):.0f} % done): earlier parts of this period "
                     "may be missing. Run the report again later.")
    data_from = cov.get("data_from")
    if data_from and start < float(data_from) - BUCKET_S:
        notes.append("No history is stored before the oldest aggregate; time before it is not counted.")
    if report["tr101290"]["approximate"]:
        notes.append("TR 101 290 counts before exact counting started are alarm events (rate-limited), marked approximate.")
    if summary["unknown_raw_s"] > 0:
        how = "counted as down" if opts["unknown_as"] == "down" else "excluded from availability"
        notes.append(f"Monitoring was not running for part of the period (unknown time, {how}); see monitoring coverage.")
    if summary["planned_s"] > 0 and opts["maintenance"] == "exclude":
        notes.append("Time inside maintenance windows is planned and excluded from availability.")
    if cov.get("tail_from") and cov["tail_from"] < end:
        notes.append("The most recent minutes are computed from the raw 1 s samples (not yet rolled up).")
    notes.append("Bitrate p95 is the 95th percentile of 15-minute means.")
    return notes


def _notes2(report: dict[str, Any], data: dict[str, Any], start: float, unflagged: bool, zone: str) -> list[str]:
    notes = []
    if unflagged:
        since = (data.get("coverage") or {}).get("ses_exact_from")
        when = f" (recorded from {fmt_datetime(float(since), zone, seconds=False)})" if since and float(since) > start else ""
        notes.append("Missing PAT, PMT, picture and sound can only be seen where per-second flags were recorded" + when +
                     ". Other parts of this period count signal loss and heavy loss only.")
    low = [i["name"] for i in report["inputs"] if i.get("low_confidence")]
    if low:
        notes.append(f"Low confidence (monitoring coverage below {LOW_COVERAGE_PCT:g} %): " + ", ".join(low[:10]) +
                     (f" and {len(low) - 10} more" if len(low) > 10 else "") + ".")
    return notes
