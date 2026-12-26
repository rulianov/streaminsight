"""The one-page summary of a report (2.5.0, product suggestion D4): what a manager or customer reads first.

Pure. `build` takes the figures from a finished report document (`compute.compute`) and calculates none of its own, so
they equal the technical report's. It also works on a stored run of an earlier version. The result holds input names and
causes only: no address, instance name or alarm message text.
"""
from __future__ import annotations

from typing import Any

from .render.model import fmt_datetime, fmt_duration, local_dt

SECTION = "onepage"
MAX_ROWS = 20               # with the headline and notes this fits one landscape page
INCOMPLETE = "Some data for this report could not be read; see the technical report."


def _pct(value: float | None) -> str:
    return "–" if value is None else f"{value:.3f} %"            # as the technical report's tables


def _cause(reason: Any) -> str:
    """An outage reason without the receiver's error text, which may name addresses."""
    return str(reason or "").split("input failed:")[0] + ("input failed" if "input failed:" in str(reason) else "")


def _when(ts: float, zone: str) -> str:
    return f"{local_dt(ts, zone):%A} {fmt_datetime(ts, zone, seconds=False)}"


def _times(count: int, down_s: float) -> str:
    if not count:
        return f"Down time: {fmt_duration(down_s)}." if down_s >= 0.5 else "No interruptions."
    return f"{count} interruption{'' if count == 1 else 's'}, {fmt_duration(down_s)} in total."


def build(report: dict[str, Any]) -> dict[str, Any]:
    """``{"headline", "target_pct", "rows", "more", "notes"}``; rows worst first, at most `MAX_ROWS`."""
    meta, summary = report["meta"], report["summary"]
    zone, target = meta["period"]["zone"], float(meta["options"]["sla_target_pct"])
    longest: dict[str, dict[str, Any]] = {}
    for outage in report["outages"]:
        if outage["planned"] != "yes" and outage["duration_s"] > longest.get(outage["input"], {}).get("duration_s", -1):
            longest[outage["input"]] = outage
    rows = []
    for item in report["inputs"]:
        worst = longest.get(item["id"]) if item["outages"] else None
        rows.append({
            "input": item["id"], "name": item["name"], "availability_pct": item["availability_pct"],
            "target_met": item["sla_met"], "interruptions": item["outages"], "down_s": item["down_s"],
            "longest_s": item["longest_outage_s"] if worst else None, "longest_start": worst["start"] if worst else None,
            "longest_cause": _cause(worst["reason"]) if worst else "", "low_confidence": bool(item.get("low_confidence")),
        })
    rows.sort(key=lambda r: (r["availability_pct"] is None, r["availability_pct"] or 0.0, -r["down_s"], r["name"].lower()))

    measured = [r for r in rows if r["availability_pct"] is not None]
    if not measured:
        headline = "There is no monitoring data for this period."
    else:
        first = max((r for r in rows if r["longest_s"] is not None), key=lambda r: r["longest_s"], default=None)
        tail = ""
        if first:
            cause = f", {first['longest_cause']}" if first["longest_cause"] else ""
            tail = (f" The longest: {'' if len(rows) == 1 else first['name'] + ', '}"
                    f"{_when(first['longest_start'], zone)} ({fmt_duration(first['longest_s'])}){cause}.")
        if len(rows) == 1:
            start = f"{rows[0]['name']} worked {_pct(rows[0]['availability_pct'])} of the monitored time."
        else:
            start = (f"{summary['inputs_meeting_sla']} of {summary['inputs_with_data']} channels met the target of "
                     f"{target:g} %. Average availability: {_pct(summary['availability_pct'])}.")
        headline = f"{start} {_times(summary['outages'], summary['down_s'])}{tail}"

    notes = []
    low = [r["name"] for r in rows if r["low_confidence"]]
    if low:
        notes.append("Monitoring covered only part of the period, so the figures are less certain for: " +
                     ", ".join(low[:5]) + (f" and {len(low) - 5} more" if len(low) > 5 else "") + ".")
    if len(measured) < len(rows) and measured:
        notes.append(f"Channels without monitoring data in this period: {len(rows) - len(measured)}.")
    if meta["options"]["unknown_as"] == "down" and summary.get("unknown_raw_s", 0) > 0:
        notes.append("Time without monitoring is counted as down.")
    if summary.get("planned_s", 0) > 0 and meta["options"]["maintenance"] == "exclude":
        notes.append("Planned maintenance is not counted.")
    return {"headline": headline, "target_pct": target, "rows": rows[:MAX_ROWS], "more": max(0, len(rows) - MAX_ROWS),
            "notes": notes}
