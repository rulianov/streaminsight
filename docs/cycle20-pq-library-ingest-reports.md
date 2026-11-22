# Cycle 20: Picture Quality page, shared media library and metadata, file ingest, PQ reports

Status: design ready for the coder. Baseline: `54ce6cf` (streamscope 0.15.0, release 1.1). Parent plan: `docs/migration-plan.md` (sections 4, 9, Appendix A: `/api/pq/*` belongs to pq-service, `/api/files`, `/api/upload`, `/api/capture/meta|download`, `DELETE /api/capture`, `/v1/files*` and `/v1/uploads` belong to media-catalog). Related: `docs/cycle2-pq-service.md`, `docs/cycle3-media-batch.md`, `docs/cycle5-media-catalog.md`, `docs/ui-theme.md`.

**Boundary with cycle 21** (separate architect): PQ/Inspector alignment algorithm, frame decoding in the PQ graphs (side-by-side and split viewer) and Video Inspector speed belong to cycle 21. This cycle does not change `pq.align/track/refine`, `media.extract_frame` or the Inspector. Reports (section 7) take **frame thumbnails through an interface that cycle 21 provides** (section 7.6). Until it lands, the thumbnail option is shown as unavailable.

Facts were read on 2026-11-21 with read-only commands only (code in the worktree, `GET` requests and `ssh` read commands on the lab host, one screenshot of the live page):

| Fact | Evidence |
|---|---|
| Lab host: Rocky Linux 9.8, 20 cores, 31 GiB RAM. `/tsanalyser` is 98 GB with **25 GB free** (74% used). The service runs as user `streamscope` with `ProtectSystem=strict` and `ReadWritePaths=/tsanalyser/lib/streamscope /etc/streamscope` | `os-release`, `df`, `systemctl show streamscope` |
| No `nfs-utils`, `cifs-utils`, `rclone`, `fuse3`, `sshfs` or `pango` installed. Available: `nfs-utils`, `cifs-utils` (BaseOS), `pango 1.48.7` (AppStream), `python3-paramiko 2.12` (EPEL). No `python3-smbprotocol` RPM | `rpm -q`, `dnf list --available` |
| venv has `openpyxl 3.1.5`, `numpy 2.4.6`; no `paramiko`, SMB library or PDF renderer. FFmpeg on the lab supports the `sftp` and `ftp` input protocols (no SMB) | `pip list`, `ffmpeg -protocols` |
| Live PQ data: 47 listed files (21 uploads, 21 captures, 4 in `pq/outputs`, 1 in `pq/references`, a 1.5 GB ProRes HQ `.mov`); 2 completed jobs; no description on any PQ file. The page shows raw file names only, an "scp to this path" box at the top, and the form stacks vertically on a narrow window | `GET /api/pq/files`, `GET /api/pq/jobs`, browser |
| TS Analyzer metadata already exists: SQLite table `capture_meta(path PK, title, reference, description, source, created, updated)`, limits 120/64/2000 (`monitor.CAPTURE_META_LIMITS`), dialog `#meta-dialog` ("Name", "ID / ticket", "Description"). It is keyed by **resolved** absolute path. `PqJobs.files()` returns **unresolved** paths and no metadata | `store.py:85-89,480-510`, `monitor.py:80-99,2093-2099`, `pq_jobs.py:140-163` |
| TS upload: one raw `POST /api/upload`, TS extensions only, 50 GiB cap; PQ has **no upload at all** (files arrive by `scp`) | `app.py:660-697`, `app.js:3849-3893` |
| media-catalog 1.1.0 already implements **tus 1.0.0** at `/v1/uploads` (staging on NFS, PG lease, atomic rename, 128 MiB fsync windows, measured about 25 MiB/s per stream on the 1 Gb/s NFS link). The UI does not use it yet | `docs/cycle5-media-catalog.md` 2.6, `services/media-catalog/CHANGELOG.md` 1.0.2 |
| pq-service 1.0.0 and media-catalog 1.1.0 run the unmodified monolith code from a pinned baseline (`BASELINE` in `prepare-context.sh`, pq-service still `1eab3b9`). PQ code (`pq.py`, `pq_jobs.py`) is unchanged between `1eab3b9` and `54ce6cf` | `git diff --stat` |
| The platform already ships `csi-driver-nfs` (StorageClass `nfs`); SMB CSI is not installed | `deploy/platform/README-storage.md`, `site.env` |
| PQ progress is one number with fixed phase bands: reference fingerprints 0-0.25, output fingerprints 0.25-0.40, alignment 0.40-0.45, scoring 0.45-1.0 | `pq.py:541-555` |

## 0. Decisions at a glance

| # | Topic | Decision | Why |
|---|---|---|---|
| D1 | Metadata model | **Extend the existing `capture_meta` table** (same table, same path key) with `role`, `tags`, `settings`, `raw`, `origin`, `sha256`. One row per file, used by TS Analyzer, PQ, Inspector and reports | The TS Analyzer descriptions the user wants reused are already in this table. Every PQ root except `pq/` is also a TS root, so a file titled in TS Analyzer shows the same title in PQ with no copy and no sync. A second table would need a merge rule forever |
| D2 | Owner (containers) | **media-catalog** owns metadata and the unified library listing (`/api/library*`). pq-service never calls the catalog for listing; the UI joins by path | This is already the catalog's data (plan row 9). Keeping pq-service out of the listing path avoids a new synchronous dependency on the hot page load |
| D3 | Library listing | New `GET /api/library` over **all** roots (captures, uploads, `pq/references`, `pq/outputs`, `pq/inbox`, enabled in-place sources) with `kinds` flags (`ts`, `pq`). `/api/files` and `/api/pq/files` stay as they are (additive `meta` keys only in `/api/files`) | One listing for both pages, without breaking the parity contracts of cycles 2 and 5 |
| D4 | Large files | **Combination, in this order of preference for multi-GB/TB raw sources:** (1) **reference in place** from a read-only mounted share (kernel NFS/SMB mount on the monolith host; CSI NFS/SMB PV in Kubernetes); (2) **inbox drop folder** filled with `rsync --partial`/`scp`/SMB copy by the user; (3) **pull import** from SFTP, FTP/FTPS and SMB servers through app-managed **ingest sources** (enable/disable, browse, resumable, checksum); (4) **tus resumable browser upload** for files up to tens of GB | Copying a TB source is the cost to avoid: the lab disk has 25 GB free. Kernel mounts give page cache and random access, which FFmpeg needs twice per comparison (fingerprint pass, then scoring pass). An app-run FTP/SFTP/SMB **server** is rejected (section 6.1) |
| D5 | Ingest owner (containers) | New service **`media-ingest`** (sources, browse, transfers, checksum jobs). It writes into `si-media` through `.staging` + rename and registers metadata with the catalog over `PUT /v1/files/meta` | It holds remote credentials and needs open egress to customer file servers: isolating it keeps the catalog's NetworkPolicy and Secret surface unchanged. Transfers are long and bandwidth-bound and scale differently from the catalog API |
| D6 | Mounting from the app | **The app never mounts.** In the monolith, mounts are made by the administrator (`/etc/fstab` or autofs, read-only) and registered as a `folder` source. In Kubernetes, mounts are PVs from `csi-driver-nfs` (present) or `csi-driver-smb` (optional platform add-on) | `mount(2)` needs `CAP_SYS_ADMIN`; the service runs unprivileged under `ProtectSystem=strict`, and a privileged pod would break the platform's PSA and portability rules |
| D7 | Userspace clients | SFTP: `paramiko`; FTP/FTPS: stdlib `ftplib` (`FTP_TLS`, `REST` resume); SMB 2/3: `smbprotocol` (pure Python). NFS: **no userspace client** (mount only). All are optional extras; a missing library disables only that source type | All are pip-installable wheels; `ftplib` needs nothing. A userspace NFS client would mean a C library (libnfs) that is not in the Rocky 9 repos we checked |
| D8 | Comparison sets | `POST /api/pq/jobs` gains optional `batch_name` and `batch` (append to a set); every job of one submit shares `batch` = id of the first job. The UI groups jobs by set | "Several encodes against one reference" becomes a first-class object without a new table or a new service |
| D9 | Metadata in job history | The UI sends a **metadata snapshot** per side in the submit body (`reference.meta`, `output.meta`). Lists, graphs and reports prefer **live** metadata and fall back to the snapshot (file renamed or deleted) | No cross-service call in `submit`. History stays readable after a file is gone |
| D10 | Job progress | Phase, ETA, speed and queue position are **derived in the UI** from the existing `progress`, `started` and `created` fields and the fixed phase bands | Zero backend change and no contract change; cycle 21 does not touch `run()` progress bands (if it does, it must keep or publish them) |
| D11 | Reports | Server-side generator `streamscope/pq_report.py` (pure functions) + queue `streamscope/pq_reports.py`. Formats: **HTML** (self-contained, inline SVG charts), **CSV** (zip), **XLSX** (openpyxl, already a dependency), **PDF** (WeasyPrint, optional). Saved templates. Containers: runs **inside pq-service** as a second job kind with its own small KEDA ScaledJob | Reuses the monolith-code-in-service pattern. HTML/CSV/XLSX need no new dependency. PDF without a browser engine needs Pango (available in AppStream; in the image from Debian) |
| D12 | Upload transport in the UI | The UI moves to **tus** for every upload (TS Analyzer and PQ). The monolith gets a tus endpoint at the **same path** `/v1/uploads` with the same semantics; the legacy `POST /api/upload` stays for API clients | Resume after a network drop, browser refresh or pod restart; one client code path in both runtimes |

## 1. Picture Quality page review (request 3)

### 1.1 What is wrong today

| Area | Finding (live page and `index.html:915-1064`, `app.js:6312-6652`) | Effect |
|---|---|---|
| Layout | The top band "Where to put files" is a paragraph about `scp` to a server path; it pushes the actual task below the fold and is wrong in the container runtime (paths are pod paths) | First screen explains a workaround, not the task |
| Workflow | Reference `<select>` and an output checklist list **all 47 files** (captures, uploads, PQ folders) by raw file name, sorted by mtime. Nothing says which file is a master and which is an encode | User must remember names like `xgress_capture_233_31_1_11_50000.ts` |
| Clarity | Job table and graph legend show file names only; the tooltip cuts the name at 32 characters (`app.js:6644`). The results title is "Reference: <file name>" | Graphs of 4 encodes with similar names are unreadable |
| Several encodes | A submit creates N independent jobs; the table is flat, newest first. Overlay is a manual checkbox per row, and "View" re-selects jobs with the same reference path and model (`app.js:6470`) which mixes unrelated runs of the same master | No notion of "this set of encodes", no ranking, no rate-quality view, no deltas |
| Empty states | No files: empty select and empty box. No jobs: an empty table with headers. Failed probe: text in a small grey line | Nothing tells the user what to do next |
| Progress | A bar and a percentage. No phase, no ETA, no queue position (one job runs at a time, up to 40 wait) | "28%" for 40 minutes looks stuck (scoring starts at 45%) |
| Errors | Failed jobs show `failed: <text>` inline, truncated by table width | Hard to read long FFmpeg messages |
| Settings | Model, duration, offset and "extended" sit in a third column that wraps below the outputs on narrow screens; the start button is at the bottom of the third column | On the lab screenshot the submit button is two screens down |
| Actions missing | No upload, no delete of PQ files, no edit of names, no re-run, no report | Users fall back to `ssh` |

### 1.2 New page structure (`#quality`)

```
Picture quality                                   [Add files v] [Sources] [Reports]
+-- Library ------------------------------------------------------------------+
| search [........]  Role [All v]  Tags [master] [ladder-2026-11] x  Location v |
| [] Name / file                      Role       Tags        Size  Added  ...  |
| [] Master ProRes HQ 1080i           reference  master      1.5G  10/31  (e) |
|    ION-master-1080i-prores-hq.mov . PQ references . "Studio master, 60 s"    |
| [] Ladder 1080i 8 Mb/s x264 medium  encode     ladder      50M   10/31  (e) |
| ...                                                                          |
| Selected: 1 reference, 3 encodes  [Set as reference] [Add as encodes] [Edit] |
+-----------------------------------------------------------------------------+
+-- New comparison (3 steps, collapsible when not in use) --------------------+
| 1 Reference  [Master ProRes HQ 1080i v]  ProRes HQ 1920x1080i 29.97 10-bit  |
| 2 Encodes    3 chosen (chips with display names; per-encode stream/scan in   |
|              an expandable "advanced" row)        [+ add from library]       |
| 3 Settings   Set name [Ladder test 2026-11-21]  Model [HD TV v]  Max 600 s   |
|              [ ] VMAF NEG + MS-SSIM (about 5x longer)  > Manual offset       |
|              Estimate: 3 comparisons, about 25 min after 1 queued job        |
|                                                     [Start 3 comparisons]   |
+-----------------------------------------------------------------------------+
+-- Comparison sets ----------------------------------------------------------+
| v Ladder test 2026-11-21 . ref Master ProRes HQ . HD TV . 2/3 done          |
|     Ladder 1080i 8M x264   complete  VMAF 94.1  -  p5 89.0 ... 8.0 Mb/s    |
|     Ladder 720p 4M x264    scoring 63% . about 6 min left . 41 fps          |
|     Ladder 270p 400k       queued (#2)                                       |
|   [View results] [Report] [Re-run] [Add encodes] [Delete set]               |
| > xgress 233 vs 235 (single comparison) ...                                 |
+-----------------------------------------------------------------------------+
+-- Results: Ladder test 2026-11-21 ------------------------------------------+
| [Per picture] [Rate-quality] [Distribution]          metric [VMAF|PSNR|...] |
| chart; legend = display names (file name in tooltip)                         |
| Summary table: name, role/tags, bitrate, VMAF mean/harm/1%/5%/min, delta to |
| best, PSNR, SSIM, MS-SSIM, offset, sync events                               |
| > Details per encode: description, encoder settings, alignment, warnings    |
+-----------------------------------------------------------------------------+
+-- Reports (list of generated reports, download links) ---------------------+
```

Rules:

* **Library first.** The library table replaces "Where to put files". Its empty state (no file in any PQ-eligible root) is a card with three actions: "Upload files" (tus), "Import from a source" (section 6), and "Copy files to the inbox" (shows the inbox path for the runtime: host path in the monolith, NFS export path in Kubernetes, from `GET /api/library` `roots[].hint`).
* **Display name everywhere:** `title` if set, else the file stem. The file name is a second, smaller line in tables and the tooltip text in legends. A shared helper `mediaName(file)` is used by PQ, TS Analyzer selects (`loadFiles`), Inspector names and reports.
* **Roles drive the form:** the reference select lists `reference` files first, then everything else under "Other files"; the encode picker defaults to role `encode`/`capture` and offers a one-click "same tags as the reference" filter.
* **Comparison sets:** grouped rows, one expandable header per `batch`. Within a set, rows sort by VMAF mean (descending) once complete; the best row is marked, others show delta. Jobs without `batch` (history) are each their own set titled "<output> vs <reference>".
* **Progress:** phase from `progress` (`< .25` "Reading reference", `< .40` "Reading encode", `< .45` "Aligning", else "Scoring"), ETA = `(now - started) / progress * (1 - progress)` shown only after 2 minutes and progress > 0.05, queue position from `created` order of queued jobs, aggregate bar on the set header. Polling stays at 2 s while anything is queued or running.
* **Failed rows:** a "failed" chip; the full error opens in a `<details>` below the row with a "Re-run" button.
* **Rate-quality tab:** x = bitrate (file size x 8 / output duration from the result; for TS captures the TS mux rate), y = selected metric mean; one point per encode, points of the same tag joined by a line. This is the standard way to compare a ladder.
* **Distribution tab:** cumulative distribution of the per-picture metric per encode (shows the tail that the mean hides).
* **Mobile (< 768 px):** sections stack; library rows collapse to two lines; step 3 settings sit above the start button; tables keep `.table-wrap` horizontal scroll. The start button is sticky at the bottom of the "New comparison" card.
* **Theme:** only existing tokens from `docs/ui-theme.md`; new chips (`.chip-role-reference`, `.chip-role-encode`, `.chip-role-capture`) use the existing accent/ok/muted tokens; checked by `tests/ui-theme/contrast.py`.

## 2. Shared media metadata model (request 3.1)

### 2.1 Fields

Stored in `capture_meta` (SQLite in the monolith, PostgreSQL database `catalog` in containers). Existing columns keep their meaning and limits.

| Field | Column | Type, limit | Meaning, UI label |
|---|---|---|---|
| Display name | `title` (existing) | text <= 120 | "Name" |
| ID / ticket | `reference` (existing) | text <= 64 | "ID / ticket" (label unchanged; it is not the PQ reference) |
| Description | `description` (existing) | text <= 2000, newlines kept | "Description" |
| Origin text | `source` (existing) | text <= 8192 | "Uploaded file", "Live recording of input X", new "Imported from <source> (<remote path>)" |
| Role | `role` (new) | `''`, `reference`, `encode`, `capture`, `other` | "Role". Empty means "use the default of the location" (below) |
| Tags | `tags` (new) | JSON array, <= 16 tags, each 1-32 chars of `[A-Za-z0-9 _.:/+-]`, case-insensitive unique | "Tags" (chips). Used to group ladders and campaigns |
| Encoder settings | `settings` (new) | JSON array of `[key, value]` pairs, <= 24 pairs, key <= 32, value <= 200 | "Encoder settings". UI suggests keys `encoder`, `version`, `codec`, `profile`, `preset`, `rate control`, `bitrate`, `GOP`, `resolution`, `notes`; free keys allowed. Order kept |
| Raw format | `raw` (new) | JSON object `{width,height,pix_fmt,fps,scan}` or `{}` | Only for header-less `.yuv` files (work stream W8, optional) |
| Origin | `origin` (new) | JSON object `{kind: upload\|ingest\|capture\|inbox\|inplace, source_id?, remote_path?, imported_at?}` | Machine-readable origin; shown in details |
| Checksum | `sha256` (new) + `sha256_size`, `sha256_mtime` | hex text; bigint; double | Valid only while size and mtime match; shown as "verified" |

**Effective role** (computed, never stored): stored `role` if not empty, else by root: `pq/references` -> `reference`, `pq/outputs` -> `encode`, `captures` -> `capture`, in-place source -> its `default_role`, else `''`. The listing returns `meta.effective_role`.

**Validation** lives in one function `clean_media_meta(data, partial=True)` in `monitor.py`, next to `clean_capture_meta` (which stays byte-identical, because media-catalog pins it by sha256 in `tests/test_identity.py`). Control characters are dropped as in `clean_capture_meta`.

### 2.2 Storage and migration

* **Monolith (`store.py`)**: in `Store.__init__`, after the `CREATE TABLE` block, add the new columns with `ALTER TABLE capture_meta ADD COLUMN ...` when missing (same pattern as `NETWORK_COLUMNS` for `metrics`). Defaults: `role ''`, `tags '[]'`, `settings '[]'`, `raw '{}'`, `origin '{}'`, `sha256 ''`, `sha256_size 0`, `sha256_mtime 0`. New methods: `media_meta(path)`, `update_media_meta(path, fields: dict) -> dict` (partial update: `INSERT ... ON CONFLICT(path) DO UPDATE SET <only the given columns>, updated=excluded.updated`), `bulk_media_meta(paths, set_fields, tags_add, tags_remove)`. `set_capture_meta` is unchanged: it updates only `title`, `reference`, `description`, `source`, so the old endpoint can never clear the new fields.
* **Containers (media-catalog)**: schema version 2 migration (`ALTER TABLE capture_meta ADD COLUMN ...`, same defaults; `tags` and `settings` as `jsonb`). Runs in the existing `migrate` Job. Rollback to 1.1.0 is safe: 1.1.0 ignores unknown columns (its SQL names its columns).
* **Bridge with legacy-core** (importer and write-through, `docs/cycle5-media-catalog.md` 2.4): when legacy-core is >= 0.16.0, its `/api/files` `meta` contains the new keys; the importer upserts them too (same "newer `updated` wins" rule); the write-through calls `PUT /api/library/meta` with all fields instead of `POST /api/capture/meta`. With an older legacy-core (no new keys in `meta`) the catalog keeps today's behaviour. Feature detection: presence of `role` in any `meta` object, cached per importer run.
* **Existing files**: no data copy. The 47 lab files get effective roles from their folder. Existing TS Analyzer titles appear on the PQ page immediately (same key). **Path key fix**: the library resolves every path (`Path.resolve()`) before the lookup, because `PqJobs.files()` returns unresolved paths; jobs keep the path they were submitted with.
* **Orphans**: rows of files deleted outside the app stay (as today) and are harmless; "Clean database" is not extended in this cycle.

### 2.3 API (identical in both runtimes)

| Method + path | Owner (containers) | Request / response | Notes |
|---|---|---|---|
| `GET /api/library?kind=all\|ts\|pq&q=&role=&tag=&root=&limit=` | media-catalog | `{"roots":[{id,label,path,kind:"local"\|"inbox"\|"inplace",writable,upload_targets:[...],hint}], "files":[{path,name,size,mtime,root,root_label,relative,kinds:{ts,pq},meta:{...all fields, effective_role},deletable,pcap_available,in_place}], "facets":{"tags":[[tag,count]],"roles":{...}}, "truncated":bool}` | `kind=ts` uses `MonitorManager.MEDIA_EXTENSIONS`, `kind=pq` uses `pq_jobs.VIDEO_EXTENSIONS` (plus `.yuv` when W8 ships). Newest first, limit default 3000. Excludes the cache dir and `.staging` |
| `GET /api/library/meta?path=` | media-catalog | full row or `null` | |
| `PUT /api/library/meta` | media-catalog | body `{path, title?, reference?, description?, role?, tags?, settings?, raw?}`; only present keys change; returns the full row | 400 texts: `role must be one of: reference, encode, capture, other`, `at most 16 tags`, `tag "<t>" is not allowed`, `at most 24 encoder settings`, plus the existing length errors |
| `POST /api/library/meta/bulk` | media-catalog | `{paths:[<=500], role?, tags_add?, tags_remove?}` -> `{"updated":n}` | Library multi-select |
| `DELETE /api/library/file` | media-catalog | `{path}` -> `{"deleted":true,"path","bytes"}` | Allowed in `uploads/`, `pq/references`, `pq/outputs`, `pq/inbox`, imported files; never in in-place sources; captures keep `DELETE /api/capture`. Asks in-use checkers: pq-service gets `GET /v1/in-use?path=` (queued or running job uses the path: `wait for the picture-quality comparison that uses this file`). Monolith checks `PqJobs.jobs` directly |
| `GET /api/files` | media-catalog | unchanged shape; `meta` objects gain the new keys | Additive. Parity test of cycle 5 must be re-baselined against legacy-core 0.16.0 |
| `POST /api/capture/meta` | media-catalog | unchanged | Never touches new columns |
| `PUT /v1/files/meta` (internal) | media-catalog | accepts the new fields too (additive) | Used by probes and media-ingest |

Backward compatibility rules: only additive fields; unknown request keys are ignored by `/api/capture/meta` (as today) and rejected with 400 by `/api/library/meta` (strict, new endpoint); a new UI against an old server falls back when `GET /api/library` answers 404: PQ uses `/api/pq/files`, editing extended fields is hidden (rolling update order in section 9 makes this short-lived).

### 2.4 Where metadata appears

| Place | Change |
|---|---|
| TS Analyzer file select (`loadFiles`, `app.js:2384`) | Option text via `mediaName`; role chip text in brackets for PQ roles |
| TS Analyzer report head (`#edit-meta`, `app.js:2927`) and Inspector (`app.js:4304`) | Same dialog, now with the extra fields in a collapsed "More details" group |
| Meta dialog `#meta-dialog` (`index.html:~2080`), `openMetaDialog` (`app.js:3797`) | Adds Role select, Tags chip input, Encoder settings key/value rows, read-only origin and checksum line. `openMetaDialog({..., extended:true})` shows them; `editCaptureMeta` saves through `PUT /api/library/meta` when available, else the old endpoint |
| PQ library, comparison form, set headers, job rows, legend, tooltip, summary table, details | Display name + file name; role chip; tags; settings in details |
| Reports | Metadata section per file (section 7) |

## 3. Unified file library end to end (requests 3.1, 3.2 "E2E")

One library, two lenses: TS Analyzer shows `kind=ts` files, PQ shows `kind=pq` files, and `.ts` files appear in both. End-to-end flow after this cycle:

1. **Add**: record or trigger a capture (unchanged), upload with tus, import from a source, drop into the inbox, or enable an in-place share.
2. **Describe**: the metadata dialog opens right after an upload or import (prefilled from the source's defaults); captures get `role=capture` and a tag with the input name by default (trigger and record dialogs pass it, see W2).
3. **Analyze transport**: from the library row or TS Analyzer as today.
4. **Compare pictures**: new action **"Compare picture quality"** in the TS Analyzer toolbar (`#analysis .toolbar-actions`) and in the TS report head opens `#quality` with that file preselected as encode (or as reference if its effective role is `reference`). In the PQ set view, `.ts` rows get **"Transport analysis"** which runs `analyzePath(path)` or opens the newest analysis of that path (`/api/analyses` filtered by `path`).
5. **Correlate** (optional, W7b, gated on a feasibility check): show the TS Analyzer's TR 101 290 / continuity events of the same capture as markers on the PQ per-picture graph, so a VMAF drop can be matched to packet loss. This needs file-relative times in the analysis result; the coder checks `store.analysis()` output first and drops W7b if the times are not file-relative.
6. **Report**: from a set or a selection of jobs.

Note: "E2E design" in the request could not be matched to a specific document (the chat history file was not readable in this session). This section treats it as the end-to-end file workflow; a parallel "E2E audit" design may cover more.

## 4. Comparison sets and job changes (PQ backend)

`pq_jobs.PqJobs.submit` (monolith; reused unbound by pq-service after re-baselining):

* Optional `batch_name` (text <= 120, control characters dropped; default `""`) and optional `batch` (an existing batch id: the new jobs are appended to that set; 400 `comparison set not found` if no job has it).
* Each side may carry `meta`: `{title, role, tags, settings}` cleaned by a size-capped copy of `clean_media_meta` (<= 4 KiB per side, otherwise 400 `metadata snapshot too large`). Stored as `job.reference.meta` and `job.output.meta`.
* Every created job gets `batch` = id of the first job created by this call (or the given `batch`) and `batch_name`.
* New `PUT /api/pq/batches/{batch}` `{name}` renames a set (updates every job doc of the batch; monolith rewrites `*.meta.json`; pq-service `UPDATE jobs SET doc = jsonb_set(...) WHERE doc->>'batch' = ...`).
* `DELETE /api/pq/batches/{batch}` deletes all its jobs (running one is cancelled, same code as `delete`).
* `GET /v1/in-use?path=` (pq-service; the monolith calls the same check in-process) for library deletes.
* `GET /api/pq/jobs` returns the new fields; no other shape change. CSV file name uses the snapshot titles when present: `vmaf-<output title or stem>-vs-<reference title or stem>.csv` (slugified).

Compatibility: old jobs have no `batch`; the UI treats each as its own set. Old clients never send the new keys. The pq-service job id format and queue are unchanged.

## 5. Uploads in the browser: tus in both runtimes (request 3.2)

* **Monolith**: new module `streamscope/uploads.py` implementing tus 1.0.0 core + creation + expiration + termination at **`/v1/uploads`**, following `services/media-catalog/src/media_catalog/tus.py` semantics (offset = `fstat` of the part file, `Upload-Metadata` keys, 409 on offset mismatch, finalize = rename). State in SQLite table `uploads` (same columns as the catalog's, without the lease: one process). Staging directory `settings["staging_dir"]` default `<capture_dir>/../.staging`; it must be on the same filesystem as the targets (checked at start with `st_dev`; if not, finalize copies and then unlinks, and logs a warning). Janitor thread removes expired parts every 10 minutes.
* **New `Upload-Metadata` keys** (both runtimes; media-catalog 1.2.0): `target` = `uploads` (default, legacy rules: TS extensions, overwrite, analyze) or `pq-references` / `pq-outputs` / `pq-inbox` (PQ video extensions, **refuse on name collision** with 409 `a file named <name> already exists in <label>`), plus `role`, `tags` (base64 JSON), `settings` (base64 JSON). `analyze` is honoured only for TS files.
* **Limits**: `Tus-Max-Size` = `max_upload_bytes` (50 GiB, unchanged) for `uploads`, `max_pq_upload_bytes` (default 2 TiB) for PQ targets. At creation and every 1 GiB written: free space of the target filesystem must stay above `length - offset + MIN_FREE_BYTES` (2 GiB, existing constant) and the target's `quota_bytes` (new optional setting per target) must not be exceeded; otherwise 507 `not enough free space on <label> (<free> free, <needed> needed)`.
* **UI client** (`app.js`, new section `/* uploads */` with `tusUpload(file, meta, target)`): about 150 lines, no external library (the web-ui image serves static files only). PATCH chunks of 64 MiB, one file at a time, at most 2 files in parallel. Resume key in `localStorage` `si.tus.<name>.<size>.<lastModified>` -> upload URL (wrapped in try/catch per `docs/ui-theme.md` storage rule); re-selecting the same file after a refresh resumes. Progress panel `#upload-queue` (new, shared by both pages) shows rate, ETA, pause/resume/cancel. `uploadCapture` (`app.js:3849`) becomes a wrapper around `tusUpload(f, meta, 'uploads')`; on 404 from `OPTIONS /v1/uploads` it falls back to the old single request (old server).
* Measured ceiling in the cluster: about 25 MiB/s per stream to NFS (cycle 5), so tus is right for tens of GB, not for TB.

## 6. Remote file sources (request 3.2)

### 6.1 Options evaluated

| Option | Verdict | Reason |
|---|---|---|
| App acts as **server** (embedded FTP/SFTP/SMB server or a drop share served by the app) | **Rejected** | Opens listening ports and an authentication surface in an app that has no user authentication; needs privileged ports or extra Services/LoadBalancers per cloud; duplicates what the host (sshd) or the NAS already does better. The **inbox folder** gives the same user experience without a server in the app |
| App **mounts** NFS/SMB itself | **Rejected** | Needs root/`CAP_SYS_ADMIN` (monolith runs unprivileged with `ProtectSystem=strict`; pods would need `privileged`) |
| Admin-mounted share + **folder source, in place** | **Recommended for large/raw sources** | Zero copy; kernel page cache; FFmpeg random access; read-only mount protects masters. Monolith: `/etc/fstab` or autofs, `ro`. Kubernetes: static PV with `csi-driver-nfs` (already installed) or `csi-driver-smb` (optional add-on), `readOnly: true` |
| Inbox drop folder | **Recommended** | Users copy with `rsync --partial --append-verify` (resumable, checksummed), `scp`, or an SMB/NFS share of the same folder on the NAS. The app lists it as root "Inbox", ignores hidden and `*.part` files and files modified less than 60 s ago, and offers "Move to references/outputs" with metadata |
| Userspace **pull import** (SFTP, FTP/FTPS, SMB) | **Recommended for servers you cannot mount** | Works unprivileged and at runtime from the UI; resumable by offset; credentials stay in the app; enable/disable per source |
| FFmpeg reading `sftp://`/`ftp://` directly (in place over the network) | **Rejected** | A comparison decodes each file twice and the Inspector seeks randomly; no SMB protocol in our FFmpeg builds; credentials would be on FFmpeg command lines |
| rclone / FUSE mounts in a pod | **Rejected** | Needs `/dev/fuse` and `SYS_ADMIN` (privileged), not portable across managed clouds |

### 6.2 Source model

| Field | Types | Notes |
|---|---|---|
| `id`, `name` | all | id `[a-z0-9-]{1,40}`, name <= 80 |
| `type` | `sftp`, `ftp`, `ftps`, `smb`, `folder` | `ftps` = explicit TLS (`FTP_TLS`), passive mode always |
| `enabled` | all | Disabled: hidden from browse/import, in-place root removed from the library and from PQ/TS roots; running transfers are paused; submitting a job with a file under it fails with `source <name> is disabled` |
| `host`, `port` | network types | Port defaults 22/21/21/445 |
| `share` | smb | Share name |
| `base_path` | all | Everything is confined below it |
| `username`, `domain` | network types | |
| `password`, `private_key` | network types | **Write-only secrets** (section 6.5) |
| `host_key` | sftp | **Required pinned** `SHA256:` fingerprint. "Test connection" shows the server's fingerprint and the user accepts it explicitly |
| `tls_verify`, `ca_pem` | ftps | Verify by default; custom CA as in the email design |
| `smb_encrypt` | smb | default true (SMB 3 encryption) |
| `mode` | folder: `in_place` or `import`; network types: `import` | |
| `path` | folder | Monolith: must be below an allow-listed prefix in `config.json` `ingest_folder_prefixes` (default `["/mnt", "/media", "/srv"]`). Containers: one of the mounts declared in Helm values (`remoteMedia`) |
| `default_target`, `default_role`, `default_tags` | all | Prefill for imports |
| `include` | all | glob list, default the PQ video extensions plus `.yuv` |
| `max_parallel` (1-4), `bandwidth_mbps` (0 = off) | network types | Per-source limits |
| `watch` | all | `{enabled, interval_s >= 60, auto_import}`: files whose size did not change across two polls are imported (or listed, in place) automatically |

### 6.3 Transfers

* `POST /api/ingest/transfers {source_id, items:[{path, meta?}], target, verify:"sha256"|"size"}` creates one transfer per file (<= 200 per call).
* A transfer writes to `.staging/ingest-<id>.part`; resume = reopen remote at `offset = part size` (SFTP `seek`; FTP `REST`; SMB read at offset). Retries 5 times with backoff 10 s to 10 min, then `failed` with a retry button.
* Integrity: SHA-256 computed while streaming (on resume the part is re-hashed first). If the remote has a sidecar `<name>.sha256` or `<name>.md5`, it is compared; otherwise size and remote mtime are compared before and after the copy. The hash is stored in `capture_meta.sha256`.
* Finalize: `os.replace` into the target folder (name collision -> 409 as for tus PQ targets, the transfer waits in `conflict` for "Rename" or "Skip"), then metadata upsert with `origin={kind:"ingest", source_id, remote_path, imported_at}` and `source="Imported from <name> (<remote path>)"`.
* Disk: same free-space and quota checks as tus, before start and every 1 GiB; a transfer pauses (`waiting for space`) instead of failing.
* Checksum of in-place or uploaded files: `POST /api/ingest/checksum {path}` queues a hash job (low I/O priority: `ionice -c3` in the monolith thread, the worker's own pod in containers).

### 6.4 Security

| Threat | Control |
|---|---|
| SSRF (the app connects to arbitrary hosts) | Host resolved once, the connection goes to the resolved IP (no DNS rebinding). Always denied: loopback, link-local (incl. `169.254.169.254`), unspecified, multicast; in containers also the pod and Service CIDRs (`MEDIA_INGEST_DENY_CIDRS`). Allowed set `ingest_allowed_networks` (config file / Helm value, **not** editable via API), default the RFC 1918 and ULA ranges. Guidance: [OWASP SSRF Prevention Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html) [single source] |
| Path traversal (remote) | Remote paths normalized with `posixpath.normpath` (SMB with `\\` converted) and must stay under `base_path`; `..`, NUL and absolute escapes rejected; symlinks on SFTP are listed but not followed outside `base_path` (`lstat` + `realpath` check) |
| Path traversal (local) | Target name = `Path(name).name`, no leading `.`, allowed extension, <= 200 bytes UTF-8; target folder chosen from a fixed list; in-place roots are added to `media_roots`/`PqJobs.roots` only as resolved directories under the allow-listed prefixes |
| Writing to masters | In-place mounts are read-only (`ro` mount option; CSI `readOnly: true`); the library never offers delete or rename there |
| Credential leak | Secrets never returned by the API (`password_set: true` only), never logged; errors scrubbed as in `notify.safe_error`; SFTP host key pinned; FTPS verifies certificates; plain FTP shows a warning badge "credentials sent in clear text" |
| Resource exhaustion | Per-source `max_parallel`, global `ingest_max_parallel` (default 2), bandwidth limit, free-space reserve, quotas, at most 200 queued transfers |
| No user authentication in the app | Unchanged risk (the whole UI is unauthenticated). The global switch `ingest_enabled` in `config.json` / Helm value (default **true** on the lab, see question Q3) disables the feature entirely |

### 6.5 Credentials

* **Monolith**: `ingest.json` next to `notifications.json` in the data dir, mode 0600, owned by `streamscope`. Same "leave blank to keep" rule and `SECRET_FIELDS` pattern as `notify.py` (`password`, `private_key`).
* **Containers**: PostgreSQL table `ingest.sources` holds everything except secrets plus a fingerprint; Kubernetes Secret `si-ingest-sources` holds keys `<sid>.password` and `<sid>.private_key`, updated by media-ingest with the CAS pattern of `notification-service` (`WebhookSecrets.update`), RBAC get/update/patch on that one Secret name.

### 6.6 API (both runtimes)

`GET|POST /api/ingest/sources`, `GET|PUT|DELETE /api/ingest/sources/{id}`, `POST /api/ingest/sources/{id}/enable|disable`, `POST /api/ingest/sources/{id}/test` (returns latency, server banner, SFTP fingerprint, free/total if known), `GET /api/ingest/sources/{id}/browse?path=&cursor=` (<= 500 entries per page: name, type, size, mtime, importable), `GET|POST /api/ingest/transfers`, `GET|DELETE /api/ingest/transfers/{id}`, `POST /api/ingest/transfers/{id}/retry|pause|resume|rename`, `POST /api/ingest/checksum`, `GET /api/ingest/capabilities` (which source types are available: library present, feature enabled). Container owner: media-ingest (HTTPRoute `PathPrefix /api/ingest`).

### 6.7 Container design: `media-ingest` 1.0.0

* Image: Python 3.12 slim + `paramiko`, `smbprotocol`, `psycopg[binary]`; no media tools; uid 10001, read-only root filesystem.
* Deployment `media-ingest`, **1 replica by default, max 2**, each pod runs the API and a transfer worker that claims rows with `FOR UPDATE SKIP LOCKED` plus a lease/heartbeat (90 s takeover, like pq-service's reaper). A rolling update interrupts at most the current chunk; the next owner resumes from the part size. **No HPA or KEDA**: transfers are bounded by the network link (1 Gb/s management NIC to the NFS server on the reference cluster), and API load is tiny. Scaling signal for later: queued transfers > 0 for 10 min while the link is not saturated -> raise `replicas` (a KEDA `postgresql` ScaledObject can be added then; not worth it now).
* Volumes: `si-media` RW at `/var/lib/streamscope` (same paths as everyone, `.staging` on the same export, so finalize is a rename); `remoteMedia` mounts RO.
* Database `ingest` on the shared CNPG cluster (role `ingest`, Secret `media-ingest-db`), tables `sources`, `transfers`, `schema_version`.
* Calls: media-catalog `PUT /v1/files/meta` (metadata), `GET /v1/in-use` is not needed. NetworkPolicy: ingress from the gateway only; egress to DNS, PostgreSQL, media-catalog, and `0.0.0.0/0` except the deny CIDRs on TCP 21, 22, 445, 990 and a configurable FTP passive range (`endPort`).
* **In-place shares in Kubernetes** (W8b, optional): Helm values key `remoteMedia: [{name, claimName, readOnly: true}]` added to **media-catalog, pq-service (api and worker), media-inspector, media-batch, ts-analysis, media-ingest** with the same mount path `/var/lib/streamscope/remote/<name>`, plus env so each adds it to its roots. Enabling a new share is a Helm change (an admin action), the UI toggle only shows or hides it. PV examples for `nfs.csi.k8s.io` and `smb.csi.k8s.io` go in `deploy/media-ingest/examples/` ([csi-driver-nfs](https://github.com/kubernetes-csi/csi-driver-nfs), [csi-driver-smb](https://github.com/kubernetes-csi/csi-driver-smb); SMB static PVs carry `mountOptions` and a `nodeStageSecretRef` to a username/password Secret per the driver's examples [single source, check `deploy/example/pv-smb.yaml` at install time]). `csi-driver-smb` becomes an optional platform switch `INSTALL_SMB_CSI=false` in `deploy/platform/site.env` (main session, serial platform change).

### 6.8 Monolith design: `streamscope/ingest.py`

* Class `IngestManager(settings, store, roots)` with the source CRUD, `ingest.json` persistence, a transfer queue persisted as `cache/ingest/<id>.json` (like `pq-jobs`), up to `ingest_max_parallel` worker threads, clients behind one small interface `RemoteClient.list(path) / stat(path) / open(path, offset) -> reader / close()`; implementations `SftpClient` (paramiko), `FtpClient` (ftplib), `SmbClient` (smbprotocol `smbclient`), `FolderClient` (local).
* Optional dependencies as extras in `pyproject.toml`: `ingest = ["paramiko>=3.4,<4", "smbprotocol>=1.15,<2"]`, `reports-pdf = ["weasyprint>=62,<70"]`. Missing ones are reported by `/api/ingest/capabilities` and the UI greys out that type. ([paramiko](https://www.paramiko.org/), [smbprotocol on PyPI](https://pypi.org/project/smbprotocol/), [ftplib](https://docs.python.org/3/library/ftplib.html).)
* Roots: in-place folder sources are added to `MonitorManager.media_roots` and `PqJobs.roots` at runtime through one `LibraryRoots` object both consult (today both lists are fixed at start, `monitor.py:1701`, `app.py:779`).
* Inbox: `pq/inbox` is created at start next to `pq/references` and `pq/outputs` and becomes a PQ root labelled "PQ inbox".

## 7. PQ reports (request 3.5)

### 7.1 Template (JSON, `version: 1`)

```json
{"version": 1, "name": "Ladder summary", "paper": "letter|a4", "orientation": "portrait|landscape",
 "title": "{set name}", "metrics": ["vmaf", "vmaf_neg", "psnr_y", "psnr_cb", "psnr_cr", "ssim", "ms_ssim"],
 "sections": [
   {"type": "cover", "notes": true},
   {"type": "metadata", "fields": ["title", "description", "reference", "role", "tags", "settings", "origin", "sha256", "format"]},
   {"type": "summary_table", "stats": ["mean", "harmonic_mean", "p1", "p5", "min", "max"], "sort": "vmaf", "delta_to_best": true},
   {"type": "rate_quality", "metric": "vmaf"},
   {"type": "per_frame", "metric": "vmaf", "smoothing_s": 0, "one_chart_per_encode": false},
   {"type": "distribution", "metric": "vmaf"},
   {"type": "worst_segments", "metric": "vmaf", "count": 5, "window_s": 2.0, "thumbnails": true},
   {"type": "thresholds", "metric": "vmaf", "pass": 93, "warn": 85},
   {"type": "alignment", "warnings": true, "sync_events": true},
   {"type": "method"}
 ],
 "formats": ["html", "pdf", "xlsx", "csv"]}
```

Built-in, read-only templates: **Summary** (cover, metadata, summary table, rate-quality, thresholds), **Full technical** (all sections), **Data only** (formats `csv`, `xlsx`). Users save their own (name unique, <= 50 templates).

### 7.2 Generation

* `POST /api/pq/reports {template_id | template, job_ids:[1..48], title?, notes? (<= 4000)}` -> 202 report doc. Jobs must be `complete`; jobs of different references are allowed and grouped by reference in every section.
* Data model (`pq_report.build_model`): job docs + `result.json` + **live metadata** (monolith: `store.media_meta`; pq-service: `GET {PQ_CATALOG_URL}/v1/files/meta?path=`, 2 s timeout) with the job snapshot as fallback; bitrate from file size (library) or the result's output duration.
* Charts: pure-Python SVG (`pq_report.svg_line`, `svg_scatter`, `svg_cdf`), per-frame series reduced to <= 1500 points per series with min/max buckets so drops stay visible; colours from the UI chart palette, light print theme; the HTML also contains a `prefers-color-scheme: dark` block for screen reading.
* **Worst segments**: per encode, rolling mean of the metric over `window_s`; the `count` lowest non-overlapping windows; each row shows output and reference time range, mean, min and the picture with the min value.
* **HTML**: one self-contained file (inline CSS, SVG, base64 JPEG thumbnails), print CSS with page breaks per section. **PDF**: `weasyprint.HTML(string=html).write_pdf()` ([WeasyPrint docs](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html); needs Pango >= 1.44: Rocky 9 AppStream has 1.48.7). Without WeasyPrint, `formats` may not contain `pdf` (400 `PDF output is not available on this server; use HTML and the browser's Save as PDF`) and the UI shows that hint. **CSV**: `summary.csv` plus one per-frame CSV per job (same columns as `/api/pq/jobs/{id}/csv`), zipped when more than one file. **XLSX**: sheets `Summary`, `Metadata`, `Frames <n>` (one per job, <= 31-char sheet names), optional native line chart on `Summary` with `openpyxl.chart` ([openpyxl charts](https://openpyxl.readthedocs.io/en/stable/charts/introduction.html)).
* Queue: one report at a time per process, low priority (`os.nice(10)`); states `queued`, `running` (progress by section), `complete`, `failed`.
* Storage: monolith `<pq_dir>/reports/<id>/` (`report.json` with request, template copy, status; output files). Containers: `pq-service-results` PVC `reports/<id>/`. Kept until deleted; the list shows total size. Limit: 200 reports or `pq_reports_max_bytes` (default 5 GiB), oldest unpinned deleted first, with a warning in the list.

### 7.3 API (owner: pq-service; same paths in the monolith)

`GET /api/pq/reports/capabilities` (`{"formats":["html","csv","xlsx","pdf"?], "thumbnails": bool}`), `GET|POST /api/pq/report-templates`, `PUT|DELETE /api/pq/report-templates/{id}`, `GET|POST /api/pq/reports`, `GET|DELETE /api/pq/reports/{id}`, `GET /api/pq/reports/{id}/download?format=html|pdf|csv|xlsx` (`Content-Disposition: attachment`; `format=html&inline=1` for preview in a new tab), `POST /api/pq/reports/preview` (same body as create, HTML only, no thumbnails, <= 12 jobs, synchronous, 30 s budget). The existing `/api/pq` PathPrefix route already sends these to pq-service; no route change.

### 7.4 UI

* "Report" buttons on a set header and on a multi-selection of rows open the **report builder** dialog `#pq-report-dialog`: template select (+ "Save as template"), title, notes, checklist of jobs (prefilled), metric checkboxes, section checkboxes with their options, format checkboxes (PDF disabled with hint when unavailable), "Preview" (opens inline HTML in a new tab) and "Generate".
* Reports band `#pq-reports` (bottom of the page): table of reports with status/progress, created, jobs count, size, download buttons per format, delete.

### 7.5 Containers

pq-service 1.1.0 adds tables `report_templates`, `reports` (queue, same `FOR UPDATE SKIP LOCKED` + heartbeat + reaper pattern as `jobs`) and a second KEDA ScaledJob **`pq-report`** (`python -m pq_service report-worker`, max 2 concurrent, requests 500m CPU / 512Mi, limit 1.5Gi memory; the KEDA `postgresql` trigger counts queued reports). The worker reuses `streamscope.pq_report` unbound from the baseline. The image adds Debian `libpango-1.0-0 libpangoft2-1.0-0` and `weasyprint` (one extra layer). Scaling signal: queued reports. The API's report routes need no new resources.

### 7.6 Frame thumbnails (interface owned by cycle 21)

Reports call `thumbnail_pair(job_doc, result, output_picture: int, width: int = 480) -> (ref_jpeg: bytes, out_jpeg: bytes)`. Output picture numbers in `result.frames.output_frame` count **deinterlaced pictures** (field rate for interlaced inputs, `pq.py` `_filters`), which is not the numbering of `media.frame_index`/`extract_frame`; mapping them correctly is cycle 21's frame-decoding work. Until cycle 21 publishes this function (expected module `streamscope/pq_frames.py`), `capabilities.thumbnails` is `false`, the template option is shown disabled with "available after the PQ viewer update", and worst-segment rows have no images.

## 8. Work streams, file ownership, ordering

UI identifiers changed (for ordering with the parallel Admin, Health, PQ viewing/alignment (cycle 21), live-stream reports and E2E audit designs):

* `index.html`: whole `<section id="quality">` (lines ~915-1064) restructured; `#meta-dialog` (~2080-2105) extended; `#analysis .toolbar-actions` (~868-899) gets the "Compare picture quality" button and `accept` of `#upload-file` unchanged; new `#upload-queue` (inside `<main>`, after the views), new dialogs `#pq-report-dialog`, `#ingest-source-dialog`, `#ingest-browse-dialog`.
* `app.js`: PQ block `const PQ ...` through `window.addEventListener('resize', drawPqChart)` (~6312-6652) rewritten: `loadPq`, `renderPqFiles` -> `renderPqLibrary`, `pqProbe` (kept), `togglePqOutput`, `renderPqSelected`, `#pq-form` submit, `loadPqJobs`, `renderPqJobs` -> `renderPqSets`, `showPqResults`, `renderPqResults`, `drawPqChart` (legend/tooltip names; cycle 21 owns any frame viewer hooks on this chart: **cycle 21 must merge after W2 or rebase onto it**), new `drawPqRateQuality`, `drawPqCdf`, `pqReport*`, `ingest*`. Files block: `loadFiles` (~2384, option label), `openMetaDialog`, `editCaptureMeta`, `uploadCapture`, `#upload-file` handler (~3797-3893). New helpers `mediaName`, `tusUpload`. Line 48 `drawPqChart()` call kept.
* `styles.css`: `.pq-*` rules, new `.chip-role-*`, `.upload-queue`, `.lib-*`, report dialog; tokens only.

| Stream | Content | Files (exclusive) | Depends on |
|---|---|---|---|
| **W1 Metadata + library (monolith)** | `capture_meta` columns, `clean_media_meta`, `Store.media_meta/update_media_meta/bulk_media_meta`, `LibraryRoots`, `/api/library*`, `DELETE /api/library/file`, `pq/inbox` root | `src/streamscope/store.py`, `monitor.py` (new functions only), `app.py` (new routes), `tests/test_library.py` | - |
| **W1c media-catalog 1.2.0** | Re-baseline to the W1 commit; schema v2; `/api/library*` (reusing the monolith functions unbound, pinned in `test_identity.py`); importer/write-through carry new fields; tus `target`/`role`/`tags`/`settings` keys and quotas; `CAT_INUSE_URLS` += pq-service; HTTPRoute `PathPrefix /api/library` | `services/media-catalog/**`, `deploy/media-catalog/**`, `tests/cycle20/catalog-*` | W1 |
| **W2 UI** | Section 1 page, meta dialog, library, sets, progress, results tabs, TS Analyzer links, `mediaName` | `src/streamscope/static/{index.html,app.js,styles.css}` (sections above), `tests/ui-theme/` new shots | W1 API (can start against fixtures), W4 for sets |
| **W3 tus** | `uploads.py` in the monolith; UI `tusUpload`, `#upload-queue` | `src/streamscope/uploads.py`, `app.py` routes, `tests/test_uploads.py`; UI part merged into W2's files by the W2 coder (one owner per file) | W1 |
| **W4 PQ jobs (monolith + pq-service 1.1.0 part 1)** | `batch`, `batch_name`, `meta` snapshot, batch rename/delete, in-use check; pq-service re-baseline (+ `constraints.txt` pin as noted in plan cycle 2) | `src/streamscope/pq_jobs.py` (submit, new methods only), `app.py` routes, `tests/test_pq.py`; `services/pq-service/**` | - (parallel with W1) |
| **W5 Ingest** | `ingest.py`, `/api/ingest/*`; new service `services/media-ingest`, chart `deploy/media-ingest`, DB init, NetworkPolicy, examples | `src/streamscope/ingest.py`, `app.py` routes, `tests/test_ingest.py`; `services/media-ingest/**`, `deploy/media-ingest/**`, `tests/cycle20/ingest-*` | W1, W3 (staging/finalize helpers) |
| **W6 Reports** | `pq_report.py`, `pq_reports.py`, `/api/pq/report*`; pq-service report tables, worker, ScaledJob, image layer | `src/streamscope/pq_report.py`, `pq_reports.py`, `app.py` routes, `tests/test_pq_report.py` + goldens; `services/pq-service/**`, `deploy/pq-service/**` | W4 (same service; sequential with W4 in pq-service) |
| **W7 E2E links** | "Compare picture quality", "Transport analysis", W7b markers (gated) | UI files (by the W2 owner) | W2 |
| **W8 optional** | (a) header-less `.yuv` with `raw` metadata (probe and decoder input options in `pq_jobs.probe` and `pq._decoder` via `-f rawvideo -video_size -pix_fmt -framerate`; coordinate with cycle 21, which also edits `pq.py`); (b) `remoteMedia` in-place mounts in six charts | `pq.py`, `pq_jobs.py`; `deploy/*/values.yaml` + templates | W1, W5; cycle 21 merged |

`app.py` is touched by W1, W3, W4, W5, W6: each adds a **contiguous block of `elif` branches** in `do_GET`/`do_POST`/`do_PUT`/`do_DELETE` and one constructor line in `main`; merge order W1 -> W4 -> W3 -> W5 -> W6 resolves trivially. Shared docs (`docs/migration-plan.md` Appendix A rows for `/api/library*`, `/api/ingest*`; `deploy/README.md`; `deploy/platform/site.env` `INSTALL_SMB_CSI`) are edited by the main session only.

Recommended coding order: W1 + W4 in parallel -> W3 -> W2 (with W7) -> W1c -> W5 -> W6 -> W8. Deploy order in the cluster: media-catalog 1.2.0 -> pq-service 1.1.0 -> media-ingest 1.0.0 -> legacy-core 0.16.0 -> web-ui 1.3.0 (UI last, it feature-detects new endpoints).

### 8.1 Versions

| Component | From | To | Chart |
|---|---|---|---|
| streamscope (monolith) | 0.15.0 | **0.16.0** | - |
| legacy-core | 0.15.0 | **0.16.0** (`BASELINE` = cycle 20 merge) | 0.1.0 -> 0.1.1 (appVersion only; `pq/inbox` exists via the si-media directory init: add `pq/inbox` to `deploy/media-catalog/storage/si-media.yaml` init Job) |
| web-ui | 1.2.0 | **1.3.0** | 0.2.0 -> 0.2.1 (no new static files) |
| media-catalog | 1.1.0 | **1.2.0** | 0.1.0 -> 0.2.0 (route, env, `remoteMedia`) |
| pq-service | 1.0.0 | **1.1.0** | 0.1.0 -> 0.2.0 (report ScaledJob, TriggerAuthentication reuse, `PQ_CATALOG_URL`, `remoteMedia`) |
| media-ingest | - | **1.0.0** | new 0.1.0 |
| platform | - | optional `INSTALL_SMB_CSI=false` | main session |

## 9. Test plan

**Offline unit tests** (stdlib `unittest`, no network):

* `tests/test_library.py`: column migration on an old SQLite file (0.15.0 schema copy); `set_capture_meta` does not clear new fields; partial update semantics; validation errors (verbatim texts); effective role per root; resolved vs unresolved path join (symlinked root); listing kinds, filters, facets, truncation; delete rules and in-use refusal; inbox ignores hidden, `.part`, files younger than 60 s.
* `tests/test_pq.py` (extend): submit with `batch_name`, `batch` append, unknown batch, snapshot cap, rename/delete batch, CSV name from titles; old job docs without `batch` load.
* `tests/test_uploads.py`: tus create/HEAD/PATCH/DELETE, 409 offset, resume after a simulated crash, expiry, PQ target collision 409, free-space 507 (monkeypatched `shutil.disk_usage`), quota, extension rules per target, metadata keys.
* `tests/test_ingest.py`: path confinement (traversal cases incl. `..\\`, URL-encoded, NUL), SSRF deny list (loopback, `169.254.169.254`, IPv6-mapped IPv4, DNS answer changing between calls), secrets never in API output or logs, resume offset logic and hash re-computation, collision states, watch stability rule. Protocol clients tested against a `FolderClient`-backed fake plus an in-process paramiko `ServerInterface` SFTP stub (skipped when paramiko is absent).
* `tests/test_pq_report.py`: model building from fixture results (2 encodes, interlaced and progressive), worst-segment selection (non-overlap, edge windows), downsampling keeps the min, golden HTML (`tests/goldens/pq-report/*.html`, fixed clock and ids), CSV columns, XLSX sheets opened with openpyxl, PDF skipped without WeasyPrint, HTML escaping of hostile titles (`<img onerror>`, U+202E).
* Service tests: media-catalog parity re-baselined (new `meta` keys), `test_identity.py` pins for the new reused functions; pq-service store tests for batch updates and report queue; media-ingest unit tests mirror `test_ingest.py` with the PG store and Secret CAS.
* **UI screenshot tests** like `tests/ui-theme` (fixtures served by a stub server, both themes, desktop 1440 px and mobile 375 px): `pq-empty-{light,dark}`, `pq-library-{light,dark}`, `pq-new-comparison`, `pq-sets-running` (phase + ETA), `pq-results-{per-picture,rate-quality,distribution}`, `pq-report-dialog`, `meta-dialog-extended`, `ingest-sources`, `upload-queue`; `contrast.py` on new chip colours; `test_accessibility.py` extended (labels on new inputs, dialog focus).

**Lab verification** (only after the user approves deploying 0.16.0 to the lab host; the host is read-only for this design):

1. Existing TS Analyzer titles appear on the PQ library rows of the same files; edit in PQ, see it in TS Analyzer and the Inspector.
2. Upload a 5 GB `.mov` to "PQ references" with tus, kill the connection at 40%, reload the page, re-select the file: it resumes; the free-space guard refuses a file larger than free space minus 2 GiB.
3. Register an SFTP source (host key pinned) and an SMB source to a lab file server; browse; import a 10 GB file; interrupt by restarting the service; it resumes and the SHA-256 matches `sha256sum` on the server. Disable the source: it disappears from browse and its queued transfers pause.
4. Admin mounts a read-only NFS share and adds it as an in-place folder source; a comparison runs from it without copying (`df` unchanged).
5. Submit a set of 3 encodes against the ProRes master with names and tags; sets view, phases, ETA, ranking, rate-quality chart; rename and delete the set.
6. Generate Summary and Full technical reports in HTML, XLSX, CSV and (if installed) PDF; open in a browser and Excel; check names, descriptions and settings appear in tables, legends and metadata sections.
7. Container cluster (one cycle at a time per CLAUDE.md): same steps through the gateway; rolling update of media-ingest during an import (resumes), rollback of media-catalog to 1.1.0 (listing still works, extended fields kept in PG), pq-service rollback to 1.0.0 (old jobs and new jobs listed; batch fields ignored), KEDA `pq-report` scales 0 -> 1 -> 0.

## 10. Trade-offs

| Decision | Gain | Cost / risk |
|---|---|---|
| Extend `capture_meta` instead of a new `media` table with file ids | No sync between pages; existing titles reused; tiny migration | Path is the identity: moving a file outside the app loses its metadata (same as today) |
| UI-side metadata snapshot in jobs | No new synchronous dependency for pq-service | A client could send a snapshot that differs from the stored metadata; live metadata wins on display, so only history is affected |
| UI-derived progress phases | No backend change | Depends on fixed phase bands in `pq.run`; documented as a contract for cycle 21 |
| New `media-ingest` service vs extending media-catalog | Credentials and egress isolated; independent rollout | One more chart, DB and Secret to operate |
| No in-app mounts; admin mounts + CSI | Unprivileged, portable | Adding an in-place share needs an admin step (fstab or Helm values) |
| Userspace SFTP/SMB import | Runtime enable/disable from the UI | Throughput of pure-Python clients is lower than kernel mounts (not measured here; paramiko SFTP is commonly slower than OpenSSH); the lab test measures it and the UI recommends mounts for TB files |
| Reports inside pq-service | Reuses PQ data ownership and job pattern | If the parallel live-stream-reports design proposes a generic report service, the renderer (pure functions) moves there with the same API |
| WeasyPrint for PDF | Server-side, no headless browser | Adds Pango; layout fidelity is good for print CSS but not identical to Chrome |

## 11. Questions for the user (recommended default in brackets)

1. **Optional packages on the lab host** when 0.16.0 is deployed: `paramiko` + `smbprotocol` (SFTP/SMB import) and `weasyprint` + the `pango` RPM (server-side PDF). [Yes for both; without them FTP, folder, tus, HTML, CSV and XLSX still work.]
2. **Where do the large raw masters live today**, and can the lab host and the k3s node mount that share read-only (NFS or SMB)? [Use a read-only NFS mount of the existing lab NAS export as an in-place source.]
3. **Who may manage remote sources** given the UI has no login? [Enabled by default, private networks only (`ingest_allowed_networks` = RFC 1918/ULA), secrets write-only; the config switch can turn the feature off.]
4. **Support header-less `.yuv` files** (needs width, height, pixel format and frame rate per file; touches `pq.py`, after cycle 21)? [Yes, as optional W8a; recommend Y4M/MOV/MXF meanwhile.]
5. **Name collision in PQ folders** on upload or import. [Refuse and ask the user to rename; never overwrite a master.]
6. **Report paper size default.** [US Letter, since production runs in America/New_York; A4 selectable per template.]
