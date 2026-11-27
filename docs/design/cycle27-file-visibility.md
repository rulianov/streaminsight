# Cycle 27: file visibility across functions (design)

Status: design only (architect, 2026-11-24). No code, cluster or lab change was made. Evidence is `file:line` in this
worktree (branch main, src = monolith 0.18.0 = image baseline `59a07b5`; `git log 59a07b5..HEAD -- src` is empty) plus
read-only GETs on the lab monolith and the cluster UI.

User report: "When I upload files for PQ analysis, those files cannot be seen under the TS Analyzer. Is that expected?
If so that has to be fixed. I want files visible for each function where it makes sense."

## 1. Is it expected today? Yes: it is how the code is built, but it is a leftover, not a product decision

### 1.1 Where each function gets its files

| Function | List call | Roots listed | Extensions | Evidence |
|---|---|---|---|---|
| TS Analyzer file select `#analyze-file` | `GET /api/files` | `media_roots` = captures, uploads, `media_dirs` | `.ts .mpg .mpeg .m2ts .mts .trp` | `app.js:2872-2890`, `app.py:339-345`, `monitor.py:1969-1975`, `monitor.py:2610`, `monitor.py:2627-2659` |
| Inspector A/B selects (`.src-file.file-select`) | same `GET /api/files` (filled by `loadFiles`) | captures, uploads, `media_dirs` | TS only | `index.html:1672,1678`, `app.js:2876`, `app.js:6053-6056` |
| Alignment | runs on the Inspector A/B sources | as Inspector | as Inspector | `index.html:1755` |
| Captions | runs on the open TS report's file (`report.path`) | whatever was analysed | TS | `app.js:4764-4771` |
| PQ library (page `#quality`) | `GET /api/library?kind=pq` (fallback `/api/pq/files`) | captures, uploads, pq/references, pq/outputs, pq/inbox | `pq_jobs.VIDEO_EXTENSIONS` (TS + mov/mxf/mp4/mkv/raw ES ...) | `app.js:8495-8512`, `library.py:58-68`, `pq_jobs.py:22` |
| PQ job roots (what a comparison may read) | `PqJobs.roots` | monolith: pq/references, outputs, inbox, captures, uploads; cluster pq-service: same **without inbox** | VIDEO_EXTENSIONS | `app.py:1215-1218`, `services/pq-service/src/pq_service/config.py:11-14` |
| Frame viewer, proxies, audio, `/api/media/*`, `/api/analyze` (resolve) | `resolve_media` | media_roots **plus** pq/references, outputs, inbox for VIDEO_EXTENSIONS (since 0.16) | any video | `monitor.py:2612-2626`, `app.py:157-168` |

Library flags: `kinds.ts = suffix in TS_EXTENSIONS and owner.ts` (`library.py:165`). The three PQ roots are declared
`ts=False` (`library.py:62,64,66`); `media-N` roots are `pq=False` (`library.py:60-61`).

Upload targets: tus `uploads` -> `captures/uploads`, TS extensions only, auto-analyse after upload
(`uploads.py:264-265,669-671`); `pq-references`, `pq-outputs`, `pq-inbox` accept VIDEO_EXTENSIONS and never analyse
(`uploads.py:266-270`). The PQ page uploads to `pq-outputs` by default (`app.js:8401`). Upload servers (FTP/SFTP/SMB/NFS)
write to `pq/inbox/{references,encodes,other}`; the inbox watcher moves `references/` and `encodes/` to pq/references
and pq/outputs through `PqJobs.relocate` (`inbox.py:1-20,50,237-266`, `pq_jobs.py:423-448`).

### 1.2 Result

* TS Analyzer and Inspector see only captures + uploads. **Anything uploaded from the PQ page or the upload servers
  never appears there**, even a `.ts`, although `/api/analyze` already accepts it (`monitor.py:2759` ->
  `resolve_media` -> pq roots) and ts-analysis tests assert exactly that
  (`services/ts-analysis/tests/test_api.py:308-325`).
* The reverse already works: captures and uploads are PQ roots, so a TS Analyzer upload can be used in PQ today.
* On the PQ page the "TS" button is shown only when `kinds.ts` is true (`app.js:8630`, `app.js:8456`, `app.js:9386`), so
  `.ts` files in pq/ get no TS action.
* Live evidence (GET `/api/library?kind=all`): lab monolith has 11 `.ts` in pq/references+outputs with
  `kinds.ts=false` and `/api/files` lists 44 files from captures/uploads only; the cluster has 2 `.ts` in pq/ with
  `kinds.ts=false` and `/api/files` lists 0. Both runtimes behave the same (no src/deployment drift found).

### 1.3 Intent

The PQ folders predate cycle 20 as PQ-only drop folders (chat.json: "references ... outputs ... Live captures and
uploads are listed automatically"; no statement that they must be hidden from TS Analyzer). Cycle 20 states the goal
"One library, two lenses ... `.ts` files appear in both" (`docs/design/cycle20-pq-library-ingest-reports.md:168`) and plans a
"Transport analysis" action on PQ `.ts` rows (`:173`), but D3 kept `/api/files` unchanged for parity (`:28`) and
`LibraryRoots` copied the old reach as `ts=False` (D1 notes "every PQ root except pq/ is also a TS root", `:26`). Cycle
0.16/21 then widened `resolve_media` to pq/ without updating the listing. **Verdict: an accident of incremental
history; the documented intent is that `.ts` files show in both. To be fixed.**

## 2. Proposed rule

> A file is listed by every function that can actually process it. The function decides by **content kind**
> (TS-analysable, decodable video), never by the folder it was uploaded to. Folders only decide the default role,
> who may delete, and quotas.

### 2.1 Visibility matrix (after cycle 27)

Legend: L = listed and usable; D = listed but action disabled with a reason; - = not listed.

| Root / kind | TS Analyzer select | PQ library (ref/encode) | Inspector A/B, Alignment | Captions | Delete from |
|---|---|---|---|---|---|
| captures `.ts`-family | L | L | L | L (via TS report) | TS Analyzer (`/api/capture`), unchanged |
| uploads `.ts`-family | L | L | L | L | PQ library + TS Analyzer (`/api/library/file`) |
| pq/references, pq/outputs `.ts`-family | **L (new)** | L | **L (new)** | **L (new)** | PQ library + TS Analyzer (`/api/library/file`) |
| pq/references, pq/outputs non-TS video (mov, mxf, mp4, mkv, ES ...) | - (see 2.2) | L | **L (new)** | - | PQ library |
| pq/inbox (any) | - | L | **L (new)** (`resolve_media` + `moved_path` already handle it) | - | PQ library |
| media folders (`media_dirs`, read-only shares) | L (TS) | - (pq=False, PqJobs cannot read them; Q3) | L | L | nobody |
| in-place sources (cycle 20 `extra` roots) | per their `ts`/`pq` flags, unchanged | | | | |
| Cache, hidden, `.part` files | - everywhere (unchanged `excluded`) | | | | |

### 2.2 Non-TS files and the TS Analyzer

The analyser reads fixed 188-byte packets after the first `0x47` (`analyzer.py:2140-2153`), so an mp4/mxf/mov "analysis"
produces noise, yet `/api/analyze` accepts any VIDEO_EXTENSIONS file in pq/ today. Rule:
* **TS Analyzer select: hidden** (it is a list of analysable files; disabled options in a 3000-row select are noise).
* **PQ library row and PQ job row: the TS button is shown for every row but disabled for non-TS** with the tooltip
  "Transport analysis needs an MPEG-TS file (.ts, .m2ts, .mts, .mpg, .mpeg, .trp)"; for inbox files "Available once the
  file is picked up from the inbox".
* **`POST /api/analyze` refuses non-TS extensions** (400, text above). Behaviour change on an API path no UI uses.

Out of scope, noted: `.m2ts/.mts` BDAV files with 192-byte packets are not re-framed by `iter_ts_packets`
(not verified with a sample; separate ticket).

## 3. Impact analysis

| Topic | Impact | Decision |
|---|---|---|
| Ids / paths | Every function keys files by resolved absolute path (`library.py:126-136`, analyses store `str(file_path)` `monitor.py:2760`). No path changes, no moves | UI select `value` stays the path. Library rows replace `/api/files` rows in the UI; the `root` field differs (library: id `pq-outputs`; `/api/files`: root path) and no UI code reads `f.root` from `state.files` |
| Delete / in-use | Monolith `library.delete` runs `_ts_in_use` (recordings, running analyses) + `pq_in_use` (`library.py:257-288`, `app.py:1223`); cluster catalog asks ts-analysis, probe-gateway, pq-api `/v1/in-use` for both delete routes (`deploy/media-catalog/values.yaml:55-58`, `media_catalog/api.py:82-91,423-427`). ts-analysis answers by path (`ts_analysis/api.py:167-171`), so a pq file being TS-analysed is protected in both runtimes | **Gap found (monolith only):** `DELETE /api/capture` calls `manager.delete_capture` (`app.py:624-625`, `monitor.py:2677-2700`) without the PQ check, so a capture used by a queued/running comparison can be deleted. Fix: run `library.in_use` checks first (additive refusal). Known remaining gap, unchanged: media-inspector and media-batch are not in-use checkers (deleting a file open in the Inspector or under a captions job fails that view/job) |
| TS Analyzer delete button | Today enabled only for `deletable` from `/api/files` = files directly in captures/ (`app.js:2894-2898`, `monitor.py:2653`). Library `deletable` is true for uploads and pq files | Button follows `delete_api` of the row: `/api/capture` (captures) or `/api/library/file` (uploads, pq) with the same confirm text; both are in-use guarded (Q2) |
| Inbox pick-up / rename (cycle 21) | `relocate` waits only for running PQ jobs (`pq_jobs.py:430-435`); a running TS analysis of an inbox file would keep reading after the rename but its row would hold the old path, and re-analyse would fail (`/api/analyze` has no `moved_path` fallback, `app.py:542-546`) | Keep pq-inbox `ts=False`: inbox files are transient and not in the TS Analyzer |
| Quotas, disk usage | Per-target quotas and disk classes are by folder (`uploads.py:413-418`, `diskusage.py`) | No change: files are not moved or copied |
| Caches and pins (cycle 24) | Frame index, proxy, audio, signature keys contain the resolved path + size/mtime (`monitor.py:2709-2713`) | Unchanged: no path changes; a pq file now opened from TS Analyzer reuses the PQ viewer's cache entries |
| Merged analyses list | New analysis rows may point into pq/. `pqTransport` matches by path, then by **file name** (`app.js:9596`), which can open the report of a different file with the same name | Exact path match first; name fallback only for a path in the inbox moved-map. No API change |
| API changes | `/api/library`: `kinds.ts` becomes true for TS files in pq/references and pq/outputs; `roots[].kinds.ts` true for those two roots; `?kind=ts` includes them. No new fields | Additive in meaning (the flag was documented as "TS Analyzer can open it", which is already true). `/api/files`, `/v1/files`, `/api/pq/files`, `/api/analyses`, SPTS JSON: **byte-identical** (catalog parity tests and `/v1/files` root contract `media_catalog/api.py:260-262` keep holding) |
| `/api/analyze` | New 400 for non-TS extensions (monolith `analyze_async`, ts-analysis `_submit` `ts_analysis/api.py:242-244`) | ts-analysis test `test_post_analyze_accepts_pq_video_files_like_the_monolith` changes: `.ts` in pq/ stays 202, `clip.mxf` becomes 400 (parity kept: same text in both) |
| N-1 between services | New web-ui + old catalog: `kind=all` rows of pq `.ts` still `kinds.ts=false` -> UI shows today's behaviour. Old web-ui + new catalog: old UI keeps using `/api/files`; PQ page gains the TS button, which works against ts-analysis 1.4.0. New ts-analysis + any UI: only the non-TS refusal | Any rollout order is safe; recommended ts-analysis -> media-catalog -> web-ui. Rollback of each is independent |
| Listing cost | `loadFiles` runs on view switches (`app.js:408,7213`); `/api/library` walks all roots + `capture_meta` (`library.py:138-205`, SCAN_CAP 50000) | One `kind=all` call feeds both selects (filter client-side). Acceptable at lab sizes; cluster gate below |
| Deployment forms | Monolith: src change. Containers: media-catalog imports `Library`/`LibraryRoots` and `list_media` from the baseline (`media_catalog/adapters.py:24,83-94,123-130`); web-ui serves `src/streamscope/static` from the baseline; every image pins `BASELINE=59a07b5` (`services/*/prepare-context.sh`) | Bump BASELINE to the cycle 27 commit for **web-ui and media-catalog** (required); ts-analysis needs service code; media-inspector, media-batch, pq-service, media-ingest need **no rebuild** (their resolve already accepts pq/ files) |

## 4. Implementation plan

Workstreams are disjoint in files. W1 and W2 touch only monolith source (reach the cluster through the web-ui and
media-catalog rebuilds); W3 is service code; W4 is the main session (shared release files).

### W1 backend, monolith source (`src/streamscope/`)
* `library.py:62,64`: pq-references and pq-outputs `ts=True` (pq-inbox stays `ts=False`; module docstring note).
* `monitor.py` `analyze_async` (`:2758`): after `resolve_media`, refuse `suffix not in MEDIA_EXTENSIONS` with the 2.2
  text (`ValueError` -> 400 as today).
* `app.py:624`: `DELETE /api/capture` runs `self.library.in_use` checks on the resolved path before
  `manager.delete_capture` (same refusal texts as `library.delete`).
* `pyproject.toml` version 0.18.0 -> 0.19.0, changelog line.
* Tests: `tests/test_library.py` (update `:164-169`: pq `.ts` now `kinds.ts` true, `kind=ts` includes pq/references and
  pq/outputs `.ts`, never pq/inbox; non-TS stays false); new `tests/cycle27/test_visibility.py`: analyse a pq `.ts`
  (202), refuse a pq `.mxf` (400 text), delete-capture refused while a queued PQ job uses it, `/api/files` output
  byte-identical to a 0.18.0 fixture.

### W2 UI, monolith source (`src/streamscope/static/app.js`, `index.html`, `styles.css`)
* `loadFiles` (`app.js:2872`): `GET /api/library?kind=all`; `state.files` = rows; `#analyze-file` gets rows with
  `kinds.ts`, grouped by `<optgroup label=root_label>`; Inspector `.src-file` selects get every row (TS and video);
  404 -> fall back to `/api/files` (older catalog). Option text unchanged (`mediaName`, role chip).
* `updateCaptureDelete` / `#delete-capture` (`app.js:2894-2935`): enable on `delete_api`, call that route.
* PQ library row and job row TS button (`app.js:8630,9386`): always rendered for library rows, `disabled` + `title`
  reason when `!kinds.ts` (2.2 texts); `pqTsOk` unchanged in meaning.
* `pqTransport` (`app.js:9592-9606`): exact path match; name fallback only via the inbox moved-map.
* `styles.css`: disabled TS button style (reuse the existing disabled button token), optgroup label colour in both
  themes. `index.html`: aria-label of `#analyze-file` "File to analyze".
* Tests: `tests/cycle27/test_ui_visibility.py` (static checks in the style of `tests/test_accessibility.py`), refresh
  `tests/ui-theme/` shots of TS Analyzer and the PQ library.

### W3 ts-analysis service (`services/ts-analysis/`)
* `src/ts_analysis/api.py` `_submit` (`:242`): same non-TS refusal and text as W1 (service-local constant, no baseline
  dependency). VERSION 1.4.0 -> 1.4.1, CHANGELOG, `api/openapi.yaml` 400 example.
* Tests: update `tests/test_api.py:308-325` (`clip.mxf` -> 400), add the text parity assertion against W1's string.

### W4 release (main session, after W1-W3 merge)
* `services/web-ui/prepare-context.sh` and `services/media-catalog/prepare-context.sh`: BASELINE -> cycle 27 merge
  commit; web-ui 1.5.0 -> 1.6.0, media-catalog 1.3.0 -> 1.3.1 (VERSION, CHANGELOG; no catalog code change, parity
  tests rerun against the new baseline). `deploy/release/release-1.6.env`, chart image tags.
* Kaniko builds on the node (ts-analysis, media-catalog, web-ui), `helm upgrade` in order ts-analysis -> media-catalog
  -> web-ui.

### Cluster test steps (tester, serial queue)
1. Before: record `/api/files`, `/api/pq/files`, `/api/analyses?limit=50` bodies.
2. After each upgrade: those three bodies byte-identical (except new analysis rows created by the test).
3. Upload `vis.ts` and `vis.mp4` via tus to `pq-outputs`: `/api/library?kind=ts` lists `vis.ts` only; TS Analyzer select
   shows `vis.ts` under "PQ outputs"; Inspector select shows both.
4. Analyse `vis.ts` from TS Analyzer and from the PQ TS button: 202, report opens, frame viewer works; `POST
   /api/analyze` on `vis.mp4` -> 400 with the 2.2 text.
5. While the analysis runs, `DELETE /api/library/file vis.ts` -> refused (ts-analysis in-use); queue a PQ job on a
   capture and `DELETE /api/capture` it -> refused (pq-api in-use).
6. Upload `inbox.ts` to `pq-inbox` (no subfolder): not in TS Analyzer, PQ row TS button disabled with the inbox reason.
7. Rollback drill: `helm rollback` web-ui then media-catalog: UI falls back to today's behaviour, no errors in console.
8. Latency gate: `/api/library?kind=all` p95 under 500 ms with 3000 rows on si-media.
9. Monolith: W1+W2 unit tests in CI only; the lab server is read-only (see Q4).

## 5. Open questions (recommended default first)

1. **Non-TS files in the TS Analyzer**: hidden from the select, disabled TS button with a reason on PQ rows
   (default) | listed but disabled in the select.
2. **Deleting uploads and PQ files from the TS Analyzer** (in-use guarded): yes, follow the row's `delete_api` (default)
   | keep TS Analyzer delete for captures only.
3. **Media folders (`media_dirs`) in PQ**: keep TS-only (default; cluster has none, `deploy/media-catalog/values.yaml:31`)
   | add them to PQ roots in the monolith and pq-service.
4. **Lab monolith redeploy**: the user asked to "redeploy", but 192.0.2.159 is read-only for agents. Default: deliver
   the monolith change as source (0.19.0) and redeploy only the cluster; the user updates the lab server.
