# Cycle 22 W0: shared report renderer (`streamscope.reporting.render`)

Status: implemented on its own branch (2026-11-21), unit-tested offline. Design: `docs/design/cycle22-live-stream-reports.md` section 8,
`docs/design/cycle20-pq-library-ingest-reports.md` section 7 (W6). Users: cycle 22 W2 (live-stream reports, `reporting/compute.py`
and friends) and cycle 20 W6 (`pq_report.py`). Neither report formats output itself: both build a document from these
components and a list of `Table`s, then call `build_outputs()`.

No new dependency. HTML and SVG are built in pure Python, XLSX uses openpyxl (already a monolith dependency), PDF uses
WeasyPrint only when it imports. The stylesheet is a Python string (`theme.py`), not a `report.css` file, so `pyproject.toml`
package data does not change. Adding the `pdf` extra (`weasyprint>=66,<80`) is W2's `pyproject.toml` change.

## Package layout

| Module | What it holds |
|---|---|
| `reporting/__init__.py` | package docstring only (W2 adds `compute`, `periods`, `schedule`, `api` next to `render/`) |
| `render/model.py` | `Column`, `Cell`, `Table`, `kv_table`; value formatting; time zone helpers; `clean_text` |
| `render/html.py` | `Markup`, `escape`, `h()` element builder; components; `document()` |
| `render/svg.py` | `line_chart`, `bar_chart`, `cdf_chart`, `timeline_chart`; `Series`, `BarSeries`; ticks, `downsample_minmax`, `cdf_points` |
| `render/theme.py` | palette (UI chart colours), status colours, `stylesheet()`, `paper_for_zone()`, `css_string()` |
| `render/tables.py` | `to_csv`, `csv_bundle`, `to_xlsx`, `slug`, `report_filename` |
| `render/pdf.py` | `available()`, `render_pdf()` -> `PdfResult`, `to_pdf()`, inline-only URL fetcher |
| `render/outputs.py` | `Output`, `build_outputs()`, `fit_attachments()`, `ATTACHMENT_BUDGET`, `MIME` |

Import everything from `streamscope.reporting.render` (its `__all__` lists the public names).

## 1. The table model (one source for HTML, CSV and XLSX)

```python
from streamscope.reporting import render as r

cols = [r.Column("name", "Input"),
        r.Column("avail", "Availability", "pct", digits=3),       # value 99.981 means 99.981 %
        r.Column("down", "Downtime", "duration"),                  # seconds
        r.Column("first", "First outage", "datetime"),             # epoch seconds (UTC)
        r.Column("rate", "Mean bitrate", "float", 2, unit="Mb/s"),
        r.Column("n", "Outages", "int"), r.Column("ok", "SLA met", "bool")]
rows = [{"name": "SPORTS1-VVC", "avail": r.Cell(99.981, "ok"), "down": 16.4, "first": 1793511000, ...}]
inputs = r.Table("Inputs", cols, rows, title="Per input", note="Unknown time excluded.")
```

* `Column(key, label, kind="text", digits=2, unit="", width=0)`. Kinds: `text`, `int`, `float`, `pct` (0..100), `duration`
  (seconds), `datetime` (epoch s), `bool`. `width` only sets the XLSX column width.
* Rows are mappings (by `key`) or sequences (by position); generators are fine (consumed once, cached).
* `Cell(value, status="", display=None)`: `status` in `ok|warn|bad|unknown|neutral` colours the HTML cell; a status cell without
  text shows "OK/Warning/Fail/Unknown" so colour is never the only signal. `display` overrides the HTML text only; CSV and XLSX
  always get the raw value.
* `None`, `""`, NaN and infinities are "no value": a dash in HTML, empty in CSV/XLSX.
* `kv_table(name, pairs, title="")`: two-column table for Summary, Metadata, Definitions sheets.
* `Table.name` is the CSV file stem and the XLSX sheet name (sanitised: 31 chars, no `[]:*?/\`, unique), `title` the HTML caption.

| Kind | HTML | CSV | XLSX |
|---|---|---|---|
| int | `12,345` | `12345` | number, `#,##0` |
| float | `4.91` (digits) | `4.912` rounded to digits, trailing zeros trimmed | number, `#,##0.00` |
| pct | `99.981 %` | `99.981` | fraction `0.99981`, `0.000%` |
| duration | `0:00:16`, `3 d 01:02:05` | seconds `262925` | Excel time `value/86400`, `[h]:mm:ss` |
| datetime | `2026-11-01 01:30:00` in a `<time datetime="...-04:00">` | ISO local with offset + extra `<label> (epoch)` column | local wall time, header gets `(<zone>)` when `zone_label` is passed |
| bool | yes/no | true/false | TRUE/FALSE |

Times are always shown in the zone passed as `tz` (IANA name or `tzinfo`; `None`/`"UTC"` = UTC; unknown names raise
`ValueError`). Helpers: `iso_local(epoch, tz)`, `fmt_datetime(epoch, tz)`, `fmt_duration(seconds)`, `format_value(v, column, tz)`.

## 2. HTML components

All take plain strings and escape them; only `Markup` (from this package) passes through unescaped.

```python
doc = r.document(
    f"{name}: {period_label}",
    r.title_block(name, "Live-stream health", [("Period", period_label), ("Zone", tz), ("Generated", generated)]),
    r.kpi_tiles([{"label": "Availability", "value": 99.95, "column": r.Column("a", "", "pct", 3), "status": "ok"},
                 {"label": "Outages", "value": 3, "note": "2 inputs"},
                 {"label": "Mean bitrate", "value": 4.5, "unit": "Mb/s"}]),
    r.notes(data_notes),                                   # caveat box; [] renders nothing
    r.section("Inputs", r.table(inputs, tz, max_rows=200)),  # HTML/PDF truncated with a note; CSV/XLSX keep all rows
    r.section("Bitrate", r.figure(r.line_chart(...), "caption"), page_break=True),
    r.definitions([("Availability", "Up / (period - unknown)")]),
    paper=r.paper_for_zone(tz), orientation="portrait",
    header_right=f"{period_label}, {tz}", footer_left=instance_name)
```

* `document(title, *body, paper="letter"|"a4", orientation="portrait"|"landscape", header_left=title, header_right="",
  footer_left="", lang="en") -> str`: complete self-contained page (inline CSS, no external URL). Page margins carry
  header/footer text and "Page n of m" (WeasyPrint and browsers that support `@page` margin boxes).
* `title_block(title, subtitle="", meta=[(label, value)])`, `kpi_tiles([{label, value, unit?, note?, status?, column?}])`,
  `table(Table, tz, max_rows=None, empty_text=...)`, `section(title, *children, id=None, page_break=False, level=2|3)`,
  `paragraph(text)` (blank line = new paragraph, newline = `<br>`, for user notes), `notes(items, title="Notes")`,
  `definitions(pairs)`, `figure(svg_markup, caption="")`, `image(bytes, mime, alt, width)` (PNG/JPEG/GIF/WebP as data URI,
  for PQ thumbnails).
* `h(tag, attrs, *children)` for anything else: `h("p", {"class": "rp-note"}, "text", r.h("b", None, "x"))`. It refuses
  `script/style/iframe/object/embed`, `on*` attributes and odd names; `href`/`src` values that are not `http(s):`, `mailto:`,
  `#` or `data:image/...;base64,` become `#`.
* Paper: cycle 22 uses `paper_for_zone(tz)` (Letter for `America/*`, A4 otherwise); cycle 20 templates pass their own
  `paper` (default `letter`, answer 20.6).
* Theme: light print theme everywhere (PDF, email, print). Exported HTML opened on screen in a dark browser gets a
  `prefers-color-scheme: dark` block (screen media only), including the chart series via `rc-*` classes (same mapping as
  the app's `DARK_SERIES`). The in-app report view (cycle 22 W3) renders from JSON with the app's own CSS variables.
* CSS class prefixes: `rp-` (document), `rc-` (charts). Do not reuse them in `styles.css`.

## 3. Charts (inline SVG, same markup in HTML, email preview and PDF)

Deterministic output (0.1 px rounding), no ids (several charts per page), `role="img"`, `aria-label` and `<title>`, a
legend for 2+ series, dashes on series 5-8 as a second encoding, native `<title>` tooltips on bars and timeline segments.
Width defaults to 720 px (fits a Letter/A4 portrait text block); CSS scales them to the column. Empty input draws a
"No data" frame instead of raising.

```python
r.line_chart([r.Series("SPORTS1-VVC", [(t, mbps), ...]), ...], title="Bitrate", x_kind="time", tz=tz, y_label="Mb/s",
             thresholds=[(2.5, "minimum")], y_min=None, y_max=None, max_points=1500, step=False, vlines=())
r.line_chart([r.Series(enc, [(frame_or_seconds, vmaf), ...])], x_kind="number", x_label="Time (s)", y_min=0, y_max=100,
             thresholds=[(93, "pass"), (85, "warn")])                            # PQ per-frame chart
r.line_chart([r.Series("Ladder", [(kbps, vmaf), ...])], x_label="Bitrate (kb/s)", y_label="VMAF")  # PQ rate-quality
r.bar_chart(["11-01", "11-02"], [r.BarSeries("Set A", [99.1, 100])], unit="%", digits=1)            # vertical, grouped
r.bar_chart(input_names, [r.BarSeries("Availability", values)], horizontal=True, unit="%", digits=2,
            value_min=95, value_max=100)   # cut axis is announced in the title ("axis starts at 95")
r.cdf_chart([("enc 1080p", vmaf_values), ("enc 720p", vmaf_values2)], x_label="VMAF", thresholds=[(93, "pass")])
r.timeline_chart([("SPORTS1-VVC", [(t0, t1, "down"), (t2, t3, "unknown")]), ...], start, end, tz=tz)
```

* `Series(name, points, color=None)`: `(x, y)` pairs; `y=None` breaks the line. Default colours follow the palette order
  (`theme.SERIES`, taken from the UI chart colours and ordered for colour-blind separation; status red is not a series colour).
  Pass `color` only for a meaning that must not change (it then has no dark-screen mapping).
* `x_kind="time"`: x in epoch seconds, ticks on wall-clock boundaries of `tz` (DST-aware: the 25 h day ticks 00/06/12/18
  local, a skipped hour is never labelled), labels `HH:MM`, `MM-DD HH:MM` at day changes, `MM-DD`, or `YYYY-MM` beyond 120 days.
* `downsample_minmax(points, max_points=1500)` is applied by `line_chart` (cycle 20: <= 1500 points per series, min and max
  of each bucket kept so single-frame drops stay visible; gaps preserved).
* `cdf_points(values, max_points=400)` -> `[(value, percent <= value)]`; `cdf_chart` draws it as a step line, y 0-100 %.
* Timeline states: `down` (red), `warn` (amber, "Degraded"), `unknown` (grey), `maint` (blue); segments under 1 px are drawn 1 px wide.
* Only one y axis per chart. Two measures of different scale go in two charts.
* No scatter-only chart: the PQ rate-quality chart is a `line_chart` through the ladder points (sorted by bitrate).

## 4. CSV and XLSX

* `to_csv(table, tz) -> bytes`: UTF-8 with BOM, CRLF. Text starting with `= + - @ TAB CR` gets a leading `'` (formula
  injection). `csv_bundle(tables, tz, zip_name)` -> `(filename, mime, bytes)`: one table gives a `.csv`, several a zip of
  `<slug(name)>.csv` (unique names, fixed member timestamps so identical input gives identical bytes).
* `to_xlsx(tables, tz, zone_label="", created=None) -> bytes`: one sheet per table in order, bold shaded frozen header,
  auto-filter, number formats as in the table above. Strings are always stored as strings (a name like `=HYPERLINK(...)` is
  never a formula); control characters are removed. `created` pins the document timestamp (tests). An XLSX chart
  (`openpyxl.chart`, cycle 20 optional) can be added by the caller after `openpyxl.load_workbook` of the bytes; the renderer
  does not do it.
* File names: `report_filename(kind, name, period, ext)` -> `report-NOC-daily-2026-11-20.pdf` (ASCII slug, safe for
  `Content-Disposition`); `slug(text)`.

## 5. PDF (optional)

* `available() -> bool`; `unavailable_detail() -> str` (reason for logs/Admin); `version()`.
* `render_pdf(html) -> PdfResult(ok, data, reason, fallback, blocked_urls)`. Without WeasyPrint or Pango: `ok=False`,
  `reason = PDF_UNAVAILABLE` ("PDF output is not available on this server; use HTML and the browser's Save as PDF", the
  cycle 20 400 text), `fallback="browser-print"`. Render errors are also returned, never raised.
* `to_pdf(html) -> bytes` raises `PdfUnavailable(reason)` instead.
* WeasyPrint runs with `base_url=None` and a URL fetcher that serves only `data:` URIs; every other URL (http, https, file,
  ftp) is refused and listed in `blocked_urls`, so a report can never make an outbound request or read a local file. Both
  fetcher APIs are supported (function before WeasyPrint 68, `URLFetcher` subclass from 68).
* The import is probed once per process and never retried (a second import after a failed cffi `dlopen` crashed the
  test process on macOS with Homebrew GLib). After installing Pango the service must be restarted to get PDF.
* WeasyPrint is CPU-bound: callers run it in their worker thread at low priority (`os.nice(10)`), as both designs say.

## 6. Outputs and email attachments

```python
res = r.build_outputs(["pdf", "xlsx", "csv", "html"], html=doc, tables=[summary, inputs, outages],
                      kind="report", name=definition_name, period="2026-11-20", tz=tz, zone_label=tz)
res.outputs        # [Output(format, filename, mime, data)], in request order, duplicates dropped
res.unavailable    # {"pdf": PDF_UNAVAILABLE} when WeasyPrint is missing (scheduled mail then attaches XLSX/HTML)
attached, left_out = r.fit_attachments(res.outputs)       # keeps priority order within 3 MB
notify.build_message(channel, payload, attachments=[o.attachment() for o in attached])  # (filename, mime, bytes)
```

* `ATTACHMENT_BUDGET = 3 * 1024 * 1024` bytes of raw file size (Graph single-request limit, design 5.3). Whatever is left
  out goes as a link (`public_url`) in the mail body; that decision belongs to W2.
* `Output.attachment()` returns the `(filename, mime, bytes)` triple that cycle 22 section 5.3 specifies for `build_message`.
* `MIME` maps `html`, `pdf`, `csv`, `zip`, `xlsx` to content types.

## 7. Escaping rules (report names, input names, notes and metadata come from users)

* HTML text and attributes: `html.escape(quote=True)` everywhere; SVG text likewise (the SVG is parsed as XML in tests).
* C0 control characters and the bidi embedding/override/isolate characters (U+202A-202E, U+2066-2069) are replaced with
  U+FFFD in HTML, SVG, CSS strings, CSV and XLSX (`clean_text`), so a name cannot visually reorder a report.
* `@page` header/footer strings are CSS-escaped (`css_string`: everything outside a safe ASCII set becomes `\hex `), so they
  cannot close the string or the `<style>` element.
* CSV formula prefixes, XLSX strings stored as strings, file names reduced to ASCII slugs.

## 8. Mapping to the two designs

| Need | Cycle 22 W2 | Cycle 20 W6 |
|---|---|---|
| Document | title block, KPI tiles, inputs/outages/incidents tables, definitions, `notes(data_notes)` | cover (`title_block` + `paragraph(notes)`), metadata (`kv_table`/`table`), summary table, thresholds (`Cell` status), method |
| Charts | `bar_chart(horizontal=True)` availability per input, `timeline_chart` outages, `bar_chart` daily, `line_chart(x_kind="time")` bitrate band | `line_chart` per-frame and rate-quality, `cdf_chart` distribution, `thresholds`/`vlines` pass/warn |
| Images | none | `image(jpeg_bytes)` thumbnails (`data:` URI, allowed by the PDF fetcher) |
| Paper | `paper_for_zone(tz)` | template `paper` / `orientation` |
| CSV | one file per section, zipped | `summary.csv` + one per job, zipped when more than one |
| XLSX sheets | Summary, Inputs, Outages, Incidents, Alarms, TR101290, Bitrate, Transport, SCTE35, Monitoring, Definitions | Summary, Metadata, `Frames <n>` |
| PDF missing | `capabilities.pdf = pdf_available()`; mail attaches XLSX/HTML | `formats` without `pdf`; 400 with `PDF_UNAVAILABLE` |

The renderer is pure and has no monolith imports, so services vendor `streamscope/reporting` unchanged through their
`prepare-context.sh` (design 8.2).

## 9. Tests

`tests/cycle22/test_render_{html,svg,tables,pdf}.py`, goldens in `tests/cycle22/golden/render/` (document.html, five SVGs,
two CSVs). Run:

```sh
PYTHONPATH=src:tests python -m unittest discover -s tests -t tests -p 'test_render_*.py'
UPDATE_GOLDEN=1 PYTHONPATH=src:tests python -m unittest discover -s tests -t tests -p 'test_render_*.py'   # accept changes
```

Covered: escaping of hostile names in every format (HTML parsed for balance, SVG parsed as XML), refused tags/attributes/URLs,
formatting per kind, DST (2026-11-01 ambiguous 01:30, 2026-03-08 missing 02:00, +05:45), tick placement, downsampling keeps
extremes and gaps, CDF, CSV bytes and zip, XLSX read back with openpyxl (values, number formats, sheet names, formula-like
text), file names, attachment budget, PDF fallback, the inline-only fetcher against fake WeasyPrint modules (both APIs).
The real PDF smoke test (page count and text with pypdf, external URL blocked) runs only where WeasyPrint imports.

## 10. Not verified

* Real PDF output: WeasyPrint 70.0 installs from pip on macOS but cannot load Pango here (not installed; not installed on
  the lab either until the approved 0.16.0 upgrade), so the PDF smoke test was skipped and the fetcher was tested only
  against fake modules. Layout fidelity of tiles, page margin boxes and inline SVG in WeasyPrint must be checked on the lab
  or in the report-service image.
* Python 3.11 (lab runtime) was not run; tests ran on 3.14. The code avoids 3.12+ syntax.
* Rendering was checked by eye in Chromium (light and dark screen); not in Excel, LibreOffice or mail clients.
