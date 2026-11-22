# Cycle 24 implementation: safe media-cache cleaning (auto + manual)

Design: `docs/cycle24-media-cache-cleaning.md` (including the user answers of 2026-11-22). This branch implements every work
stream (W0-W5) in one branch, monolith first, then the containers. Versions are NOT bumped here (the main session sets
monolith 0.17.0 and the service versions); `pyproject.toml`, `VERSION` files, charts' `version`/`appVersion`, `BASELINE`
pins and the shared docs are unchanged.

Nothing here was run against the lab (192.0.2.159), the cluster or ECR.

## 1. What changed (monolith)

| Area | Files | What |
|---|---|---|
| W1 catalog/policy | `src/streamscope/cachectl.py` (new, stdlib only; psycopg imported lazily for the containers) | classes and allowlist (`classify`, `scan`), catalog (SQLite `cache/.catalog.sqlite`, WAL; PostgreSQL backend for the services), leases, touch-on-hit batched every 60 s, provenance (source path/size/mtime, decoder revision), pins, eviction = rename into `.trash/` under the catalog lock, rate-limited trash purge, policy `plan()` (garbage, orphans, stale, per-class LRU budgets, watermarks with hysteresis, total cap, emergency), `Cleaner` (thread, nice 19 + idle I/O class on Linux, manual plan/execute, usage, metrics), job scopes for worker processes, owner API helper, `ContainerOwner`, `RemoteCatalog`, `PgLeader`, `MetaSettings` |
| W3 integration | `src/streamscope/mediacache.py` (new), `app.py`, `monitor.py` | settings in `config.json` key `cache` (validated, written with the config, applied by the running cleaner, no restart), cleaner start/stop, API, results of deleted files, `/api/health` `cache` block, events `CACHE_EMERGENCY` / `CACHE_EMERGENCY_CLEAR` / `CACHE_EMERGENCY_STUCK` (source `disk`, routable to notifications), structured log lines `cache.cycle`, `cache.manual`, `cache.settings`, `cache.results`, `cache.event` |
| W0 readers | `media.py`, `framealign.py`, `monitor.py`, `media_jobs.py`, `app.py`, `static/app.js` | every reader reads (no check-then-read) and treats any error (ENOENT, ESTALE, parse) as a miss and rebuilds: `frame_index` (the race of the design), `probe` GOP, `_hdr_frames`, audio levels, signatures, `MediaJobs.status`; `/media/proxy/<key>.mp4` opens the file once under a playback lease (`ProxyManager.open`) and answers `404 {"missing": true}` when it is gone; `_serve_file` opens once for every download; the Inspector player re-requests a removed proxy (`proxyLost`) and resumes when it is rebuilt; `ProxyManager.status` reports a removed proxy as `missing` so a request rebuilds it |
| W2 writers/leases | `media.py`, `framealign.py`, `worker.py`, `pq_jobs.py`, `pq_reports.py`, `media_jobs.py`, `monitor.py` | provenance recorded on publish (index, hdr, audio, proxy, frame folder, signature); atomic index/audio writes; build lease on proxies (renewed during the encode), session leases for the frame viewer (`viewer`), the decoder writing a folder (`decoder`) and proxy playback (`playback`); job leases with 30 s heartbeat for PQ comparisons (pinned `pin_days`, default 14, when they complete), alignment/caption jobs and PQ report rendering (`cache_job` run_job parameter, popped before the task runs); inline `_cache_prune` replaced by a cleaner signal (the function stays for tools/tests); free-space admission before every cache write (proxy request -> `503 {"no_space": true}`, a running proxy encode stops when the disk fills, frames are served without writing, signatures/probes not cached, indexes until 1 GiB free); no stray `*.tmp.mp4` after a failed build |
| Q5 | `media.py`, `monitor.py` | `KEY_THREADS` (config `cache_key_threads`, restart-only, default 4) replaces the CPU-derived `DECODE_THREADS` in `_decoder_revision()` (decoding still uses `DECODE_THREADS`); exported to worker subprocesses through `STREAMSCOPE_CACHE_KEY_THREADS` |
| W4 UI | `static/index.html`, `static/app.js`, `static/styles.css` | Admin > Maintenance "Media cache" card: summary (disk free, managed size, removable now, mode/state/last run), per-class table (size, entries, oldest use, re-use 7 d, in use, pinned, limit, when removed, `Clean…`), `Clean all cache…`, preview dialog (classes, "unused for N days", "only entries that can never be used again", "also pinned"; list of what would be removed and what is kept and why; `Clean now` only after a preview), job results line + "Remove results of deleted files…" (typed `DELETE`), automatic-cleaning settings form (every limit), effective values, cleaner log (last 50 events). Health disk band: the cache row shows managed / removable / results bytes, the mode, an emergency note and a `Manage` link. Inspector: "Keep in cache" toggle (pins every entry built from the open files). Admin > Server lists `cache_key_threads` |
| Health labels | `health.py` `CACHE_LABELS` | `align` (signatures), `alignment` (old, unused), `.trash`, `.catalog.sqlite`, results folders named as results |

### 1.1 Settings (`config.json` key `cache`; Admin > Maintenance; `PUT /api/cache/settings`)

Sizes are a size (`2GiB`, `500MB`, `3Gi`, bytes) or a share of the cache filesystem (`10%`).

| Key | Default | Meaning |
|---|---|---|
| `mode` | `on` | `on`, `dry-run` (log what would be removed), `off`; manual cleaning works in every mode; write refusal below the floor always applies |
| `max_total`, `max_total_cap` | `20%`, `200GiB` | managed cache cap (results excluded) |
| `budgets` | frames `2GiB`, proxy `10%`, signature `2GiB`, probe `256MiB`, index `1GiB` | per-class limits (LRU by recorded access) |
| `high_watermark`, `low_watermark` | `15%`, `20%` | free space: start cleaning below the first, stop at the second (hysteresis) |
| `floor`, `floor_min` | `5%`, `4GiB` | emergency floor = max(`floor`, min(`floor_min`, high watermark / 2)) |
| `grace_s` | frames 600, proxy 7200, signature/probe/index 86400 | idle time before an entry may be evicted (emergency: 120 s for frames/proxies, 1 h for the others) |
| `stale_days` | 90 | indexes and probes unused this long are removed |
| `pin_days` | 14 | signatures of a finished PQ comparison stay pinned |
| `interval_s` | 600 | cleaner period (also woken by writes, debounced 30 s) |

Validation (400 with the field named): unknown keys, mode, sizes, percentages <= 90 %, low > high, floor < high, grace
0-30 d, stale 1-3650 d, pin 0-365 d, interval 60-86400 s. `cache_key_threads` (top-level, restart-only).

### 1.2 API (monolith; the cluster serves the same shapes from health-service)

`GET /api/cache` (usage, settings, effective values, events, results summary), `POST /api/cache/plan {classes,
older_than_days, orphans_only, include_pinned}` (dry-run preview, no change), `POST /api/cache/clean {plan_id}` (runs that
preview once; entries leased, pinned or used since the preview are skipped and reported; one manual clean at a time),
`PUT /api/cache/settings`, `POST /api/cache/pins {path, pin, days?}`, `GET /api/cache/pins?path=`, `GET
/api/cache/results[?any=1]`, `POST /api/cache/results/clean {ids, confirmation: "DELETE", any_missing?}` (only results whose
source files are all gone; `any_missing` also those with one file gone; never running/queued jobs), `/api/health` `cache`
block (mode, state, free/managed/removable/results bytes, per-class bytes and entries, leases by kind, hit/miss/eviction
counters, watermarks).

## 2. What changed (containers, W5)

The services import `streamscope.cachectl` from the baseline package instead of a vendored copy (deviation 1); with an
older baseline the new endpoints answer `501 "cache management unavailable"` and nothing else changes.

| Service | Owns | Changes |
|---|---|---|
| media-inspector | `proxy/`, `index/`, `hdr/` on its RWX PVC; each pod its `frames/` emptyDir | `cache.py`: catalog/leases/events in the MI schema (`migrate` creates `cache_*`), one leader-elected cleaner (pg_try_advisory_lock) on every API replica, a per-pod frames cleaner with a local SQLite catalog on the emptyDir and budget min(2 GiB, 0.66 x `MI_FRAMES_SIZE_LIMIT`), owner API `/v1/cache/{usage,plan,clean,pins,leases,settings}` (plans stored in the catalog so the clean may reach another replica), playback lease on `/media/proxy`, `503 no_space` on proxy requests, workers take their build lease in PostgreSQL. Chart: `MI_CACHE_MANAGED`, `MI_FRAMES_SIZE_LIMIT` (= `frames.sizeLimit`), `MI_CACHE_SETTINGS` (`cacheManagement.*`) |
| media-batch | `index/`, `audio/`, `align/`; results `media-jobs/` | `cache.py`: same owner pattern (classes index, probe, signature), alignment/caption job leases (`cache_job`), `/v1/cache/results` + `/v1/cache/results/clean` (alignment results whose sources are all gone; caption results carry no source and are never offered), `PgStore.active_keys`. Chart: `MB_CACHE_MANAGED`, `MB_CACHE_SETTINGS` |
| pq-service | PQ results; reads signatures | `cache.py`: worker lease routing (`PQ_CACHE_OWNER_URL` -> owner API via `RemoteCatalog`; read-only `PQ_SIG_CACHE_DIR` -> no catalog; else a local catalog in the pod), pins for `PQ_CACHE_PIN_DAYS`, `/v1/cache/results` + `/v1/cache/results/clean` through its own `delete`. Chart: `cacheManagement.ownerUrl`, `.pinDays` |
| health-service | orchestration | `cachemgmt.py`: `/api/cache`, `/api/cache/{plan,clean,pins,results,results/clean}`, `PUT /api/cache/settings` fanned out to `HS_CACHE_OWNERS` (usage merged, stateless plan ids, one clean at a time under the clean-database advisory lock, audit row in `maintenance_runs` scope `cache` / `cache-results` written before anything is removed), `/api/health` `cache` block. Chart: `config.cacheOwners`, HTTPRoute `PathPrefix /api/cache` |

Identity pins re-reviewed and updated where the baseline functions changed on purpose (media-inspector
`test_identity.py`: `_serve_file`, `probe`, `_decoder_revision`, `ProxyManager.request/.status/._build`; media-batch:
`MediaJobs.request/.status`, `MonitorManager.audio_levels`); key derivations are unchanged (the copy tests still pass).
media-inspector/media-batch tests that asserted `DECODE_THREADS` in the decoder revision now assert `KEY_THREADS`, and the
missing-proxy 404 body is the new monolith one. media-batch's handler also binds `_serve_handle`/`_serve_open`.

**Deployer: the containers need `BASELINE` moved to the cycle 24 merge commit** (every service that installs the baseline:
the reader fixes and `cachectl` live there), then `migrate` jobs (cache_* tables in the MI and MB schemas), then the API
deployments. Without the BASELINE move the new code paths stay inert (501 / pre-cycle 24 behaviour).

## 3. Deviations from the design

1. **No vendored copy** of `cachectl.py` in the services: they import it from the baseline package (the BASELINE move is
   required anyway for W0). Fail-safe on an older baseline (501).
2. **Eviction deletes the catalog row in the same transaction as the rename** instead of a separate `evicting` state; the
   rename happens under the lock that grants leases, so a reader either holds a lease (no eviction) or sees a miss.
3. **Sizes come from a bounded walk every cycle** (and every usage call older than 30 s), not from writer-maintained byte
   counts; the walk is cheap at the lab's ~9 k files and bounded (60 s, 2 M entries) elsewhere.
4. **Queued PQ jobs hold no leases** (their signature keys are only known once the worker probes the sources); running jobs
   lease and finished jobs pin. A signature evicted while a job is queued is decoded again (slower, same scores).
5. **Legacy leftovers**: temporary files older than the catalog (i.e. from before the upgrade) and `alignment/*` are class
   `legacy`, manual only, so the first manual clean shows them in the preview (user answer 4); temporary files from later
   crashes are removed automatically after 1 h.
6. **Emergency floor**: `floor_min` is capped at half the high watermark, so small volumes (a 20 GiB PVC, the 1 GiB test
   disk) are not in permanent emergency; on the lab the floor is 4.9 GB as designed.
7. **Frames in the containers are per pod**: the manual clean from the Admin card covers the shared classes; each pod's
   frames are kept under its emptyDir budget by its own cleaner and reported "per pod" in usage.
8. **Pins in the cluster UI**: `GET /api/cache/pins` (toggle state) answers "not pinned" from health-service (the state is per
   owner); pinning and unpinning work.
9. **PQ results "of deleted files"** means both files gone by default (`any_missing` widens it to one file gone).

## 4. Tests and verification (local; Python 3.14 venvs, ffmpeg 9.0.2 with libvmaf, PostgreSQL 17 scratch)

| Suite | Result |
|---|---|
| `tests/cycle24/test_cachectl.py` (policy maths, allowlist/symlink/other-fs refusal, legacy detection, leases/pins, crash between rename and commit repaired by reconcile, trash purge rate, write admission, noatime: access from the catalog not atime, PostgreSQL backend across "pods", local frames routing; race: 16 threads + 4 processes, 60 s, `C24_RACE_S=60`) | 26 passed (60 s race: no partial file, no ENOENT after a successful acquire) |
| `tests/cycle24/test_readers.py` (index removed between check and read, damaged index, frame viewer lease vs cleaner and identical rebuild, emergency frames without writes, proxy playback lease / removal / rebuild, no-space refusal, encode stopped when the disk fills, hdr rebuild, PQ job leases + 14-day pins + identical rebuild, settings API live/dry-run, manual plan/clean once, emergency events, results of deleted files) | 15 passed |
| `tests/cycle24/ui/test_media_cache_ui.py` + light/dark shots `tests/cycle24/ui/shots/` (Edge headless via `tests/cycle20/ui/shoot.mjs`) | 11 passed, 16 shots (card, preview all/proxy, results, settings, Health band, Inspector toggle, 375 px card; no horizontal overflow at 375 px) |
| Stress `tests/cycle24/stress.py` (real monolith, cache on a 1.1 GB disk image, UDP input at 25 Mb/s; result `tests/cycle24/results/stress-report.json`) | **pass**: 240 s of budgets 0 / grace 0 plus a manual "clean all" every 1.5 s (158 cleans, 71 removals, 5.4 GB churned) while 2 PQ comparisons, a PQ report with thumbnails, an alignment job, frame stepping (3 690 frames) and proxy playback (1 343 range requests) ran: PQ scores byte-equal to the run without cleaner, 0 frame checksum mismatches, 0 range 404 after playback started, 0 5xx, receiver 300 samples with 0 gaps (run twice, both pass; the committed report is the final run); afterwards everything removed rebuilt (frames identical, proxy, index). Emergency phase (ballast file, 0.2 GiB free < 0.3 GiB floor): proxy request 503 `no_space`, frames served identical with 0 folders written, PQ scores equal, `/api/health` cache state `emergency`, `CACHE_EMERGENCY`, `CACHE_EMERGENCY_STUCK` (names the non-cache data) and, after removing the ballast, `CACHE_EMERGENCY_CLEAR` |
| Regression (`tests/`, monolith) | see 4.1 |
| media-inspector / media-batch / pq-service / health-service unit tests against this `src` (PostgreSQL where needed) | 129 / 110 / 120 / 174 passed (incl. new `test_cache_owner.py`, `test_cache.py`, `test_cachemgmt.py`) |

### 4.1 Regression run

`python -m pytest tests --continue-on-collection-errors` (fixvenv + this `src`): **1061 passed, 15 skipped, 5 failed,
10 collection errors**. All of them are outside this cycle and fail the same way without it: 10 collection errors (cycle
7/8/9/12/13/14-fix tests need cluster fixtures or bridges), `tests/test_inputs.py::test_import_and_health_http_endpoints`
(expects `<strong>StreamInsight</strong>`, the header is an `<h1>` since cycle 23; also fails on HEAD),
`tests/cycle17/test_helm.py` version/env checks (notification-service chart 0.3.1, untouched here), and the
`[crop]` subtest of `tests/cycle21/test_framealign.py` which failed only under the parallel load of the full run and
passes alone (16 passed, 56 subtests). `tests/cycle15/test_helm.py` was updated for the new `/api/cache` route; style tests
of cycles 18/20/21 pass (the danger button reuses `.card-actions button.danger`, no new literal colours).

### 4.2 Pre-existing issues found (reported, not fixed)

* `styles.css`: the `@media (max-width: 600px) {` of the PQ viewer block (cycle 21) is never closed, so every rule after it
  (cycle 18 B / 23 W5 presentation polish, SCTE-35 table) applies below 600 px only. The cycle 24 rules close it first so
  they apply at every width; the rules in between keep their current (narrow-only) behaviour. A one-line fix for the
  owner of those rules.
* On the lab (20 CPUs) `DECODE_THREADS` is 5, so the fixed `cache_key_threads` 4 (Q5) changes every cache key once: see 5.2.

## 5. Lab rollout (192.0.2.159; NOT done here: needs the user's go-ahead and the 0.17.0 version from the main session)

### 5.1 Steps

1. Build the wheel from the merged 0.17.0 commit (`python -m build --wheel`), copy it to
   `/tsanalyser/streaminsight-0170-release/`, record its sha256.
2. Backup (as for 0.15.0/0.16.x): `systemctl stop streamscope` is NOT needed for the copy; create
   `/tsanalyser/backups/streamscope-before-0.17.0-<UTC stamp>/` with `/etc/streamscope/config.json`, `notifications.json`,
   and `pip freeze` of `/opt/streamscope/venv`. The database and the cache are not copied (the cache is rebuildable; the
   database is not touched by this release). Check free space first: 19 GB free; the backup is a few MB.
3. Install: `/opt/streamscope/venv/bin/pip install --no-deps --no-index --force-reinstall <wheel>`; `systemctl restart
   streamscope`. No config change is required (defaults apply; `cache` key absent = defaults; `mode` `on` = clean right
   away, user answer 2).
4. Verify (read-only): `systemctl is-active`, all inputs running as before; `GET /api/cache` answers `available: true`,
   `state: normal`; `journalctl -u streamscope | grep cache.cycle` shows the first cycle (about 5 s after the start);
   `/api/health` has the `cache` block; Admin > Maintenance shows the card; Health shows "Manage" on the cache row.
5. First manual clean (user answer 4): Admin > Maintenance > Media cache > "Old leftovers" > `Clean…`: the preview must list
   the 12 `alignment/*.npy` (79 MB) and the empty `proxy/*.tmp.mp4`, nothing else; press `Clean now`.
6. Optional: `Clean all cache…` with "unused for at least 14 days" shows the old proxies (design: 29 proxies, 7.6 GB, not
   read for 14 days) before anything is removed.
7. Rollback: `pip install --no-deps --no-index --force-reinstall /tsanalyser/streaminsight-0162-release/<0.16.2 wheel>`
   (or the previous wheel in use), restart. The catalog `cache/.catalog.sqlite*` and `cache/.trash/` may stay (0.16.x
   ignores them) or be removed by hand. Restore `config.json` from the backup only if cache settings were saved.

### 5.2 Expected effect of the first automatic clean on the lab (from the 2026-11-22 inventory; not measured here)

Filesystem 98 GB, 19 GB free (19.4 %), cache 14 GB. Effective defaults: total 19.6 GB, proxies 9.8 GB, frames 2 GiB,
signatures 2 GiB, indexes 1 GiB, probes 256 MiB, start below 14.7 GB free, stop at 19.6 GB free, floor 4.9 GB.

| Step | Lab | Removed by the first cycle |
|---|---|---|
| leftovers | catalog created at the upgrade: the 0-byte `*.tmp.mp4` and `alignment/*.npy` are `legacy` (manual) | nothing |
| orphans | no provenance recorded yet for existing entries (unknown) | nothing |
| stale index/probe (> 90 d unused) | oldest index 2026-10-02 (51 d) | nothing |
| proxy budget 9.8 GB | 11.5 GB in 45 proxies; last access = max(atime, mtime) (relatime) | **~1.7 GB of the least-recently-used proxies** (whole files oldest first, so between 1.7 GB and ~3.5 GB: the largest proxy is 1.83 GB); proxies used in the last 2 h are kept |
| frames budget 2 GiB | 2.08 GB (if GiB as `du -h` prints: ~80 MB over) | 0 to ~0.1 GB of the oldest frame folders (not open in a viewer, older than 10 min) |
| index 13 MB, hdr 0.1 MB, audio 1.2 MB | under budget | nothing |
| watermarks / total cap | 19 GB free > 14.7 GB; 13.6 GB managed < 19.6 GB | nothing |
| results `pq-jobs/`, `media-jobs/` (54 MB) | never automatic | nothing |

Free space after the first cycle: about 20.7-22.5 GB. The first manual clean then frees another 79 MB.

**Key change (Q5):** with 20 CPUs the old keys used 5 threads; 0.17.0 uses 4. Every existing index, frame folder, proxy,
HDR probe and the alignment-job results' identity become unreachable once: the first opening of each file rebuilds its
index (a full read, minutes for large files), playback re-encodes proxies, PQ comparisons re-decode signatures, a repeated
alignment job runs again. Scores and pictures are identical. The unreachable old entries are never touched again, so they
drain through the LRU budgets (proxies as new ones are built, frames within days, indexes after 90 days or with a manual
clean). If the user prefers to keep the existing entries on the lab, set `"cache_key_threads": 5` in
`/etc/streamscope/config.json` before the restart (the lab then does not share keys with 4-thread hosts, which it never
does anyway); not done here because the user chose the fixed count.

## 6. Cluster rollout notes (deployer)

1. Move `BASELINE` (all baseline-installing services) to the cycle 24 merge; bump versions (main session).
2. `migrate` jobs of media-inspector and media-batch (creates `cache_meta`, `cache_entries`, `cache_leases`,
   `cache_events`, `cache_stats` in their schemas; expand-only).
3. Upgrade media-inspector, media-batch, pq-service, health-service charts (new values have defaults; health-service route
   gains `/api/cache`). legacy-core runs the monolith with its own SQLite catalog on its local-path PVC (RWO, never NFS).
4. Cluster tester (design 6): two MI pods + ScaledJob worker, evict from the leader while another pod serves the same proxy;
   frames emptyDir < 66 % of `sizeLimit` under 10 min of frame stepping (no eviction events); leader failover.

## 7. Not verified

Lab rollout and the lab's real first-clean numbers; the containers in the cluster (images, migrate, leader failover,
emptyDir pressure, NFS `ESTALE` behaviour); Linux-only parts locally on macOS (per-thread `ioprio_set` syscall, `ionice`,
`noatime` tmpfs); Chrome/Firefox playback of a proxy removed mid-play (the 404 path was exercised by the API, the player's
`error` handler was not driven in a browser).
