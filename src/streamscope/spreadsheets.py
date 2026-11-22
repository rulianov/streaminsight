from __future__ import annotations

import io
import math
import zipfile
from dataclasses import fields
from typing import Any

import openpyxl
import xlrd
import xlwt

from .monitor import StreamConfig

MAX_FILE_BYTES = 2 << 20
MAX_ROWS = 1000
# Passphrases are never exported; imported rows keep the saved one.
COLUMNS = tuple(field.name for field in fields(StreamConfig) if field.name != "passphrase")
BOOL_COLUMNS = {"enabled", "pcr_accuracy_alarm"}
INT_COLUMNS = {"expected_bitrate_bps", "capture_seconds", "srt_latency_ms", "encryption_bits", "rist_buffer_ms"}
FLOAT_COLUMNS = {"bitrate_tolerance_percent", "df_limit_ms", "pcr_jitter_limit_ms", "pcr_repetition_limit_ms"}


def _value(column: str, value: Any) -> Any:
    if column in BOOL_COLUMNS:
        text = str(value).strip().lower()
        if text not in {"true", "false", "yes", "no", "1", "0", "1.0", "0.0"}:
            raise ValueError(f"{column} must be TRUE or FALSE")
        return text in {"true", "yes", "1", "1.0"}
    if column in INT_COLUMNS | FLOAT_COLUMNS:
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"{column} must be a finite nonnegative number")
        if column in INT_COLUMNS:
            if not number.is_integer():
                raise ValueError(f"{column} must be a whole number")
            return int(number)
        return number
    return str(value).strip()


def read_inputs(data: bytes) -> list[dict[str, Any]]:
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("choose an Excel file no larger than 2 MiB")
    try:
        if data.startswith(b"PK"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(item.file_size for item in archive.infolist()) > 16 << 20:
                    raise ValueError("expanded workbook is too large")
            workbook = openpyxl.load_workbook(
                io.BytesIO(data), read_only=True, data_only=False, keep_links=False
            )
            try:
                sheet = (
                    workbook["Inputs"]
                    if "Inputs" in workbook.sheetnames
                    else workbook.worksheets[0]
                )
                if sheet.max_column and sheet.max_column > len(COLUMNS):
                    raise ValueError("too many spreadsheet columns")
                rows = []
                for cells in sheet.iter_rows(max_row=MAX_ROWS + 2):
                    if any(cell.data_type == "f" for cell in cells):
                        raise ValueError(
                            "formulas are not allowed in input spreadsheets"
                        )
                    rows.append([cell.value for cell in cells])
            finally:
                workbook.close()
        else:
            workbook = xlrd.open_workbook(file_contents=data, on_demand=True)
            try:
                sheet = (
                    workbook.sheet_by_name("Inputs")
                    if "Inputs" in workbook.sheet_names()
                    else workbook.sheet_by_index(0)
                )
                if sheet.nrows > MAX_ROWS + 1 or sheet.ncols > len(COLUMNS):
                    raise ValueError("spreadsheet has too many rows or columns")
                rows = [sheet.row_values(index) for index in range(sheet.nrows)]
            finally:
                workbook.release_resources()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "cannot read Excel workbook; use a valid .xls or .xlsx file"
        ) from exc
    if not rows:
        raise ValueError("spreadsheet is empty")
    headers = [str(cell).strip() if cell is not None else "" for cell in rows[0]]
    while headers and not headers[-1]:
        headers.pop()
    if len(set(headers)) != len(headers) or any(
        column not in COLUMNS for column in headers
    ):
        raise ValueError(
            "headers must be unique input setting names; use an exported file as the template"
        )
    if not {"id", "name", "url"}.issubset(headers):
        raise ValueError("required columns: id, name, url")
    result = []
    for number, row in enumerate(rows[1:], 2):
        if not any(value is not None and str(value).strip() for value in row):
            continue
        if number > MAX_ROWS + 1:
            raise ValueError(f"at most {MAX_ROWS} rows can be imported")
        try:
            values = {
                key: _value(key, value) if value is not None else ""
                for key, value in zip(headers, row)
                if key == "interface" or value is not None and str(value).strip()
            }
            if not all(values.get(key) for key in ("id", "name", "url")):
                raise ValueError("id, name and url are required")
            result.append(values)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"row {number}: {exc}") from exc
    if not result:
        raise ValueError("spreadsheet has no input rows")
    return result


def write_inputs(inputs: list[dict[str, Any]], format: str = "xls") -> bytes:
    configs = [StreamConfig(**item) for item in inputs]
    output = io.BytesIO()
    if format == "xlsx":
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Inputs"
        for number, values in enumerate(
            [
                COLUMNS,
                *[tuple(getattr(config, key) for key in COLUMNS) for config in configs],
            ],
            1,
        ):
            for column, value in enumerate(values, 1):
                cell = sheet.cell(number, column, value)
                if isinstance(value, str):
                    cell.data_type = "s"
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        workbook.save(output)
        workbook.close()
    elif format == "xls":
        workbook = xlwt.Workbook()
        sheet = workbook.add_sheet("Inputs")
        for number, values in enumerate(
            [
                COLUMNS,
                *[tuple(getattr(config, key) for key in COLUMNS) for config in configs],
            ]
        ):
            for column, value in enumerate(values):
                sheet.write(number, column, value)
                sheet.col(column).width = 11000 if COLUMNS[column] == "url" else 6000
        workbook.save(output)
    else:
        raise ValueError("export format must be xls or xlsx")
    return output.getvalue()
