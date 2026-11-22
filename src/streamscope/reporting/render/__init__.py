"""Shared report renderer (cycle 22 W0; used by cycle 22 live-stream reports and the cycle 20 PQ report builder).

No new dependencies: HTML is built with an escaping element builder, charts are inline SVG, XLSX uses openpyxl (already a
monolith dependency) and PDF uses WeasyPrint only when it is importable. API description: docs/cycle22-w0-renderer.md.
"""
from .html import (Markup, definitions, document, escape, figure, h, image, join, kpi_tiles, notes, paragraph, section,
                   table, title_block)
from .model import Cell, Column, Table, fmt_datetime, fmt_duration, format_value, iso_local, kv_table
from .outputs import ATTACHMENT_BUDGET, FORMATS, MIME, BuildResult, Output, build_outputs, fit_attachments
from .pdf import UNAVAILABLE as PDF_UNAVAILABLE
from .pdf import PdfResult, PdfUnavailable, render_pdf, to_pdf
from .pdf import available as pdf_available
from .svg import BarSeries, Series, bar_chart, cdf_chart, cdf_points, downsample_minmax, line_chart, timeline_chart
from .tables import csv_bundle, report_filename, slug, to_csv, to_xlsx
from .theme import paper_for_zone

__all__ = [
    "ATTACHMENT_BUDGET", "BarSeries", "BuildResult", "Cell", "Column", "FORMATS", "MIME", "Markup", "Output",
    "PDF_UNAVAILABLE", "PdfResult", "PdfUnavailable", "Series", "Table", "bar_chart", "build_outputs", "cdf_chart",
    "cdf_points", "csv_bundle", "definitions", "document", "downsample_minmax", "escape", "figure", "fit_attachments",
    "fmt_datetime", "fmt_duration", "format_value", "h", "image", "iso_local", "join", "kpi_tiles", "kv_table",
    "line_chart", "notes", "paper_for_zone", "paragraph", "pdf_available", "render_pdf", "report_filename", "section",
    "slug", "table", "timeline_chart", "title_block", "to_csv", "to_pdf", "to_xlsx",
]
