"""Report JSON -> tables, HTML document, in-app view model and email summary (cycle 22 W2).

Every format is built from the same `tables(report)` list, so the in-app view, HTML, PDF, CSV and XLSX show the same
numbers. Rendering uses the shared renderer `streamscope.reporting.render` (docs/cycle22-w0-renderer.md).
"""
from __future__ import annotations

import dataclasses

import html as _html
import math
from typing import Any

from . import onepage
from . import render as r
from .render.model import fmt_datetime, fmt_duration

SECTION_TITLES = {
    "onepage": "One-page summary", "summary": "Summary", "availability": "Availability per input", "outages": "Outages", "incidents": "Incidents",
    "daily": "Daily availability", "alarms": "Alarm events", "tr101290": "TR 101 290", "bitrate": "Bitrate",
    "network": "Network and errors", "transport": "SRT / RIST transport", "scte35": "SCTE-35", "monitoring": "Monitoring",
}
HTML_MAX_ROWS = 200


def _status_avail(value: float | None, target: float) -> str:
    if value is None:
        return "unknown"
    if value >= target:
        return "ok"
    return "warn" if value >= target - 0.5 else "bad"


def _period_text(meta: dict[str, Any]) -> str:
    p = meta["period"]
    return f"{fmt_datetime(p['from'], p['zone'], seconds=False)} to {fmt_datetime(p['to'], p['zone'], seconds=False)}"


def _zone_text(meta: dict[str, Any]) -> str:
    p = meta["period"]
    return f"{p['zone']} (UTC{', UTC'.join(p['offsets'])})"


METHOD_NAMES = {1: "1 (as 2.1.0: signal loss only)", 2: "2 (Down state: signal, loss, PAT/PMT, picture, sound)"}


def _method(meta: dict[str, Any]) -> int:
    """Availability method of a report; stored runs of 2.1.0 have no field and used method 1."""
    return int(meta["options"].get("availability_method", 1))


# ------------------------------------------------------------------------------------------------ tables
def tables(report: dict[str, Any]) -> list[tuple[str, r.Table]]:
    """(section id, Table) in report order. CSV gets one file per table, XLSX one sheet per table."""
    meta, summary = report["meta"], report["summary"]
    target = float(meta["options"]["sla_target_pct"])
    sections = meta["sections"]
    out: list[tuple[str, r.Table]] = []
    pct = lambda v: "–" if v is None else f"{v:.3f} %"  # noqa: E731
    two = _method(meta) == 2
    worst = ("Worst input", f"{summary['worst_input']} ({pct(summary['worst_availability_pct'])})" if summary["worst_input"] else "–")
    meeting = ("Inputs meeting SLA", f"{summary['inputs_meeting_sla']} of {summary['inputs_with_data']}")
    aim = ("SLA target", f"{target:g} %")
    head = [meeting, aim, worst, ("Average availability", pct(summary["availability_pct"]))] if two else \
        [("Availability", pct(summary["availability_pct"])), aim, meeting, worst]
    out.append(("summary", r.kv_table("Summary", [
        ("Report", meta["name"]), ("Period", _period_text(meta)), ("Time zone", _zone_text(meta)),
        ("Period length", f"{meta['period']['hours']:g} h"),
        ("Availability calculation", METHOD_NAMES[_method(meta)]),
        ("Inputs", summary["inputs"]),
        *head,
        ("Outages", summary["outages"]), ("Down time", fmt_duration(summary["down_s"])),
        ("Longest outage", fmt_duration(summary["longest_outage_s"])),
        ("MTBF", fmt_duration(summary["mtbf_s"]) if summary["mtbf_s"] is not None else "> period"),
        ("MTTR", fmt_duration(summary["mttr_s"]) if summary["mttr_s"] is not None else "–"),
        ("Incidents (common cause)", summary["incidents"]),
        ("Glitches", summary["glitches"]),
        ("Error-free time" if two else "Health (error-free)", pct(summary["health_pct"])),
        ("Monitoring coverage", pct(summary["coverage_pct"]) +
         (" (low confidence)" if two and summary.get("low_confidence") else "")),
        ("Unknown time", fmt_duration(summary["unknown_raw_s"])),
        ("Planned (maintenance)", fmt_duration(summary["planned_s"])),
        ("Alarm events P1 / P2 / P3 / Other",
         "{p1} / {p2} / {p3} / {other}".format(**{"other": 0, **report["alarms"]["by_severity"]})),
        ("Outage threshold (start and end)", f"{meta['options']['outage_min_s']} s") if two else
        ("Outage threshold / merge gap", f"{meta['options']['outage_min_s']} s / {meta['options']['merge_gap_s']} s"),
        ("Unknown time", "counted as down" if meta["options"]["unknown_as"] == "down" else "excluded"),
        ("Generated", fmt_datetime(meta["generated"], meta["period"]["zone"])),
        ("Instance", meta["instance"] or "–"), ("Version", meta["version"] or "–"),
    ], title="Summary", key_label="Figure")))
    if "onepage" in sections:
        out += [("onepage", t) for t in _onepage_tables(report["onepage"], meta)]
    if "availability" in sections:
        cols = [r.Column("name", "Input"), r.Column("protocol", "Type"),
                r.Column("availability_pct", "Availability", "pct", 3), r.Column("sla", "SLA"),
                r.Column("down_s", "Down", "duration"), r.Column("outages", "Outages", "int"),
                r.Column("longest_outage_s", "Longest", "duration"), r.Column("mtbf_s", "MTBF", "duration"),
                r.Column("mttr_s", "MTTR", "duration"), r.Column("glitches", "Glitches", "int"),
                r.Column("health_pct", "Error-free" if two else "Health", "pct", 3),
                r.Column("errored_s", "Errored", "duration"),
                r.Column("coverage_pct", "Coverage", "pct", 2), r.Column("unknown_raw_s", "Unknown", "duration"),
                r.Column("planned_s", "Planned", "duration"), r.Column("status_now", "Status now")]
        if two:
            cols.insert(-1, r.Column("confidence", "Confidence"))
        rows = []
        for i in report["inputs"]:
            st = _status_avail(i["availability_pct"], target)
            rows.append({**i, "name": i["name"] + (" (removed)" if i["removed"] else ""),
                         "availability_pct": r.Cell(i["availability_pct"], st),
                         "sla": r.Cell("met" if i["sla_met"] else ("missed" if i["sla_met"] is False else "no data"),
                                       "ok" if i["sla_met"] else ("bad" if i["sla_met"] is False else "unknown")),
                         "status_now": i.get("status_now") or "",
                         "confidence": r.Cell("low", "warn") if i.get("low_confidence") else ""})
        out.append(("availability", r.Table("Inputs", cols, rows, title="Per input",
                                            note="Unknown time is excluded from availability unless the report counts it as down.")))
        if report["sets"]:
            cols = [r.Column("name", "Input set"), r.Column("inputs", "Inputs", "int"),
                    r.Column("availability_pct", "Availability", "pct", 3), r.Column("down_s", "Down", "duration"),
                    r.Column("outages", "Outages", "int"), r.Column("inputs_meeting_sla", "Meeting SLA", "int"),
                    r.Column("worst_input", "Worst input"), r.Column("coverage_pct", "Coverage", "pct", 2)]
            out.append(("availability", r.Table("Sets", cols, [
                {**s, "availability_pct": r.Cell(s["availability_pct"], _status_avail(s["availability_pct"], target))}
                for s in report["sets"]], title="Per input set")))
    if "outages" in sections:
        cols = [r.Column("name", "Input"), r.Column("start", "Start", "datetime"), r.Column("end", "End", "datetime"),
                r.Column("duration_s", "Duration", "duration"),
                r.Column("down_s", "Down" if two else "No signal", "duration"), r.Column("planned", "Planned"),
                r.Column("flaps", "Flaps merged", "int"), r.Column("reason", "Cause" if two else "Reason")]
        rows = [{**o, "end": r.Cell(o["end"], "bad", "ongoing") if o["ongoing"] else o["end"]} for o in report["outages"]]
        out.append(("outages", r.Table("Outages", cols, rows, title="Outages")))
    if "incidents" in sections:
        cols = [r.Column("start", "Start", "datetime"), r.Column("end", "End", "datetime"),
                r.Column("duration_s", "Duration", "duration"), r.Column("count", "Inputs", "int"),
                r.Column("names", "Affected inputs")]
        rows = [{**i, "names": ", ".join(i["inputs"])} for i in report["incidents"]]
        out.append(("incidents", r.Table("Incidents", cols, rows, title="Incidents (outages of 2+ inputs within 60 s)")))
    if "daily" in sections and report["daily"]:
        cols = [r.Column("day", "Day"), r.Column("hours", "Hours", "float", 2),
                r.Column("availability_pct", "Availability", "pct", 3), r.Column("down_s", "Down", "duration"),
                r.Column("unknown_s", "Unknown", "duration")]
        out.append(("daily", r.Table("Daily", cols, [
            {**d, "availability_pct": r.Cell(d["availability_pct"], _status_avail(d["availability_pct"], target))}
            for d in report["daily"]], title="All inputs, per local day")))
        names = {i["id"]: i["name"] for i in report["inputs"]}
        rows = [{"day": d["day"], "name": names.get(sid, sid), "availability_pct": v}
                for d in report["daily"] for sid, v in d["per_input"].items()]
        out.append(("daily-csv", r.Table("Daily by input", [r.Column("day", "Day"), r.Column("name", "Input"),
                                                            r.Column("availability_pct", "Availability", "pct", 3)], rows)))
    if "alarms" in sections:
        a = report["alarms"]
        out.append(("alarms", r.Table("Alarms", [r.Column("code", "Code"), r.Column("priority", "Priority"),
                                                 r.Column("events", "Alarm events", "int"), r.Column("inputs", "Inputs", "int")],
                                      a["by_code"], title="Alarm events by code",
                                      note="Alarm rows are rate-limited to one per code and PID per 10 s.")))
        out.append(("alarms", r.Table("Alarms by input", [r.Column("name", "Input"), r.Column("p1", "P1", "int"),
                                                          r.Column("p2", "P2", "int"), r.Column("p3", "P3", "int"),
                                                          r.Column("other", "Other", "int"),
                                                          r.Column("total", "Total", "int")], a["by_input"],
                                      title="Alarm events by input")))
    if "tr101290" in sections:
        t = report["tr101290"]
        note = ("Exact counts since " + fmt_datetime(t["exact_from"], meta["period"]["zone"]) +
                ("; earlier time: alarm events (approximate)." if t["approximate"] else "."))
        out.append(("tr101290", r.Table("TR101290", [
            r.Column("reference", "No."), r.Column("name", "Indicator"), r.Column("code", "Code"), r.Column("priority", "Priority"),
            r.Column("exact", "Errors (exact)", "int"), r.Column("approx_events", "Alarm events (approx.)", "int"),
            r.Column("inputs", "Inputs", "int")], t["rows"], title="TR 101 290 errors", note=note)))
    if "bitrate" in sections:
        out.append(("bitrate", r.Table("Bitrate", [
            r.Column("name", "Input"), r.Column("min_mbps", "Min", "float", 2, unit="Mb/s"),
            r.Column("mean_mbps", "Mean", "float", 2, unit="Mb/s"), r.Column("p95_mbps", "p95", "float", 2, unit="Mb/s"),
            r.Column("max_mbps", "Max", "float", 2, unit="Mb/s"), r.Column("expected_mbps", "Expected", "float", 2, unit="Mb/s"),
            r.Column("seconds", "Up seconds", "int")], report["bitrate"], title="Bitrate while up")))
    if "network" in sections:
        out.append(("network", r.Table("Network", [
            r.Column("name", "Input"), r.Column("lost_ts", "Lost TS packets", "int"), r.Column("cc", "CC errors", "int"),
            r.Column("tei", "TEI", "int"), r.Column("sync", "Sync losses", "int"),
            r.Column("socket_drops", "Socket drops", "int"), r.Column("errored_s", "Errored", "duration"),
            r.Column("df_max_ms", "MDI DF max", "float", 1, unit="ms"), r.Column("mlr_max_pps", "MLR max", "float", 1, unit="pkt/s"),
            r.Column("pcr_oj_max_ms", "PCR OJ max", "float", 1, unit="ms")], report["network"],
            title="Network and transport stream errors")))
    if "transport" in sections:
        out.append(("transport", r.Table("Transport", [
            r.Column("name", "Input"), r.Column("protocol", "Type"), r.Column("unique", "Unique", "int"),
            r.Column("lost", "Lost", "int"), r.Column("retransmitted", "Retransmitted", "int"),
            r.Column("dropped", "Not recovered", "int"), r.Column("belated", "Belated", "int"),
            r.Column("loss_pct", "Loss", "pct", 4), r.Column("unrecovered_pct", "Unrecovered", "pct", 4),
            r.Column("rtt_avg_ms", "RTT avg", "float", 1, unit="ms"), r.Column("rtt_min_ms", "RTT min", "float", 1, unit="ms"),
            r.Column("rtt_max_ms", "RTT max", "float", 1, unit="ms")], report["transport"],
            title="SRT / RIST link (packets)")))
    if "scte35" in sections:
        out.append(("scte35", r.Table("SCTE35", [r.Column("name", "Input"), r.Column("command", "Command"),
                                                 r.Column("events", "Events", "int")], report["scte35"]["rows"],
                                      title="SCTE-35 events by command")))
    if "monitoring" in sections:
        m = report["monitoring"]
        out.append(("monitoring", r.kv_table("Monitoring", [
            ("Service starts", m["starts"]), ("Service stops", m["stops"]), ("Unclean starts", m["unclean_starts"]),
            ("Unknown time (all inputs)", fmt_duration(m["unknown_s"])),
            ("Monitoring coverage", pct(m["coverage_pct"])),
            ("Host CPU p95", "–" if m["cpu_p95"] is None else f"{m['cpu_p95']:.1f} %"),
            ("Host CPU max", "–" if m["cpu_max"] is None else f"{m['cpu_max']:.1f} %"),
            ("Host memory max", "–" if m["memory_max"] is None else f"{m['memory_max']:.1f} %"),
            *[(f"Event {e['code']}", e["count"]) for e in m["events"]]], title="Monitoring health", key_label="Figure")))
        out.append(("monitoring", r.Table("Events", [r.Column("ts", "Time", "datetime"), r.Column("severity", "Severity"),
                                                     r.Column("code", "Code"), r.Column("message", "Message")],
                                          m["event_list"], title="Health events")))
    out.append(("definitions", r.kv_table("Definitions", [tuple(p) for p in meta["definitions"]], title="Definitions",
                                          key_label="Term", value_label="Definition")))
    return out


# ------------------------------------------------------------------------------------------------ the one page (2.5.0)
def _onepage_tables(page: dict[str, Any], meta: dict[str, Any]) -> list[r.Table]:
    """The headline and the channel table of `onepage.build`. Eight columns: no split in the PDF."""
    target = page["target_pct"]
    cols = [r.Column("name", "Channel"), r.Column("availability_pct", "Availability", "pct", 3),
            r.Column("target", f"Target {target:g} %"), r.Column("interruptions", "Interruptions", "int"),
            r.Column("down_s", "Down time", "duration"), r.Column("longest_s", "Longest", "duration"),
            r.Column("longest_start", "Longest began", "datetime"), r.Column("longest_cause", "Cause")]
    rows = [{**row, "availability_pct": r.Cell(row["availability_pct"], _status_avail(row["availability_pct"], target)),
             "target": r.Cell("met" if row["target_met"] else ("missed" if row["target_met"] is False else "no data"),
                              "ok" if row["target_met"] else ("bad" if row["target_met"] is False else "unknown"))}
            for row in page["rows"]]
    more = [f"{page['more']} more channels with the same or better availability are in the technical report."] \
        if page["more"] else []
    return [r.Table("One page", [r.Column("headline", "In short")], [[page["headline"]]], title="In short"),
            r.Table("One page channels", cols, rows, title="Channels, worst first", note=" ".join(more + page["notes"]))]


def _onepage_body(page: dict[str, Any], meta: dict[str, Any]) -> list[Any]:
    tz = meta["period"]["zone"]
    return [r.paragraph(page["headline"]), r.table(_onepage_tables(page, meta)[1], tz)]


def one_page_document(report: dict[str, Any]) -> str:
    """The one page alone, as a full HTML document: for readers who get no technical report (the read-only page). Works
    on any report document; it names no instance, address or internal note."""
    meta = report["meta"]
    page = report.get("onepage") or onepage.build(report)
    title = r.title_block(meta["name"], "One-page summary", [("Period", _period_text(meta)),
                                                              ("Time zone", _zone_text(meta))])
    return r.document(f"{meta['name']}: {meta['period']['label']}", title, *_onepage_body(page, meta),
                      paper=r.paper_for_zone(meta["period"]["zone"]), orientation="landscape",
                      header_right=f"{meta['period']['label']}, {meta['period']['zone']}", footer_left="StreamInsight")


# ------------------------------------------------------------------------------------------------ HTML document
def _tiles(report: dict[str, Any]) -> list[dict[str, Any]]:
    s = report["summary"]
    target = float(report["meta"]["options"]["sla_target_pct"])
    if _method(report["meta"]) == 2:        # the target first, then the worst, then the average (without a target mark)
        worst = s["worst_availability_pct"]
        return [
            {"label": "Inputs meeting target", "value": f"{s['inputs_meeting_sla']} / {s['inputs_with_data']}",
             "status": "ok" if s["inputs_with_data"] and s["inputs_meeting_sla"] == s["inputs_with_data"] else
             ("unknown" if not s["inputs_with_data"] else "warn"), "note": f"target {target:g} %"},
            {"label": "Worst input", "value": worst, "column": r.Column("w", "", "pct", 3),
             "status": _status_avail(worst, target), "note": s["worst_input"] or ""},
            {"label": "Average availability", "value": s["availability_pct"], "column": r.Column("a", "", "pct", 3),
             "note": "availability method 2"},
            {"label": "Down time", "value": fmt_duration(s["down_s"]), "note": f"{s['outages']} outage(s)"},
            {"label": "Incidents", "value": s["incidents"], "note": "common cause"},
            {"label": "Error-free time", "value": s["health_pct"], "column": r.Column("h", "", "pct", 3),
             "note": "of available time"},
            {"label": "Coverage", "value": s["coverage_pct"], "column": r.Column("c", "", "pct", 2),
             "note": "low confidence" if s.get("low_confidence") else "monitoring was running"},
        ]
    return [
        {"label": "Availability", "value": s["availability_pct"], "column": r.Column("a", "", "pct", 3),
         "status": _status_avail(s["availability_pct"], target), "note": f"target {target:g} %"},
        {"label": "Down time", "value": fmt_duration(s["down_s"]), "note": f"{s['outages']} outage(s)"},
        {"label": "Inputs meeting SLA", "value": f"{s['inputs_meeting_sla']} / {s['inputs_with_data']}",
         "status": "ok" if s["inputs_with_data"] and s["inputs_meeting_sla"] == s["inputs_with_data"] else
         ("unknown" if not s["inputs_with_data"] else "warn")},
        {"label": "Incidents", "value": s["incidents"], "note": "common cause"},
        {"label": "Health", "value": s["health_pct"], "column": r.Column("h", "", "pct", 3), "note": "error-free time"},
        {"label": "Coverage", "value": s["coverage_pct"], "column": r.Column("c", "", "pct", 2),
         "note": "monitoring was running"},
    ]


def charts(report: dict[str, Any]) -> dict[str, list[r.Markup]]:
    meta = report["meta"]
    tz = meta["period"]["zone"]
    out: dict[str, list[r.Markup]] = {}
    inputs = [i for i in report["inputs"] if i["availability_pct"] is not None]
    if "availability" in meta["sections"] and inputs:
        shown = sorted(inputs, key=lambda i: (i["availability_pct"], i["name"]))[:40]
        low = min(i["availability_pct"] for i in shown)
        floor = None if low < 90 else max(0.0, math.floor(low) - (1 if low % 1 < 0.2 else 0))
        out["availability"] = [r.figure(r.bar_chart([i["name"] for i in shown], [r.BarSeries("Availability",
                               [i["availability_pct"] for i in shown])], horizontal=True, unit="%", digits=3,
                               value_min=floor, value_max=100.0, title="Availability per input (worst first)"),
                               "Worst 40 inputs" if len(inputs) > 40 else "")]
    if "outages" in meta["sections"]:
        lanes = [(n, segs) for n, segs in report["timeline"]["lanes"] if segs][:40]
        if lanes:
            out["outages"] = [r.figure(r.timeline_chart(lanes, report["timeline"]["from"], report["timeline"]["to"], tz=tz,
                                                        title="Outages and unknown time"),
                                       "Red: outage, grey: unknown (monitor not running), blue: maintenance")]
    if "daily" in meta["sections"] and 1 < len(report["daily"]) <= 62:
        vals = [d["availability_pct"] for d in report["daily"]]
        finite = [v for v in vals if v is not None]
        if finite:
            low = min(finite)
            out["daily"] = [r.figure(r.bar_chart([d["day"][5:] for d in report["daily"]], [r.BarSeries("Availability", vals)],
                                                 unit="%", digits=2, value_min=None if low < 90 else math.floor(low),
                                                 value_max=100.0, title="Availability per day, all inputs"))]
    if "bitrate" in meta["sections"]:
        series = [r.Series(b["name"], b["series"]) for b in sorted(report["bitrate"], key=lambda b: -(b["mean_mbps"] or 0))
                  if b["series"]][:8]
        if series:
            out["bitrate"] = [r.figure(r.line_chart(series, title="Bitrate, 15-minute means", x_kind="time", tz=tz,
                                                    y_label="Mb/s", y_min=0),
                                       "Up to 8 inputs with the highest mean bitrate" if len(report["bitrate"]) > 8 else "")]
    return out


PAGE_COLUMNS = 10                      # more than this does not fit a landscape page (PDF)


def _fit_page(tbl: r.Table) -> list[r.Table]:
    """A wide table as several narrower ones, each starting with the first (name) column. CSV and XLSX keep it whole."""
    if len(tbl.columns) <= PAGE_COLUMNS:
        return [tbl]
    first, rest, step = tbl.columns[0], list(tbl.columns[1:]), PAGE_COLUMNS - 1
    chunks = [rest[i:i + step] for i in range(0, len(rest), step)]
    return [dataclasses.replace(tbl, columns=[first, *c], title=tbl.title if i == 0 else f"{tbl.title} (continued)",
                                note=tbl.note if i == len(chunks) - 1 else "")
            for i, c in enumerate(chunks)]


def document(report: dict[str, Any]) -> str:
    meta = report["meta"]
    tz = meta["period"]["zone"]
    grouped: dict[str, list[r.Table]] = {}
    for sid, tbl in tables(report):
        grouped.setdefault(sid, []).append(tbl)
    figs = charts(report)
    body: list[Any] = [
        r.title_block(meta["name"], "Live-stream health report", [
            ("Period", _period_text(meta)), ("Time zone", _zone_text(meta)), ("Length", f"{meta['period']['hours']:g} h"),
            ("Generated", fmt_datetime(meta["generated"], tz)), ("Instance", meta["instance"] or "–"),
            ("Availability calculation", METHOD_NAMES[_method(meta)])]),
    ]
    if "onepage" in meta["sections"]:       # the one page first; everything else is its appendix, from a new page on
        body.append(r.section(SECTION_TITLES["onepage"], *_onepage_body(report["onepage"], meta), id="rp-onepage"))
        body.append(r.section("Technical report (appendix)", r.kpi_tiles(_tiles(report)), r.notes(meta["data_notes"]),
                              page_break=True))
    else:
        body += [r.kpi_tiles(_tiles(report)), r.notes(meta["data_notes"])]
    for sid in meta["sections"]:
        if sid in ("summary", "onepage"):
            continue
        parts: list[Any] = list(figs.get(sid, []))
        parts += [r.table(part, tz, max_rows=HTML_MAX_ROWS) for t in grouped.get(sid, []) for part in _fit_page(t)]
        if parts:
            body.append(r.section(SECTION_TITLES[sid], *parts, id=f"rp-{sid}"))
    body.append(r.definitions([tuple(p) for p in meta["definitions"]]))
    return r.document(f"{meta['name']}: {meta['period']['label']}", *body, paper=r.paper_for_zone(tz),
                      orientation="landscape",  # the per-input table has up to 17 columns
                      header_right=f"{meta['period']['label']}, {tz}", footer_left=meta["instance"] or "StreamInsight")


# ------------------------------------------------------------------------------------------------ in-app view model
def _json_value(v: Any) -> Any:
    if isinstance(v, r.Cell):
        out = {"v": _json_value(v.value)}
        if v.status:
            out["s"] = v.status
        if v.display is not None:
            out["d"] = v.display
        return out
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def view(report: dict[str, Any]) -> dict[str, Any]:
    """What reports.js draws: tiles, sections with tables (same columns and values as CSV/XLSX), chart data."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for sid, t in tables(report):
        grouped.setdefault(sid, []).append({
            "name": t.name, "title": t.title, "note": t.note,
            "columns": [{"key": c.key, "label": c.heading, "kind": c.kind, "digits": c.digits} for c in t.columns],
            "rows": [[_json_value(v) for v in row] for row in t.materialised()]})
    tiles = []
    for t in _tiles(report):
        col = t.get("column")
        tiles.append({"label": t["label"], "value": r.format_value(t["value"], col) if col else str(t["value"]),
                      "status": t.get("status", ""), "note": t.get("note", "")})
    sections = [{"id": sid, "title": SECTION_TITLES[sid], "tables": grouped.get(sid, [])}
                for sid in report["meta"]["sections"] if sid != "summary"]
    return {"tiles": tiles, "sections": sections, "summary": grouped.get("summary", []),
            "definitions": grouped.get("definitions", [])}


# ------------------------------------------------------------------------------------------------ email summary
_E = {"ink": "#202020", "muted": "#60636a", "line": "#d8dadd", "th": "#eef1f1", "ok": "#167b5b", "warn": "#8a4b00",
      "bad": "#c33d32", "unknown": "#60636a"}


def email(report: dict[str, Any], link: str = "", files: list[str] | None = None, left_out: list[str] | None = None
          ) -> tuple[str, str]:
    """(text, html) body of a report mail: period, KPIs, inputs (first 50), top offenders, notes; inline CSS, no images."""
    meta, s = report["meta"], report["summary"]
    tz = meta["period"]["zone"]
    target = float(meta["options"]["sla_target_pct"])
    pct = lambda v: "–" if v is None else f"{v:.3f} %"  # noqa: E731
    e = _html.escape
    inputs = sorted(report["inputs"], key=lambda i: (i["availability_pct"] if i["availability_pct"] is not None else 101,
                                                     i["name"]))
    lines = [f"{meta['name']}", f"Period: {_period_text(meta)} ({_zone_text(meta)})", "",
             f"Availability calculation: {METHOD_NAMES[_method(meta)]}",
             *([f"Inputs meeting SLA: {s['inputs_meeting_sla']} of {s['inputs_with_data']} (target {target:g} %)",
                f"Worst input: {s['worst_input'] or '–'} {pct(s['worst_availability_pct'])}",
                f"Average availability: {pct(s['availability_pct'])}"] if _method(meta) == 2 else
               [f"Availability: {pct(s['availability_pct'])} (target {target:g} %)",
                f"Inputs meeting SLA: {s['inputs_meeting_sla']} of {s['inputs_with_data']}"]),
             f"Outages: {s['outages']}, down {fmt_duration(s['down_s'])}, incidents {s['incidents']}",
             f"Monitoring coverage: {pct(s['coverage_pct'])}", ""]
    lines += [f"  {i['name'][:40]:<40} {pct(i['availability_pct']):>12}  down {fmt_duration(i['down_s'])}  "
              f"outages {i['outages']}" for i in inputs[:50]]
    if len(inputs) > 50:
        lines.append(f"  ... {len(inputs) - 50} more inputs in the attached report")
    if meta["data_notes"]:
        lines += ["", "Notes:"] + [f"- {n}" for n in meta["data_notes"]]
    if files:
        lines += ["", "Attached: " + ", ".join(files)]
    if left_out:
        lines += ["", "Not attached (over the 3 MB limit): " + ", ".join(left_out) +
                  (". Download: " + link if link else ". Open the report in StreamInsight to download it.")]
    elif link:
        lines += ["", f"Open in StreamInsight: {link}"]
    if "onepage" in meta["sections"]:
        lines[3:3] = [report["onepage"]["headline"], ""]
    text = "\n".join(lines) + "\n"

    td = f"padding:4px 8px;border-bottom:1px solid {_E['line']};font-size:13px;"
    rows = []
    for i in inputs[:50]:
        st = _status_avail(i["availability_pct"], target)
        rows.append(f"<tr><td style=\"{td}\">{e(i['name'])}</td>"
                    f"<td style=\"{td}text-align:right;color:{_E[st]};font-weight:600\">{e(pct(i['availability_pct']))}</td>"
                    f"<td style=\"{td}text-align:right\">{e(fmt_duration(i['down_s']))}</td>"
                    f"<td style=\"{td}text-align:right\">{i['outages']}</td>"
                    f"<td style=\"{td}\">{'met' if i['sla_met'] else ('missed' if i['sla_met'] is False else 'no data')}</td></tr>")
    th = f"padding:4px 8px;background:{_E['th']};text-align:left;font-size:12px;color:{_E['muted']};"
    head = "".join(f"<th style=\"{th}\">{h}</th>" for h in ("Input", "Availability", "Down", "Outages", "SLA"))
    kpi = (f"<p style=\"font-size:15px;margin:12px 0\"><b style=\"color:{_E[_status_avail(s['availability_pct'], target)]}\">"
           f"{e(pct(s['availability_pct']))}</b> availability (target {target:g} %) &middot; "
           f"{s['inputs_meeting_sla']} of {s['inputs_with_data']} inputs met the SLA &middot; {s['outages']} outage(s), "
           f"down {e(fmt_duration(s['down_s']))} &middot; {s['incidents']} incident(s) &middot; coverage "
           f"{e(pct(s['coverage_pct']))}</p>")
    if _method(meta) == 2:
        kpi = (f"<p style=\"font-size:15px;margin:12px 0\"><b>{s['inputs_meeting_sla']} of {s['inputs_with_data']} inputs met "
               f"the target</b> ({target:g} %) &middot; worst {e(s['worst_input'] or '–')} "
               f"<b style=\"color:{_E[_status_avail(s['worst_availability_pct'], target)]}\">"
               f"{e(pct(s['worst_availability_pct']))}</b> &middot; average {e(pct(s['availability_pct']))} &middot; "
               f"{s['outages']} outage(s), down {e(fmt_duration(s['down_s']))} &middot; {s['incidents']} incident(s) "
               f"&middot; coverage {e(pct(s['coverage_pct']))}</p>")
    kpi += f"<p style=\"font-size:12px;color:{_E['muted']}\">Availability calculation: {METHOD_NAMES[_method(meta)]}</p>"
    if "onepage" in meta["sections"]:
        kpi = f"<p style=\"font-size:15px;margin:12px 0\">{e(report['onepage']['headline'])}</p>" + kpi
    notes = "".join(f"<li>{e(n)}</li>" for n in meta["data_notes"])
    more = f"<p style=\"color:{_E['muted']}\">{len(inputs) - 50} more inputs in the attached report.</p>" if len(inputs) > 50 else ""
    att = f"<p style=\"color:{_E['muted']};font-size:12px\">Attached: {e(', '.join(files))}</p>" if files else ""
    if left_out:
        att += (f"<p style=\"color:{_E['warn']};font-size:13px\">Not attached (over the 3 MB limit): {e(', '.join(left_out))}. "
                + (f"<a href=\"{e(link)}\">Download from StreamInsight</a>" if link else
                   "Open the report in StreamInsight to download it.") + "</p>")
    elif link:
        att += f"<p><a href=\"{e(link)}\" style=\"color:#285ea8\">Open in StreamInsight</a></p>"
    html_body = (
        f"<!doctype html><html><body style=\"margin:0;padding:16px;font-family:Helvetica,Arial,sans-serif;color:{_E['ink']};"
        f"background:#ffffff\"><div style=\"max-width:760px\">"
        f"<p style=\"font-size:12px;color:{_E['muted']};margin:0\">STREAMINSIGHT REPORT</p>"
        f"<h1 style=\"font-size:20px;margin:4px 0\">{e(meta['name'])}</h1>"
        f"<p style=\"color:{_E['muted']};margin:0\">{e(_period_text(meta))} &middot; {e(_zone_text(meta))}</p>{kpi}"
        f"<table style=\"border-collapse:collapse;width:100%\"><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody>"
        f"</table>{more}"
        + (f"<p style=\"font-size:13px;margin:12px 0 4px\"><b>Notes</b></p><ul style=\"font-size:12px;color:{_E['muted']};"
           f"margin:0\">{notes}</ul>" if notes else "")
        + f"{att}<p style=\"font-size:11px;color:{_E['muted']}\">Generated {e(fmt_datetime(meta['generated'], tz))}"
        f"{' by ' + e(meta['instance']) if meta['instance'] else ''}.</p></div></body></html>")
    return text, html_body
