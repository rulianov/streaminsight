# Cycle 22: live-stream reports, implementation notes (W1, W2, W3 in the monolith)

Design: `docs/cycle22-live-stream-reports.md`; renderer: `docs/cycle22-w0-renderer.md`; answers: `docs/cycles18-23-open-questions.md`
(22.1 down = >= 10 s without packets, monitor downtime = unknown; 22.2 report-owned input sets; 22.3 maintenance windows excluded;
22.6 hourly prune). Base: `main` bf8d8cc. No version bumped (main session's step at merge). Cluster work (W4-W6) not started.

## Files

| File | Change |
|---|---|
| `src/streamscope/reporting/state.py` (new) | pure per-second classification of one input window: intervals `up` / `no_signal` / `unknown`, 15-minute counters, outage/glitch runs (merge gap, threshold) |
| `src/streamscope/reporting/store.py` (new) | `rpt_*` schema (`ensure_schema`), `ReportStore`: window writes (one short transaction, neighbour merge), reads on the read pool, documents (definitions, sets, maintenance) with revisions, runs, retention |
| `src/streamscope/reporting/rollup.py` (new) | `Rollup` thread: live quarter hours, resumable newest-first backfill, source history, hourly retention; `compute_window` (alarm/SCTE-35/SRT folding, outage reason from INPUT_FAILED / INPUT_RECONNECT / RECEIVER_RESTART) |
| `src/streamscope/reporting/periods.py` (new) | presets, zones (`settings` / `utc` / `zone:<IANA>`), DST-safe local instants, day edges, schedule instants |
| `src/streamscope/reporting/compute.py` (new) | report JSON (design 5.4): figures per input / set / all, outages, incidents, daily, alarms, TR 101 290, bitrate, network, transport, SCTE-35, monitoring, top offenders, data notes |
| `src/streamscope/reporting/output.py` (new) | report JSON -> `Table`s (one source for in-app view, HTML, PDF, CSV, XLSX), HTML document with SVG charts, view model, email summary |
| `src/streamscope/reporting/schedule.py` (new) | scheduler thread (30 s), due runs (after `schedule.since`, at most 7 missed), claim per (definition, period) |
| `src/streamscope/reporting/api.py` (new) | `ReportService` (owned by `MonitorManager`): validation, data loading incl. raw live tail, runs/exports/files, delivery, `/api/reports*` dispatch |
| `src/streamscope/app.py` | one guard line in `do_GET`, `do_POST`, `do_DELETE` and the method `_reports` (JSON-only POST, 400/404/409) |
| `src/streamscope/monitor.py` | `_idle_sample` zero template; per-minute TR 101 290 accumulator flushed with the PID minute; `MonitorManager` creates/starts/stops `ReportService` and an idle-sample thread (`idle_samples`) |
| `src/streamscope/receiver.py` | `TelemetryStore.tr101290_minute` and the event kind in the supervisor (2 lines; needed because receivers run in child processes) |
| `src/streamscope/store.py` | `ensure_schema` call, `last_metric`, `tr101290_minute`, rpt rows in `clean_database` / `delete_stream_history` (separate key `report_aggregates_deleted`, existing keys unchanged), `prune_batched` |
| `src/streamscope/notify.py` | `build_message(..., attachments=())` (or `payload["attachments"]`), `Notifier.email_destinations()`, `Notifier.send_report()` |
| `pyproject.toml` | extra `pdf = ["weasyprint>=66,<80"]` (no version change) |
| `static/index.html` | 3 lines: Reports tab after Health, `<section id="reports">`, `<script src="/reports.js" defer>` |
| `static/app.js` | 2 lines: `show()` calls `window.siViews?.[view]?.show?.()`; `openFromHash()` accepts `reports` |
| `static/reports.js`, `static/reports-guide.html` (new) | Reports view and guide |
| `static/styles.css` | appended `/* Reports (cycle 22) */` block, variables only (both themes), print rules |
| `tests/cycle22/` | `test_state`, `test_periods`, `test_rollup` (parity with brute force, resume, lock hold, hooks, idle samples), `test_compute`, `test_api_reports` (real `ApiHandler`), `test_email_report` (fake SMTP, budget, scheduler), `synth.py`, `perf_backfill.py`, `ui/run_local.py`, `ui/smtp_sink.py`, `ui/shots/` |
| `tests/cycle18/test_admin_page.py` | tab order now includes `reports` before `admin` (one line) |

## Behaviour

* **Data**: `rpt_intervals` partitions each input's timeline (stored pieces merged with their neighbour, so an input up for a month
  is one row); `rpt_15m` holds the counters; `rpt_codes_15m` alarm/SCTE-35 counts (rollup) and exact TR 101 290 deltas (monitor,
  from the first start of this version: `rpt_meta.tr101290_exact_from`).
* **Rollup**: every 60 s, completed quarter hours up to `now - 90 s`, at most 96 per input per pass; the cursor is written in the
  same transaction as the window. Reports add the not yet rolled tail (and, during the backfill, a not yet backfilled part of at
  most 2 days per input) computed from the raw rows without writing.
* **Backfill**: from the first-start quarter hour backwards, newest first across inputs, one input-hour per step, 50 ms pause,
  thread niced on Linux; progress in `GET /api/reports/capabilities` (`backfill.pct`) and in the page header.
* **Retention**: hourly; report rows 400 days (`report_retention_days`), runs and files 90 days (`report_file_days`), and the
  old raw tables at `retention_days` through `Store.prune_batched` (per input through the `(stream_id, ts)` index, 5,000 rows per
  transaction). The raw prune waits until the backfill is done. The prune at clean shutdown is unchanged.
* **Idle samples**: an enabled input in `failed`, `starting` (after 3 s) or `connecting` state, or `restarting` after a failure, gets
  a 0 b/s row about every 2 s (cumulative counters copied from its last sample, so Overview error windows see no false reset).
* **Time zone**: `settings` = config.json `timezone`, else `$TZ`, else `/etc/localtime` (lab: America/New_York). Report times are
  shown in the report zone, in the page and in every file.
* **Email**: summary body (inline CSS, first 50 inputs) + attachments within 3 MB; without WeasyPrint PDF is replaced by XLSX and
  HTML; files left out are linked (`public_url/#reports/<run_id>`) when the StreamInsight address is set. Report mails go through
  the destination's sender thread (behind alarm mails) and respect `min_interval_s`, also when alarm notifications are off.

## Verification (local, 2026-11-22)

* Unit tests: `PYTHONPATH=src:tests python -m unittest discover -s tests/cycle22 -t tests` -> 108 tests OK (1 skipped: real PDF).
  Whole suite: 745 tests, only the two pre-existing unrelated failures (`cycle15` needs psycopg, `cycle14` quota regex).
* Backfill speed (`tests/cycle22/perf_backfill.py`, 16 inputs x 10 days = 13.8 M rows, Apple silicon, Python 3.14): 272 s wall with
  the default pacing, 51 s of compute (271 k rows/s while working) -> lab extrapolation for 35.7 M rows: about 12 min wall, 2.2 min
  CPU. A writer storing 16 samples/s during the backfill waited median 0.08 ms, p99 1.3 ms, max 36 ms for the store lock.
  Reports on that store: last 24 h 0.05 s, last 7 days 0.21 s, last 30 days 0.32 s.
* Real monolith (`tests/cycle22/ui/run_local.py`, 8 synthetic inputs x 5 days, 3.45 M rows, backfill done in about 2.5 min): saved a
  custom-range report (2026-11-18 06:00 to 2026-11-21 06:00 New York), ran it in the page, exported HTML, CSV (zip of 16 tables) and
  XLSX; availability per input identical in JSON, XLSX, CSV and HTML. PDF: WeasyPrint is not installed here, so the export records
  "PDF output is not available" and the PDF button opens the print dialog.
* Scheduled email: a daily schedule two minutes ahead sent "Daily NOC (scheduled): 2026-11-21" to the local SMTP sink with
  XLSX, CSV zip and HTML attached (PDF fallback), run status `done`, delivery "Accepted by 127.0.0.1:1025". A first attempt against
  `localhost` failed (sink listens on IPv4 only): that run stays `failed` and is not retried automatically (use Send now).
* Screenshots (`tests/cycle22/ui/shots/`): light and dark at 1280 px (editor, tiles, availability bars, timeline, inputs table) and
  dark at 375 px (no horizontal scroll). Deep link `#reports/<run_id>` opens the stored run.

## Deviations from the design

1. `rpt_intervals` also stores `up` intervals (exact figures for any range without counting); `disabled` is not stored: unknown
   time inside disabled/removed periods of `rpt_source_history` is removed at report time. `rpt_15m` has no glitch columns
   (glitches depend on per-report thresholds and come from the intervals).
2. Bitrate p95 is always the p95 of 15-minute means (no 1-minute source), stated in the data notes.
3. Outage reason comes from the input-state alarm within 15 s of the outage start (the samples carry no state).
4. `receiver.py` changed (2 lines) so the child-process receivers can send the TR 101 290 minute; not listed in the design.
5. `clean_database` / `delete_stream_history` report the rpt rows under a new key instead of inside `deleted` (existing tests and
   clients compare `deleted` exactly).
6. Schedules live in the Reports page (the design puts them there); no Admin sub-section was added.
7. A scheduled run that fails (mail server down) is recorded `failed` and not retried by the scheduler.

## Not verified

* Real PDF output (no Pango here) and the email PDF attachment path; Microsoft Graph delivery of attachments.
* Python 3.11 (lab runtime); the code avoids 3.12+ syntax but ran on 3.14 only.
* The lab itself (no access by rule): the 35.7 M-row backfill time is an extrapolation; real receivers in failed/connecting state
  (idle samples were tested with stand-in workers); the print stylesheet in a real print/PDF.
* Mail clients rendering the summary body.
