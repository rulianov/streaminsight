"""CSV (single file or zip) and XLSX (openpyxl) writers for model.Table.

CSV: UTF-8 with BOM (Excel), comma, CRLF, header row with units, raw numbers (no thousands separators), durations in
seconds, datetimes as ISO local time with offset plus an extra "<label> (epoch)" column. Text that a spreadsheet would
run as a formula (= + - @ tab CR at the start) is prefixed with an apostrophe.

XLSX: one sheet per table, bold frozen header, auto-filter, numbers as numbers, percentages as fractions with a % format,
durations as Excel time values ([h]:mm:ss), datetimes as local wall time (zone named in the header). Strings are always
stored as strings, never formulas.
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import re
import zipfile
from typing import Any, Sequence

from .model import Cell, Column, Table, clean_text, iso_local, local_dt, raw

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_SHEET_BAD = re.compile(r"[\[\]:*?/\\]")
_FILE_BAD = re.compile(r"[^A-Za-z0-9._-]+")
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
ZIP_DATE = (2020, 1, 1, 0, 0, 0)  # fixed member time: identical input gives identical bytes


def safe_text(value: Any) -> str:
    text = clean_text("" if value is None else str(value))
    if text.startswith(_FORMULA_START) and len(text) > 1:
        return "'" + text
    return text


def slug(text: str, limit: int = 60) -> str:
    """ASCII file-name part: 'Ladder / summary <1>' -> 'Ladder-summary-1'."""
    out = _FILE_BAD.sub("-", (text or "").encode("ascii", "ignore").decode()).strip("-.")
    return out[:limit].strip("-.") or "report"


def report_filename(kind: str, name: str, period: str, ext: str) -> str:
    """'report', 'NOC daily', '2026-11-20' , 'pdf' -> 'report-NOC-daily-2026-11-20.pdf' (safe for Content-Disposition)."""
    parts = [slug(kind, 20), slug(name)] + ([slug(period, 40)] if period else [])
    return "-".join(parts) + "." + slug(ext, 8).lower()


def _csv_headers(columns: Sequence[Column]) -> list[str]:
    out = []
    for c in columns:
        out.append(safe_text(c.heading))
        if c.kind == "datetime":
            out.append(safe_text(f"{c.label} (epoch)"))
    return out


def _csv_number(value: float, digits: int) -> str:
    text = f"{value:.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _csv_values(value: Any, column: Column, tz: Any) -> list[str]:
    v = raw(value)
    try:
        if column.kind == "datetime":
            if v is None or v == "":
                return ["", ""]
            return [iso_local(float(v), tz), _csv_number(float(v), 3)]
        if v is None or v == "":
            return [""]
        if column.kind == "int":
            return [str(int(v))]
        if column.kind in ("float", "pct"):
            return [_csv_number(float(v), column.digits)]
        if column.kind == "duration":
            return [_csv_number(float(v), 3)]
        if column.kind == "bool":
            return ["true" if v else "false"]
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return [safe_text(v)]


def to_csv(table: Table, tz: Any = None) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(_csv_headers(table.columns))
    for row in table.materialised():
        line: list[str] = []
        for value, column in zip(row, table.columns):
            line.extend(_csv_values(value, column, tz))
        writer.writerow(line)
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


def csv_bundle(tables: Sequence[Table], tz: Any = None, zip_name: str = "report.zip") -> tuple[str, str, bytes]:
    """One table -> (<name>.csv, text/csv, bytes); several -> (zip_name, application/zip, zip of <name>.csv files).
    Member names are slugged and made unique."""
    if not tables:
        raise ValueError("no tables")
    if len(tables) == 1:
        return slug(tables[0].name) + ".csv", "text/csv; charset=utf-8", to_csv(tables[0], tz)
    buf = io.BytesIO()
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for t in tables:
            base = slug(t.name)
            name, k = base + ".csv", 2
            while name.lower() in used:
                name, k = f"{base}-{k}.csv", k + 1
            used.add(name.lower())
            info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, to_csv(t, tz))
    return zip_name, "application/zip", buf.getvalue()


def sheet_title(name: str, used: set[str]) -> str:
    """Excel sheet name: <= 31 chars, none of []:*?/\\, not starting/ending with an apostrophe, unique (case-insensitive)."""
    base = _SHEET_BAD.sub("_", clean_text(_ILLEGAL_XML.sub("", name or ""))).strip("'").strip() or "Sheet"
    base = base[:31]
    title, k = base, 2
    while title.lower() in used:
        suffix = f" ({k})"
        title, k = base[: 31 - len(suffix)] + suffix, k + 1
    used.add(title.lower())
    return title


_XLSX_FORMATS = {"int": "#,##0", "duration": "[h]:mm:ss", "datetime": "yyyy-mm-dd hh:mm:ss"}


def _xlsx_value(value: Any, column: Column, tzinfo: Any) -> Any:
    v = raw(value)
    if v is None or v == "":
        return None
    try:
        if column.kind == "int":
            return int(v)
        if column.kind == "float":
            return float(v)
        if column.kind == "pct":
            return float(v) / 100.0
        if column.kind == "duration":
            return float(v) / 86400.0
        if column.kind == "datetime":
            return local_dt(float(v), tzinfo).replace(tzinfo=None, microsecond=0)
        if column.kind == "bool":
            return bool(v)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return clean_text(_ILLEGAL_XML.sub("", str(v)))[:32767]


def _number_format(column: Column) -> str | None:
    if column.kind == "float":
        return "#,##0" + ("." + "0" * column.digits if column.digits else "")
    if column.kind == "pct":
        return "0" + ("." + "0" * column.digits if column.digits else "") + "%"
    return _XLSX_FORMATS.get(column.kind)


def to_xlsx(tables: Sequence[Table], tz: Any = None, zone_label: str = "", created: _dt.datetime | None = None) -> bytes:
    """Workbook with one sheet per table (in order). `zone_label` (e.g. 'America/New_York') is appended to datetime
    headers as '(<zone>)' so the wall times are unambiguous. `created` pins the document timestamp (tests)."""
    import openpyxl  # dependency of the monolith; imported lazily so HTML-only users do not pay for it
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    from .model import zone as _zone

    tzinfo = tz if isinstance(tz, _dt.tzinfo) else _zone(tz)
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    used: set[str] = set()
    bold = Font(bold=True)
    fill = PatternFill("solid", fgColor="EEF1F1")
    for table in tables or [Table("Empty", [Column("x", "")], [])]:
        ws = wb.create_sheet(sheet_title(table.name, used))
        headers = []
        for c in table.columns:
            head = c.heading
            if c.kind == "datetime" and zone_label:
                head = f"{head} ({zone_label})"
            headers.append(clean_text(_ILLEGAL_XML.sub("", head)))
        widths = [max(8, len(hd) + 2) for hd in headers]
        for ci, head in enumerate(headers, 1):
            cell = ws.cell(1, ci, head)
            cell.data_type = "s"
            cell.font = bold
            cell.fill = fill
            cell.alignment = Alignment(vertical="top")
        formats = [_number_format(c) for c in table.columns]
        rows = table.materialised()
        for ri, row in enumerate(rows, 2):
            for ci, (value, column) in enumerate(zip(row, table.columns), 1):
                v = _xlsx_value(value, column, tzinfo)
                cell = ws.cell(ri, ci, v)
                if isinstance(v, str):
                    cell.data_type = "s"  # never a formula, whatever the text starts with
                    if ri < 200:
                        widths[ci - 1] = max(widths[ci - 1], min(60, len(v) + 2))
                elif v is not None and formats[ci - 1]:
                    cell.number_format = formats[ci - 1]
        for ci, column in enumerate(table.columns, 1):
            width = column.width or (20 if column.kind == "datetime" else widths[ci - 1])
            ws.column_dimensions[get_column_letter(ci)].width = width
        if table.freeze:
            ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = f"A1:{get_column_letter(len(table.columns))}{len(rows) + 1}"
    if created is not None:
        wb.properties.created = created
        wb.properties.modified = created
    out = io.BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


def cell(value: Any, status: str = "", display: str | None = None) -> Cell:
    """Shorthand for model.Cell."""
    return Cell(value, status, display)
