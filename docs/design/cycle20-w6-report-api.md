# Cycle 20 W6: PQ report API contract

Design: `docs/design/cycle20-pq-library-ingest-reports.md` section 7. This file is the exact contract between the report
backend (monolith `streamscope/pq_report.py` + `pq_reports.py` + `app.py` `/api/pq/report*`, and pq-service 1.1.0)
and the PQ page UI (`#pq-report-dialog`, `#pq-reports`). Monolith and pq-service serve the same paths, bodies,
status codes and error texts. Everything is JSON (`application/json`) unless stated.

Errors: `400 {"error": "<text for the user>"}` for invalid input, unknown ids and refused actions;
`404 {"error": "..."}` only for a download whose file does not exist; pq-service also `503 {"error":"database unavailable"}`.

## 1. Capabilities

`GET /api/pq/reports/capabilities` ->

```json
{"formats": ["html", "csv", "xlsx"],            // + "pdf" when WeasyPrint/Pango work on this server
 "pdf": false, "pdf_reason": "PDF output is not available on this server; use HTML and the browser's Save as PDF",
 "thumbnails": true,
 "metrics": [{"key": "vmaf", "label": "VMAF"}, {"key": "vmaf_neg", "label": "VMAF NEG"},
             {"key": "psnr_y", "label": "PSNR Y"}, {"key": "psnr_cb", "label": "PSNR Cb"}, {"key": "psnr_cr", "label": "PSNR Cr"},
             {"key": "ssim", "label": "SSIM"}, {"key": "ms_ssim", "label": "MS-SSIM"}],
 "stats": ["mean", "harmonic_mean", "median", "p1", "p5", "min", "max", "std"],
 "metadata_fields": ["title", "description", "reference", "role", "tags", "settings", "origin", "sha256", "format"],
 "sections": [{"type": "cover", "label": "Cover", "defaults": {"notes": true}}, ...],   // see 2.2, in this order
 "papers": ["letter", "a4"], "orientations": ["portrait", "landscape"],
 "max_jobs": 48, "preview_max_jobs": 12, "max_templates": 50, "max_notes": 4000, "max_title": 200}
```

`thumbnails` is `true` (cycle 21 `pq_frames.thumbnail_pair` is available). When `pdf` is false, the UI disables the PDF
checkbox and shows `pdf_reason` as the hint.

## 2. Templates

### 2.1 Template document (`version: 1`)

```json
{"version": 1, "name": "Ladder summary", "paper": "letter", "orientation": "portrait",
 "title": "{set name}", "metrics": ["vmaf", "psnr_y", "ssim"],
 "sections": [{"type": "cover", "notes": true}, {"type": "summary_table", "stats": ["mean", "p5", "min"], "sort": "vmaf",
               "delta_to_best": true}],
 "formats": ["html", "xlsx"]}
```

| Key | Rule (default when missing) |
|---|---|
| `version` | `1` |
| `name` | 1..80 printable characters (required for saved templates; inline templates default to `Custom`) |
| `paper` | `letter` (default, answer 20.6) or `a4` |
| `orientation` | `portrait` (default) or `landscape` |
| `title` | <= 200 characters, default `{set name}`. `{set name}` is replaced by the comparison set name of the jobs (several sets: names joined with ` + `; none: `Picture quality report`) |
| `metrics` | non-empty subset of the capability metric keys, kept in capability order (default `["vmaf","psnr_y","ssim"]`). Metrics a job did not measure (e.g. `vmaf_neg` without "extended") show as a dash |
| `sections` | 1..20 objects, each `{"type": ..., options}`; unknown types or option keys are refused; missing options take the defaults below. A type may appear more than once (e.g. two `per_frame` charts for different metrics) |
| `formats` | non-empty subset of `html`, `pdf`, `csv`, `xlsx` (default `["html"]`) |

### 2.2 Sections and options (defaults in brackets)

| `type` | Options |
|---|---|
| `cover` | `notes` bool [true]: title block (title, created, jobs, references, model) and the request notes |
| `metadata` | `fields` subset of `metadata_fields` [all]: one table per reference group, a row per file (reference + encodes). Live library metadata, job snapshot as fallback |
| `summary_table` | `stats` subset of `stats` [`["mean","harmonic_mean","p1","p5","min","max"]`]; `sort` metric key or `""` (job order) [`"vmaf"`]; `delta_to_best` bool [true]: extra column "delta to best" of the sort metric's mean |
| `rate_quality` | `metric` [`"vmaf"`]: line chart quality vs bitrate (kb/s) per reference group, plus a table |
| `per_frame` | `metric` [`"vmaf"`]; `smoothing_s` 0..60 [0] (centred rolling mean, 0 = raw); `one_chart_per_encode` bool [false] |
| `distribution` | `metric` [`"vmaf"`]: CDF chart per reference group |
| `worst_segments` | `metric` [`"vmaf"`]; `count` 1..20 [5]; `window_s` 0.1..60 [2.0]; `thumbnails` bool [true] (reference/output JPEG pair of the worst picture of each window; ignored by preview) |
| `thresholds` | `metric` [`"vmaf"`]; `pass` [93], `warn` [85], numbers with `warn <= pass`: pass/warn/fail per encode (mean and % of pictures below `warn`) |
| `alignment` | `warnings` bool [true]; `sync_events` bool [true] |
| `method` | no options: model, scoring size, filters, definitions |

Built-in templates (read-only, `builtin: true`): `builtin-summary` "Summary" (cover, metadata, summary_table,
rate_quality, thresholds; html+pdf when available, else html), `builtin-full` "Full technical" (all ten sections),
`builtin-data` "Data only" (summary_table; csv+xlsx).

### 2.3 Routes

* `GET /api/pq/report-templates` -> `{"templates": [item, ...]}`: built-ins first, then saved ones by name.
  `item` = the template document plus `"id"`, `"builtin"`, `"created"`, `"updated"` (epoch seconds; 0 for built-ins).
* `POST /api/pq/report-templates` body = template document -> `201 item`. Errors: `a template named "X" already exists`,
  `at most 50 templates can be saved`, validation texts.
* `PUT /api/pq/report-templates/{id}` body = template document -> `200 item`. Built-in: `built-in templates are read-only`.
  Unknown id: `template not found`.
* `DELETE /api/pq/report-templates/{id}` -> `{"deleted": id}`. Reports keep their own copy of the template.

Ids: built-ins `builtin-summary|builtin-full|builtin-data`, saved `tpl-<8 hex>`.

## 3. Reports

### 3.1 Create

`POST /api/pq/reports`

```json
{"template_id": "builtin-summary",      // or "template": {...inline document}; exactly one of the two
 "job_ids": ["1763700000-ab12cd34", "..."],   // 1..48 distinct, all status "complete"
 "title": "optional, <= 200, overrides the template title",
 "notes": "optional, <= 4000, plain text (blank line = new paragraph)",
 "formats": ["html", "xlsx"]}           // optional, overrides the template formats
```

-> `202` report document (3.3), status `queued`. Errors: `choose 1 to 48 comparisons`, `comparison not found`,
`comparison <id> is not complete`, `PDF output is not available on this server; use HTML and the browser's Save as PDF`
(when `pdf` is requested without support), `send template_id or template, not both`, `template not found`,
`too many reports are waiting; wait for some to finish` (more than 10 queued/running).
Jobs of different references are allowed: every section groups them by reference.

### 3.2 Preview

`POST /api/pq/reports/preview` (same body; `formats` ignored; at most 12 jobs; no thumbnails; synchronous, about 30 s
budget) -> `200 text/html; charset=utf-8`, the self-contained report page. The UI opens it in a new tab (e.g. from a
Blob URL). Errors as in 3.1 plus `preview takes at most 12 comparisons`.

### 3.3 Report document

```json
{"id": "1763700000-1a2b3c4d", "status": "queued|running|complete|failed", "progress": 0.42,
 "phase": "Per-picture charts",          // section being rendered while running, "" otherwise
 "created": 1763700000.1, "started": 1763700001.0, "finished": 1763700009.5,   // started/finished absent until set
 "title": "Ladder 2026-11 + Sports", "notes": "...", "job_ids": ["..."], "jobs": 6,
 "template_id": "builtin-summary",       // null for an inline template
 "template": {...validated copy, as used},
 "formats": ["html", "xlsx"],
 "files": [{"format": "html", "name": "pq-report-Ladder-2026-11-20.html", "size": 182733,
            "mime": "text/html; charset=utf-8"}, {"format": "xlsx", ...}],
 "unavailable": {},                       // {"pdf": reason} if PDF failed at render time
 "size": 230011, "pinned": false,
 "warnings": ["thumbnails unavailable for encode-270p: ..."],  // non-fatal problems
 "error": "..."}                          // failed only
```

### 3.4 Routes

* `GET /api/pq/reports` -> `{"reports": [doc, ...newest first], "total_bytes": n, "max_bytes": n, "max_reports": 200,
  "warning": ""}`. `warning` is non-empty when storage is above 90 % of a limit or when old reports were deleted
  automatically in the last 7 days.
* `GET /api/pq/reports/{id}` -> doc. Unknown id: `report not found`.
* `PUT /api/pq/reports/{id}` `{"pinned": true|false}` -> doc (pinned reports are never deleted automatically).
* `DELETE /api/pq/reports/{id}` -> `{"deleted": id}`; a running report is cancelled.
* `GET /api/pq/reports/{id}/download?format=html|pdf|csv|xlsx` -> the file, `Content-Disposition: attachment;
  filename*=UTF-8''<name>`; `&inline=1` (HTML only) sends `inline` for a preview in a new tab. CSV is always a `.zip`
  (`summary.csv` + one per-picture CSV per job). Downloads carry
  `Content-Security-Policy: default-src 'none'; img-src data:; style-src 'unsafe-inline'` (so does the preview).
  Not generated / not complete: `404 {"error": "this report has no <format> file"}`. Bad format: 400.

Report ids: `<10 digits>-<8 hex>` (same pattern as PQ jobs). Path regexes: templates `[a-z0-9-]+`, reports `[0-9a-f-]+`.

### 3.5 Limits and lifetime

* Queue: one report at a time per process (monolith: a niced child process; pq-service: KEDA ScaledJob `pq-report`,
  max 2). At most 10 queued/running.
* Storage: monolith `<pq_dir>/reports/<id>/`, pq-service `PQ_RESULTS_DIR/reports/<id>/`. Kept until deleted; after
  each report, the oldest unpinned finished reports are deleted while there are more than 200 or more than
  `pq_reports_max_bytes` (default 5 GiB; pq-service `PQ_REPORTS_MAX_BYTES`).

## 4. Output contents

* **HTML**: one file, inline CSS + SVG + base64 JPEG thumbnails, print CSS (page break per section), Letter/A4 from the
  template, dark screen block. Display names: library `title`, else snapshot title, else file stem.
* **PDF**: WeasyPrint render of the same HTML (no outbound URLs).
* **CSV**: zip of `summary.csv` (one row per job: names, reference, set, bitrate, pictures, every selected metric x
  stat of the first `summary_table` section, or the default stats) and `frames-<n>-<slug>.csv` per job with the
  columns of `/api/pq/jobs/{id}/csv`.
* File names: `pq-report-<title slug>-<YYYY-MM-DD>.<ext>` (date of creation in the report time zone).

## 5. Server settings

* Monolith (`config.json`): `pq_reports_max_bytes` (default 5 GiB), `report_timezone` (IANA, default `UTC`; used for
  "Created" and file-name dates). Live metadata from the library (`Library.meta`), thumbnails decoded locally
  (`pq_frames.thumbnail_pair(cache_dir=...)`) in the report child process.
* pq-service (env): `PQ_CATALOG_URL` (media-catalog, `GET /v1/files/meta?path=`, 2 s), `PQ_INSPECTOR_URL`
  (media-inspector, thumbnails; empty = no thumbnails, with a report warning), `PQ_REPORTS_MAX_BYTES`, `PQ_MAX_REPORTS`,
  `PQ_REPORT_TZ`. Chart values under `report:`.
* **XLSX**: sheets `Summary`, `Metadata`, `Frames 1..n` (per-picture, all measured metrics); a native line chart of the
  first metric per picture for up to 8 jobs on a `Chart` sheet.
