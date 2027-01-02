# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- No changes of its own; released with the product version.

## 2.3.0
- No changes of its own; released with the product version.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.1.0
- Fix: A/B registration could pick the wrong crop candidate.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.5.0 (cycle 35, DRAFT: the main session sets VERSION, chart and baseline)
- Fixed-overlay warning and optional excluded areas (design `docs/design/cycle35-vmaf-low-range.md` 6.1, 6.2). Needs the monolith baseline with this change (0.23.0).
  - New optional job field `exclude_regions` on `POST /api/pq/jobs`: up to 4 rectangles `{x, y, w, h}` (whole numbers, reference pixels), inside the reference picture and together at most 25 % of it; clear 400 errors otherwise. Stored in the job document, listed by `GET /api/pq/jobs[/{id}]`, absent when not set. Old clients are unchanged.
  - New optional result keys, absent when empty: `overlay_regions` (up to 4 of `{x, y, w, h, share_of_error, coverage_pct, area_pct, samples}`, reference pixels; found by sampling 60 aligned pairs, no score or alignment changes), `excluded_regions`, `compare_excluded`; plus warnings "A fixed overlay was found in the output at ..." and "Scores exclude the area ...". The job `summary` gets `overlay_regions` / `excluded_regions` counts when present.
  - Excluded areas are replaced by the reference picture in the output before libvmaf scoring (no upward bias from a black fill); alignment and the signature caches are not affected.
  - No adapter or schema change: the job document is stored whole and the worker passes it to the monolith `_run`.

## 1.4.1 (cycle 34)
- Fix (cycle 34, `docs/design/cycle34-pq-sync-rootcause.md`): a short, weakly supported lag excursion that returns to the same lag (false 3-picture repeat + drop on 30p-doubled, fine-detail content) is pruned (`framealign._prune_weak_switches`, `EXCURSION_RATIO`). Alignment method string `framealign-v2.1`. Needs monolith baseline 0.22.4.

## 1.4.0 (cycle 28)
- Truthful comparison ETA (design `docs/design/cycle28-pq-eta.md`, W3). Additive job keys on `GET /api/pq/jobs` and `/api/pq/jobs/{id}`,
  absent when unknown: `stage`, `stage_started`, `frames_done`, `frames_total` (from the monolith worker's
  `PROGRESS p stage done total` line), `attempt` (1-based claim count) and `eta_hint`
  (`{samples, s_per_frame, pre_s, tail_s[, seconds]}`, same as the monolith's `pq_jobs.eta_hint` (W2): medians over the last 20
  complete jobs with the same model/extended/threads that stored `timings`; none with fewer than 2; `seconds` = whole job once scoring has `frames_total`). Existing keys unchanged.
- The heartbeat merges the new fields into `jobs.doc` (NULL-stripped); claim and the reaper/release re-queue clear them.
  No schema change (all inside `doc`). An old worker (progress only) or an old UI keeps working.
- Needs the cycle 28 monolith baseline (W2) for the fields to be non-empty; without it the service behaves as 1.3.0 plus `attempt`.

## 1.3.0
- Cycle 26: MPTS support (monolith 0.18.0 baseline). Each side of a job can select a service or video PID; SPTS results unchanged. Chart 0.4.0.

## 1.2.0
- Cycle 24: media-cache cleaning (monolith 0.17.0 baseline). Chart 0.3.0.
- Needs the cycle 24 baseline for signature leases and pins (`PqJobs._run` passes `cache_job`).
- Comparison jobs lease the signatures they read and pin them for `PQ_CACHE_PIN_DAYS` (14) when they complete: through the owner's API
  when `PQ_CACHE_OWNER_URL` is set, no catalog for a read-only `PQ_SIG_CACHE_DIR`, a pod-local catalog otherwise.
- `/v1/cache/results`, `/v1/cache/results/clean` (typed DELETE): PQ results whose source files are gone (health-service, Admin > Maintenance).
- Chart: `cacheManagement.ownerUrl`, `cacheManagement.pinDays`.

## 1.1.1 (chart 0.2.1)
- Tests only: the four worker tests that kill the comparison process group skip when signals are refused (default AppArmor
  profile, `tests/sigprobe.py`); `alive()` treats a zombie as gone (python as PID 1 never reaps the orphaned grandchild) and
  tearDown tolerates a refused kill.

## 1.1.0 (release 1.2, 2026-11-22)
- Schema v3 (expand only): `moved_paths (old, new, moved_at)`, last 5000 kept, chains followed.
- Internal routes (not on the gateway) for media-ingest's inbox moves, the cluster form of `PqJobs.relocate`:
  `POST /v1/relocate/check {path}` -> `{running: [ids], reason}`; `POST /v1/relocate {old, new}` -> rewrites
  `reference/output.path` and `name` of every job using `old` and the same keys in `<id>.result.json`, records the map,
  idempotent; `GET /v1/moved?path=` -> `{path}` (current path or null; used by media-inspector's `_media` fallback).
- Submit with a stale inbox selection resolves through the map (`PqJobs.resolve` reads `self.moved`).
- Cycle 21 W5: the tests pass on the current baseline (framealign v2 results, rate conversion, anchors come with
  `PqJobs` unbound); no code change was needed for that.

### also in 1.1.0: cycle 20 W6, planned 1.1.0 part 2: PQ reports; version and BASELINE are set by the main session
- Report API (contract `docs/design/cycle20-w6-report-api.md`): `GET /api/pq/reports/capabilities`,
  `GET|POST /api/pq/report-templates`, `PUT|DELETE /api/pq/report-templates/{id}`, `GET|POST /api/pq/reports`,
  `GET|PUT|DELETE /api/pq/reports/{id}` (PUT = pin), `GET /api/pq/reports/{id}/download?format=`,
  `POST /api/pq/reports/preview`. Same shapes and error texts as the monolith (`streamscope.pq_reports`).
- Schema version 2: tables `report_templates`, `reports` (queue: claim with `FOR UPDATE SKIP LOCKED`, heartbeat,
  reaper in the API, max attempts), `report_state` (last automatic prune). Expand-only, idempotent.
- New role `python -m pq_service report-worker` (KEDA ScaledJob `pq-report`, max 2): renders one report at nice 10
  with `streamscope.pq_reports.produce` (unmodified monolith code), heartbeats progress/phase, stops when the row is
  deleted, prunes after each report (oldest unpinned beyond `PQ_MAX_REPORTS`/`PQ_REPORTS_MAX_BYTES`).
- Live metadata from media-catalog (`PQ_CATALOG_URL`), thumbnails from media-inspector (`PQ_INSPECTOR_URL`).
- Image: Debian `libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core` + `weasyprint>=66,<80` (one layer),
  `XDG_CACHE_HOME=/tmp`. **Needs the re-baseline**: `streamscope.pq_report`, `streamscope.pq_reports` and
  `streamscope.reporting` are not in baseline `1eab3b9`; the image import check fails until BASELINE moves.

### also in 1.1.0: cycle 20 W4, planned 1.1.0 part 1; version and BASELINE are set by the main session
- Re-baseline ready for the cycle 20/21 monolith code: `RunAdapter.cache_dir` (signature cache passed to `pq.run`),
  new env `PQ_SIG_CACHE_DIR`; worker tests pass against the new `PqJobs._run`.
- Comparison sets: `POST /api/pq/jobs` accepts `batch_name`, `batch` (append) and per-side `meta` snapshots (validation
  runs in the unmodified `PqJobs.submit`; `_Submission._batch_name` looks the set up in PostgreSQL). New
  `PUT /api/pq/batches/{batch}` (rename, `jsonb_set` on every job of the set) and `DELETE /api/pq/batches/{batch}`.
  A worker's final save keeps the row's `batch_name`, so a rename during a run is not reverted.
- `GET /v1/in-use?path=` for media-catalog library deletes (queued or running jobs using the file).
- CSV file name from the snapshot titles when present (`streamscope.pq_jobs.csv_name`).
- Image build pinned with `constraints.txt` (legacy-core freeze, same as media-batch).

## 1.0.0
- First extraction (migration cycle 2) of the picture-quality comparison feature of the monolith
  (baseline `1eab3b9`, v0.14.0): `GET /api/pq/files`, `GET /api/pq/probe`, `GET|POST /api/pq/jobs`,
  `GET|DELETE /api/pq/jobs/{id}`, `GET /api/pq/jobs/{id}/csv`, same JSON shapes, status codes and error texts.
- Runs the **unmodified** `streamscope.pq_jobs.PqJobs` code (validation, ffprobe, run loop, kill logic, CSV)
  through thin adapters; the baseline package is installed into the image from `git archive 1eab3b9`.
- Job queue and state in PostgreSQL (database `pq`, table `jobs`, `FOR UPDATE SKIP LOCKED`); result files on an
  NFS volume. Workers are one Kubernetes Job per comparison (KEDA ScaledJob, max 1 at a time).
- Cancel = delete the row; the worker kills the comparison process group at its next heartbeat (2 s).
- Worker crashes are re-queued by the API reaper after 90 s without heartbeat, at most 3 attempts, then `failed`
  (the monolith retries without limit).
- Deliberate differences from the monolith: header `X-Served-By: pq-service`; a JSON body that is not an object
  returns 400 instead of dropping the connection; database outage returns 503 `{"error":"database unavailable"}`;
  `/healthz` and `/readyz` endpoints.
