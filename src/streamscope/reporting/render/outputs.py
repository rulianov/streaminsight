"""Rendered files and the email attachment budget.

`build_outputs()` turns one HTML document plus the report's tables into the requested formats; `fit_attachments()` picks
what goes into an email under the 3 MB budget (Microsoft Graph single-request limit, cycle 22 section 5.3); whatever does
not fit is reported so the caller can put a download link in the mail instead.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from . import pdf as _pdf
from . import tables as _tables
from .model import Table

ATTACHMENT_BUDGET = 3 * 1024 * 1024  # bytes, raw file sizes summed (before base64)
FORMATS = ("html", "pdf", "csv", "xlsx")
MIME = {
    "html": "text/html; charset=utf-8",
    "pdf": "application/pdf",
    "csv": "text/csv; charset=utf-8",
    "zip": "application/zip",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


@dataclass
class Output:
    format: str  # html | pdf | csv | xlsx
    filename: str
    mime: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    def attachment(self) -> tuple[str, str, bytes]:
        """(filename, mime, bytes): the shape notify.build_message(attachments=...) takes."""
        return self.filename, self.mime.split(";")[0], self.data


@dataclass
class BuildResult:
    outputs: list[Output] = field(default_factory=list)
    unavailable: dict[str, str] = field(default_factory=dict)  # format -> reason (pdf without WeasyPrint)

    def get(self, fmt: str) -> Output | None:
        return next((o for o in self.outputs if o.format == fmt), None)


def build_outputs(formats: Sequence[str], *, html: str, tables: Sequence[Table], kind: str, name: str, period: str,
                  tz: Any = None, zone_label: str = "", created: Any = None) -> BuildResult:
    """Render the requested formats. File names: <kind>-<name>-<period>.<ext> (slugged); CSV is a .zip when there is
    more than one table. PDF without WeasyPrint is skipped and listed in `unavailable` (never raises for it)."""
    result = BuildResult()
    for fmt in formats:
        if fmt not in FORMATS:
            raise ValueError(f"unknown format {fmt!r}")
    for fmt in dict.fromkeys(formats):
        if fmt == "html":
            data = html.encode("utf-8")
            result.outputs.append(Output("html", _tables.report_filename(kind, name, period, "html"), MIME["html"], data))
        elif fmt == "pdf":
            rendered = _pdf.render_pdf(html)
            if rendered.ok and rendered.data is not None:
                result.outputs.append(Output("pdf", _tables.report_filename(kind, name, period, "pdf"), MIME["pdf"],
                                             rendered.data))
            else:
                result.unavailable["pdf"] = rendered.reason
        elif fmt == "csv":
            zip_name = _tables.report_filename(kind, name, period, "zip")
            fname, mime, data = _tables.csv_bundle(tables, tz, zip_name)
            if len(tables) == 1:
                fname = _tables.report_filename(kind, name, period, "csv")
            result.outputs.append(Output("csv", fname, mime, data))
        else:
            data = _tables.to_xlsx(tables, tz, zone_label=zone_label, created=created)
            result.outputs.append(Output("xlsx", _tables.report_filename(kind, name, period, "xlsx"), MIME["xlsx"], data))
    return result


def fit_attachments(outputs: Sequence[Output], budget: int = ATTACHMENT_BUDGET) -> tuple[list[Output], list[Output]]:
    """Keep outputs in the given (priority) order while the running total stays within `budget`; returns
    (attached, left_out). A file larger than the budget on its own is always left out."""
    attached, left, total = [], [], 0
    for out in outputs:
        if total + out.size <= budget:
            attached.append(out)
            total += out.size
        else:
            left.append(out)
    return attached, left
