"""GET /v1/alarms/report (P2, additive): the monolith has no alarm spreadsheet (design 0). Sheet `Alarms` has the UI CSV columns
(app.js:2052-2065), sheet `Summary` has the summary rows. Written like spreadsheets.write_inputs (frozen header, auto-filter)."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Any

import openpyxl
import xlwt
from streamscope import tr101290

HEADER = ["time", "priority", "input", "alarm", "pid", "message", "value"]
SUMMARY_HEADER = ["input", "alarm", "pid", "priority", "count", "first_ts", "last_ts", "last_message"]
XLS_MAX_ROWS = 65_535
MAX_ROWS = 200_000
CONTENT_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "csv": "text/csv; charset=utf-8",
}


class TooManyRows(ValueError):
    pass


def iso(ts: float) -> str:
    """app.js: new Date(ts * 1000).toISOString() -> 2025-01-02T03:04:05.678Z (milliseconds, UTC)."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(round(ts * 1000)) % 1000:03d}Z"


def alarm_row(a: dict[str, Any]) -> list[Any]:
    return [iso(a["ts"]), tr101290.label(a["code"]), a["stream_id"], a["code"], a["pid"] if a["pid"] is not None else "", a["message"],
            a["value"] if a["value"] is not None else ""]


def summary_row(s: dict[str, Any]) -> list[Any]:
    return [s["stream_id"], s["code"], s["pid"] if s["pid"] is not None else "", tr101290.label(s["code"]), s["count"],
            iso(s["first_ts"]), iso(s["last_ts"]), s["last_message"] or ""]


def build(fmt: str, alarms: list[dict[str, Any]], summary: list[dict[str, Any]]) -> bytes:
    if fmt not in CONTENT_TYPES:
        raise ValueError("format must be xlsx, xls or csv")
    limit = XLS_MAX_ROWS if fmt == "xls" else MAX_ROWS
    if len(alarms) + 1 > limit or len(summary) + 1 > limit:
        raise TooManyRows("too many rows for xls; use xlsx" if fmt == "xls" else f"too many rows (maximum {MAX_ROWS})")
    body = [alarm_row(a) for a in alarms]
    out = io.BytesIO()
    if fmt == "csv":
        text = io.StringIO()
        writer = csv.writer(text, quoting=csv.QUOTE_ALL, lineterminator="\n")
        writer.writerow(HEADER)
        writer.writerows(body)
        return text.getvalue().encode()
    if fmt == "xlsx":
        wb = openpyxl.Workbook()
        for index, (title, header, rows) in enumerate((("Alarms", HEADER, body), ("Summary", SUMMARY_HEADER, [summary_row(s) for s in summary]))):
            sheet = wb.active if index == 0 else wb.create_sheet()
            sheet.title = title
            for number, values in enumerate([header, *rows], 1):
                for column, value in enumerate(values, 1):
                    cell = sheet.cell(number, column, value)
                    if isinstance(value, str):
                        cell.data_type = "s"
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
        wb.save(out)
        wb.close()
        return out.getvalue()
    book = xlwt.Workbook()
    for title, header, rows in (("Alarms", HEADER, body), ("Summary", SUMMARY_HEADER, [summary_row(s) for s in summary])):
        sheet = book.add_sheet(title)
        for number, values in enumerate([header, *rows]):
            for column, value in enumerate(values):
                sheet.write(number, column, value)
        sheet.set_panes_frozen(True)
        sheet.set_horz_split_pos(1)
        for column in range(len(header)):
            sheet.col(column).width = 12000 if header[column] in ("message", "last_message") else 6000
    book.save(out)
    return out.getvalue()


def filename(since: float, until: float, fmt: str) -> str:
    stamp = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"streaminsight-alarms-{stamp(since)}-{stamp(until)}.{fmt}"
