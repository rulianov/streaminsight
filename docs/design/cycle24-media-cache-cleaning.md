# Cycle 24: Safe media-cache cleaning (auto + manual)

Status: design only (architect). No code changed. Baseline `main` 3815d14 (monolith 0.16.2, legacy-core 0.16.2, web-ui 1.3.0,
media-inspector / media-batch / pq-service / health-service 1.1.0).
Lab inspected read-only on 2026-11-22 (`ssh` `du`, `find -printf`, `ls`, `df`, `mount`, `systemctl show`, non-secret keys of
`/etc/streamscope/config.json`, `grep` of the installed package). Nothing was written on the lab. The installed package
(`/opt/streamscope/venv/.../streamscope`, installed 2026-11-22 12:35) matches `./src` 0.16.2 for every cache path cited below.

User request: "think about smart way to clean media cache in a safe way which does not break measurements. either auto cleaning
or manual or combination".

---

## 1. Inventory (lab, 2026-11-22 ~13:30 EST)

Filesystem `/tsanalyser` (`/dev/sdb1`, ext4, `rw,relatime`): 98 GB, 75 GB used, **19 GB free (80 % used)**.
Data dir `/tsanalyser/lib/streamscope`, cache dir `cache_dir = /tsanalyser/lib/streamscope/cache` (14 GB).

### 1.1 Cache dir (`cache/`), per subfolder

| Folder | Files | Size | Oldest / newest mtime | Written last 7 d / 24 h | Writer (code) | Readers | Existing pruning |
|---|---|---|---|---|---|---|---|
| `proxy/` `<key>.mp4` + `<key>.json` | 89 (45 mp4, 44 json, 1 stray) | **11.5 GB** | 10-02 / 11-21 | 1.48 GB / 1.17 GB | `media.ProxyManager._build` (`media.py` l.1823-1992): ffmpeg to `<key>.tmp.mp4`, meta json, `replace()` | `GET /media/proxy/<key>.mp4` (`app.py` l.363, `_serve_file` with Range, re-opens the path on every range request), `GET /api/media/proxy/<key>` | **None.** Unbounded. Crashed builds leave `*.tmp.mp4` (1 found: 0 B, 2026-10-20). |
| `frames/<key>[-f0\|-f1]/` `<n>.jpg\|png` + `<n>.json` | 8 862 in 32 folders | 2.08 GB | 11-01 / 11-22 | 1.37 GB / 0.46 GB (churn) | `_Decoder._stdout` -> `_cache_put` (`media.py` l.1087-1104, l.1338-1343); key from `_frame_cache_dir` (l.1054) | `cached_frame` / `_cache_get` (l.1074, l.1435), `extract_frame`, `pq_frames._local` (PQ report thumbnails, `pq_reports` render) | `_cache_prune` (l.1107): LRU by **folder mtime** (`os.utime(folder)` on every hit), limit `FRAME_CACHE_BYTES = 2 GiB`, run inline every 32 decoded frames and on every `_cache_put`, under a **per-process** `threading.Lock`. |
| `index/` `<key>.json` (index v7) | 39 | 13 MB | 10-02 / 11-22 | 0 / 0 | `build_frame_index` in a worker subprocess (`media.py` l.722, `worker.py`) | every frame, proxy, alignment, PQ-viewer request (`frame_index` l.710, `app.py` l.52-58 in-memory LRU) | None. 13 files (4 MB) not read for 30 d. |
| `hdr/` `<key>.json` | 17 | 0.1 MB | 10-29 / 11-20 | 0 | `_hdr_frames` (`media.py` l.198) | `probe()` | None. |
| `audio/` `<key>.json` | 4 | 1.2 MB | 10-02 / 10-28 | 0 | `monitor.py` l.2703 (audio loudness analysis) | same | None. |
| `alignment/` `<sha1>.npy` | 12 | 79 MB | 10-28 / 11-21 | 25 MB / 22 MB | **No writer in `./src` 0.16.2 nor in the installed package** (current code writes `align/<key>-<SIG_VERSION>.npz`, `framealign.py` l.136; `align/` does not exist yet). Origin unknown (files dated 2026-11-21 21:59-22:00); reported, not guessed. | none in current code | None. Legacy orphan. |
| `media-jobs/` `<key>.json`, `artifacts/<key>/` | 209 | 54 MB | 10-28 / 11-21 | 0 | `MediaJobs` (`media_jobs.py`): alignment and caption **results** (align job up to 1800 s) and caption export files (user downloads) | `/api/media/jobs/<key>`, artifact download | None. **Results, not cache** (see 2.2). |
| `pq-jobs/` `*.meta.json`, `*.result.json`, `work/` | 4 | 0.4 MB | 10-31 / 11-01 | 0 | `PqJobs` (`pq_jobs.py` l.178-193: `work/` is wiped at start) | PQ page, reports | Only `work/` at start. **PQ job results, not cache.** |

Other cache-like locations:

| Location | State on lab | Code | Pruning |
|---|---|---|---|
| tus / upload staging `/tsanalyser/lib/streamscope/.staging/*.part` | empty | `uploads.py` (`new_part`, `janitor` l.685-701 every `JANITOR_S`) | Yes: expired uploads terminated, orphan `.part` older than `expiry_s` and not `receiving/stored` deleted. Correct; **keep out of the new cleaner** (it is upload state). |
| PQ inbox `pq/inbox/` | empty | `inbox.py` watcher (sidecars) | Owned by inbox (it is input, not cache). |
| PQ scratch | `tempfile.TemporaryDirectory(dir=work_dir)` (`pq.py` l.368), `pq_frames` `pq-frames-*` | auto-removed by context manager | OK. |
| Worker job files `/tmp/streamscope-job-*.json` | `PrivateTmp=true`, 4 KB | `worker.run_job` unlinks in `finally` | OK. |
| PQ reports `reports/`, `pq/reports/` | 0.8 MB | `pq_reports.prune` (max reports / bytes, `prune_plan`) | Own retention (cycle 20). **Not cache.** |
| `.cache/pip` in data dir | 29 MB, 2026-11-22 | pip during the upgrade (HOME of the service user) | none; harmless, report only. |

Not cache but on the same filesystem (never touched by the cleaner, shown so the operator understands the disk):
`uploads/` 8.2 GB, `captures/` 2.0 GB, `pq/references+outputs` 1.6 GB, `streamscope.db` 5.9 GB + WAL 0.53 GB,
`deployment-backup-2026102*` in the data dir 4.2 GB, `*-stress-090-*` 0.27 GB, **`/tsanalyser/backups` 37 GB** (upgrade backups,
root-owned, outside the data dir).

### 1.2 Growth

* Cache total 14 GB in 51 days (~280 MB/day average); last 24 h +1.6 GB (proxy 1.17 GB, frames churn capped at 2 GiB).
* Proxies dominate and are unbounded: 45 mp4, largest 1.83 GB (original width, CRF 16). Re-use is low: only 7 proxies (2.9 GB) were
  read after the hour they were built; **29 proxies (7.6 GB) not read for 14 days** (atime under `relatime`, see 3.3).
* At the 24 h rate, the 19 GB free would reach the capture refusal floor (`MIN_FREE_BYTES = 2 GiB`, `monitor.py` l.96) in ~11 days;
  the Health `DISK_LOW` alarm (`DISK_FREE_PERCENT = (10, 12)`, `health.py` l.28) fires at 10 % free (~9.8 GB) in ~6 days. A full disk
  breaks measurements (captures refused, SQLite metric writes fail) far more surely than any cleaner could.

### 1.3 Container equivalents

| Service | Cache location | Contents | Pruning today |
|---|---|---|---|
| media-inspector | RWX NFS PVC `media-inspector-cache` (`MI_CACHE_DIR`): `index/ hdr/ proxy/`; `cache/frames` is a **per-pod `emptyDir` (`sizeLimit: 3Gi`)** nested over the share | proxies built by KEDA ScaledJob workers, served by API pods; proxy job state in Postgres (`DbProxyJobs`) | frames: legacy `_cache_prune` (2 GiB) per pod; proxy/index/hdr: none |
| media-batch | RWX PVC (`MB_CACHE_DIR`): `media-jobs/`, `audio/`, `index/`, `align/` | results + caches | none |
| pq-service | `PQ_SIG_CACHE_DIR` (default the monolith cache path, else `<work>/sig-cache` in the pod) | `align/*.npz` signatures | none |
| health-service | vendors `diskusage.py`; orchestrates `DELETE /api/database` over owners (`maintenance.py`, advisory lock, audit rows) | - | - |
| node-agent | reports node disks (`disk_usage`) | - | - |

### 1.4 Gaps and risks found in the current code

1. **Proxies unbounded** (main space risk). No budget, no LRU, no orphan sweep, stray `*.tmp.mp4` never removed.
2. **No free-disk floor for any cache write.** `_cache_put` swallows `OSError` (good), but proxy builds and index builds happily take
   the last GBs that captures and SQLite need.
3. **Orphans by construction.** Every key includes `_decoder_revision()` = `(DECODE_THREADS, ffmpeg/ffprobe size+mtime)` and the
   source's size+mtime_ns. An ffmpeg upgrade, a CPU-count change (DECODE_THREADS derives from `os.cpu_count()`), or a replaced/deleted
   source makes every old entry unreachable, forever (except frames, which LRU eventually drops). In the cluster, pods on nodes with
   different CPU counts produce **different keys for the same proxy on the shared PVC** (duplicates).
4. **Frame prune is per-process and inline.** `_CACHE_LOCK` is a `threading.Lock`; worker subprocesses (`pq_frames` thumbnails in
   report rendering) and other pods prune concurrently. Each prune stats every file (~9 k) while holding the lock on the request path.
   In the cluster the emptyDir `sizeLimit` (3 GiB) leads to **pod eviction** if exceeded
   ([Kubernetes: local ephemeral storage](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)), i.e. an in-progress
   Inspector session dies; the 1 GiB headroom is only kept because prune runs every 32 frames.
5. **Readers are not all miss-tolerant.** A naive cleaner would break requests:
   * `frame_index` (`media.py` l.711-713): `cache.is_file()` then `json.loads(cache.read_text())` - a delete in between raises
     `FileNotFoundError`, failing the frame/proxy/alignment request (and `ProxyManager._build`, `alignment.align`).
   * `_serve_file` re-opens the proxy on every HTTP Range request: deleting a proxy while the browser plays it gives a 404 mid-playback.
   * `_cache_get` reads image then json without a lease: a concurrent `rmtree` yields a miss (safe, re-decode).
   * `framealign.signatures`, `_hdr_frames`: catch `OSError/ValueError` -> rebuild (safe).
6. **Results live inside `cache_dir`** (`pq-jobs/`, `media-jobs/`). A "delete the cache folder" manual action (which operators do
   today with `rm -rf cache/*` to recover space) destroys PQ job results and caption exports.
7. Nothing reports per-class usage with age/re-use, so the operator cannot decide what is safe to delete.

---

## 2. What "does not break measurements" means

### 2.1 Invariants (all must hold; tests in section 6 check each)

| # | Invariant |
|---|---|
| I1 | **Never in scope:** captures, uploads, media folders, PQ references/outputs/inbox, PQ job results (`pq-jobs/`), media-job results (`media-jobs/`, artifacts), reports, the database, tus staging, anything outside `cache_dir`. The cleaner works from an **allowlist of class roots**, resolves `realpath`, refuses symlinks, refuses another `st_dev`. |
| I2 | **Only rebuildable entries are evicted:** each class is a deterministic function of (source stat, decoder revision, parameters); rebuilding yields the same pictures/values. |
| I3 | **No entry in use is evicted:** running/queued PQ job, running alignment/caption job, open Inspector frame session, proxy playback, in-progress proxy/index/signature build, PQ report being rendered, frame viewer prefetch window. Enforced by **leases**. |
| I4 | **Atomic w.r.t. readers:** a reader sees either the whole entry or a miss; never a partial file. Eviction = catalog state change + `rename()` into `cache/.trash/` under one serialising lock, then delete in the background. |
| I5 | **Every miss is safe:** all readers treat `ENOENT`/`ESTALE`/parse errors as a miss and rebuild (workstream W0). |
| I6 | **The cleaner cannot disturb live measurements by load:** it runs `nice 19` + `ionice -c3`, bounded walk (deadline + entry budget, as `diskusage.py`), rate-limited deletes; receivers' PCR/jitter timings are not affected. |
| I7 | **Disk never fills because of cache:** cache writes stop before the capture floor; cache space is returned before `DISK_LOW` fires. |

### 2.2 Classification

| Class | Path(s) | Cost to rebuild | Size profile | Auto-evict | Priority (evicted first = 1) |
|---|---|---|---|---|---|
| `garbage` | `*.tmp*`, `.<name>.<pid>.<tid>` temp files older than 1 h with no build lease, `cache/.trash/`, legacy `alignment/*.npy`, NFS `.nfsXXXX` older than 1 d | none | small | yes | 1 |
| `frames` | `frames/<key>[-fN]/` (one entry = one folder) | seconds (re-decode a window) | many small files, 2 GiB | yes | 2 |
| `proxy` | `proxy/<key>.mp4` + `.json` (one entry) | minutes (encode) | few, 0.3-1.8 GB each | yes | 3 |
| `signature` | `align/<key>-<v>.npz` | full-file decode (minutes) | 2-12 MB | yes | 4 |
| `probe` | `hdr/`, `audio/` `<key>.json` | seconds-minutes | tiny | yes (orphans, idle > 90 d) | 5 |
| `index` | `index/<key>.json` | full-file ffprobe (up to 30 min), needed by everything | 0.1-1 MB | orphans only + idle > 90 d | 6 |
| `results` | `media-jobs/`, `pq-jobs/` | job re-run (align 30 min) or not reproducible (caption exports the user downloaded, PQ results) | small | **never auto**; manual only, only entries whose source files are gone, typed confirmation | - |

Orphan = the catalog records a source path whose current `(size, mtime_ns)` differs or the file is gone, or the entry's decoder
revision is not the current one. Orphans are evicted first within their class regardless of last access (they can never be hit).

---

## 3. Design

### 3.1 Cache catalog (`cachectl`)

A new stdlib-only module `src/streamscope/cachectl.py` (vendored byte for byte by the services, like `diskusage.py`):

```
entries(class, key, path, bytes, files, created, last_access, source_path, source_size, source_mtime_ns,
        decoder_rev, state['ready'|'building'|'evicting'], generation, pinned_until, pin_reason)
leases(id, class, key, holder, kind['read'|'build'|'session'|'job'], expires)
events(ts, action, class, key, bytes, reason, actor)          -- capped, for the UI log
```

* **Monolith:** SQLite at `cache/.catalog.sqlite` (WAL, local disk; shared by the main process and `worker` subprocesses).
  Not the 6 GB app DB (busy with metrics under `Store.lock`).
* **Containers:** the owning service's Postgres schema (SQLite WAL must not be used over a network filesystem:
  [SQLite WAL](https://www.sqlite.org/wal.html)). Same API behind a `CatalogBackend` interface.
* **Reconcile:** startup + daily low-priority walk adds untracked files (legacy entries, `last_access = max(atime, mtime)`, provenance
  `unknown`) and drops rows whose files vanished. Unknown-provenance entries are evicted by age only.

### 3.2 Leases, pins, and the eviction protocol

* `acquire(class, key, kind, ttl)` in `BEGIN IMMEDIATE`: if `state='evicting'` -> return miss; else insert lease, bump `last_access`.
  Leases are renewed by a heartbeat (jobs: every 30 s, TTL 120 s) or by requests (sessions: TTL 10 min, renewed by each frame/range
  request). A crashed holder's lease simply expires.
* Who takes what:
  * PQ job (`pq_jobs`/pq-service worker): `job` leases on the signature and index entries of both sources for the job lifetime;
    `queued` jobs hold leases too (taken at enqueue). On completion: **auto-pin** index + signatures for 14 days.
  * Alignment/caption job (`media_jobs`, media-batch): `job` leases on indexes/signatures used.
  * Proxy build / index build / signature build: `build` lease on the target key (state `building`), released on publish.
  * Inspector frame viewer: a `session` lease on the frame folder(s) and index of the open file, renewed by each `/api/media/frame`
    request and by the decoder session (`_Decoder` with `open=True`).
  * Proxy playback: `session` lease renewed by each `/media/proxy/<key>.mp4` range request; plus an idle grace (3.4) that covers a
    paused player.
  * PQ report rendering (`pq_reports` -> `pq_frames`): `job` lease on the frame folders it reads.
* **Pins:** manual pin from the UI (no TTL) and auto-pins (above). Pinned entries are never auto-evicted; manual "clean" can unpin only
  with an explicit option.
* **Evict(entry):**
  1. `BEGIN IMMEDIATE`; skip unless `state='ready'`, no unexpired lease, not pinned, `last_access < now - idle_grace(class)`;
  2. `state='evicting'`, `generation += 1`; `rename(path, cache/.trash/<class>/<key>.<generation>)` (same filesystem, atomic);
     `COMMIT`. A lease request between steps 1 and 2 blocks on the write lock and then sees `evicting` -> miss -> rebuild into the
     (now free) path; a publish from a builder also goes through `BEGIN IMMEDIATE`, so the evictor never renames a freshly built file.
  3. Background: delete `.trash` content with `ionice -c3`, ≤ 200 MB/s and ≤ 500 unlinks/s; delete the row.
* Readers that do not use the catalog (a legacy pod during rolling upgrade, an already-open fd) are still safe: local filesystems keep
  an unlinked open file readable; on NFS a file open on the same client is silly-renamed, and a file open on another client gives
  `ESTALE` on next use ([Linux NFS FAQ A10, D2](https://nfs.sourceforge.net/)), which W0 turns into a miss. Single source for the NFS
  behaviour; it is the reason leases are mandatory for the RWX PVCs.

### 3.3 Tracking last access

`atime` is not usable: the lab mounts `relatime` (atime updated only when older than mtime/ctime or older than 1 day), other sites may
use `noatime` (never updated) ([mount(8)](https://man7.org/linux/man-pages/man8/mount.8.html)); NFS atime is server- and
cache-dependent. Decision: **touch on hit into the catalog**, coalesced in memory and flushed every 60 s (one UPSERT batch), so a hit
costs no disk write on the request path. The frame folder `os.utime` is dropped once the catalog is in (it costs a metadata write per
frame hit and is per-pod on the emptyDir anyway). Reconcile uses `max(atime, mtime)` only for untracked legacy files.

### 3.4 Policy and defaults

Budgets are per filesystem holding `cache_dir` (`statvfs`), recomputed each cycle.

| Setting (config `cache.*`, Admin-editable) | Default | Lab value (98 GB FS) |
|---|---|---|
| `max_total` cache cap | 20 % of FS size, max 200 GiB | 19.6 GB |
| `frames.max` | 2 GiB (unchanged); in containers `min(2 GiB, 0.66 × emptyDir sizeLimit)` | 2 GiB |
| `proxy.max` | 10 % of FS size | 9.8 GB |
| `signature.max` | 2 GiB | 2 GiB |
| `probe.max`, `index.max` | 256 MiB, 1 GiB (orphans + idle > 90 d otherwise) | - |
| idle grace before eviction | frames 10 min, proxy 2 h, signature/index 24 h | - |
| high watermark (start cleaning) | free < 15 % of FS | 14.7 GB |
| low watermark (stop) | free ≥ 20 % | 19.6 GB |
| emergency floor | free < max(5 %, 4 GiB) | 4.9 GB |
| period | every 10 min + on `put` signal (debounced 30 s) + daily reconcile 03:30 local | - |
| auto mode | `on` (`off`, `dry-run` selectable) | first lab run: `dry-run` |

Order of eviction in a cycle: (1) garbage, (2) orphans of every class, (3) classes over their own budget, LRU, (4) if still above the
high watermark or `max_total`: LRU across classes weighted by priority (score = idle seconds × bytes / rebuild-cost-weight; weights
frames 1, proxy 4, signature 16, probe 16, index 64), until the low watermark.

The watermarks sit **between** the capture floor (2 GiB, unchanged) and the `DISK_LOW` alarm (10 %): the cache gives space back
before Health alarms and long before captures are refused.

### 3.5 Emergency mode (free < floor)

* Idle grace drops to 2 min for frames and proxies, 1 h for others; pins and leases are **still honoured** (I3 is never relaxed).
* New cache writes are refused: proxy builds answer `503 "not enough disk space for a playback proxy"`; frame decodes are served from
  the decoder ring without writing to disk (`cache_only`/`folder=None` path already exists); index builds still run (small,
  indispensable) unless free < 1 GiB.
* Event `CACHE_EMERGENCY` (warning, notifications-routable), cleared with hysteresis when free ≥ low watermark.
* If eviction cannot reach the floor (everything leased/pinned or the space is used by non-cache data), the event says which category
  holds the space (from `diskusage`), e.g. "/tsanalyser/backups 37 GB is not managed by StreamInsight".

### 3.6 Manual controls (UI)

* **Admin > Maintenance**, new card "Media cache" (next to "Clean database"):
  * table per class: size, entries, oldest last access, re-use (hits / entries, 7 d), leased now, pinned, budget, rebuild cost hint
    ("rebuilt on demand in seconds/minutes");
  * per class "Clean..." and "Clean all cache...": opens a **dry-run preview** (`POST /api/cache/plan`): entries that would be removed
    (sorted, with source file name, size, last access), bytes freed, entries skipped and why (leased by "PQ job 1793..", pinned,
    within grace), what is rebuilt on demand. "Clean now" executes exactly that plan (`POST /api/cache/clean {plan_id}`); entries whose
    state changed since the plan (new lease, new access) are skipped and reported;
  * options: "older than N days", "orphans only", "include pinned" (off);
  * `results` class: separate "Remove results of deleted files..." with typed confirmation `DELETE`;
  * auto-clean settings (mode, budgets, watermarks) and the last 50 cleaner events.
* **Health > Disk usage band** (cycle 19): the `cache` category breakdown gains per-class labels (already `CACHE_LABELS`), plus
  "managed / reclaimable now" bytes and a "Manage" link to the Admin card. No destructive action on Health.
* **Inspector:** a "Pin" toggle on a file's proxy/index ("keep for comparisons").

### 3.7 Logging, events, metrics

* Events (structured log + `events` table): `cache.evict` (class, key, bytes, reason: budget|watermark|orphan|manual|emergency,
  actor), `cache.skip` summary per cycle, `cache.emergency.on/off`, `cache.reconcile`.
* Metrics (`/api/health` `cache` block, Prometheus in services): `cache_bytes{class}`, `cache_entries{class}`,
  `cache_hits_total{class}`, `cache_misses_total{class}`, `cache_evictions_total{class,reason}`, `cache_evicted_bytes_total{class}`,
  `cache_leases{kind}`, `cache_free_bytes`, `cache_mode` (normal/high/emergency), `cache_cleaner_last_run_ts`.

### 3.8 Container version

* **Ownership follows data ownership:** media-inspector owns `index/ hdr/ proxy/` and its pods' `frames/`; media-batch owns
  `media-jobs/ audio/ align/` of its PVC; pq-service owns its signature cache (if `PQ_SIG_CACHE_DIR` points into media-batch's or
  media-inspector's PVC, pq-service takes leases through the owner's API instead of writing the catalog itself).
* **Catalog + leases in the owner's Postgres schema** (`cache_entries`, `cache_leases`); leases from other pods work across processes
  and nodes; the serialising lock is a row lock / `pg_advisory_xact_lock(hash(class,key))`
  ([PostgreSQL advisory locks](https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS)).
* **Cleaner process:** a loop inside each owner's API deployment, leader-elected with `pg_try_advisory_lock` (one cleaner per owner
  cluster-wide; no new Deployment, no CronJob, no KEDA: it is not load-scaled work). Per-pod frame emptyDir: each media-inspector pod
  runs a **local** cleaner for its own frames (no catalog rows needed beyond in-memory leases; budget below `sizeLimit`, so the kubelet
  never evicts the pod).
* **Owner API (v1, additive):** `GET /v1/cache/usage`, `POST /v1/cache/plan`, `POST /v1/cache/clean {plan_id}`,
  `POST /v1/cache/pins`, `POST /v1/cache/leases` (+ renew/release). Backward compatible: new endpoints only; an owner without them is
  shown as "cache management unavailable (version x)".
* **health-service** orchestrates the Admin card like `DELETE /api/database`: fans out `usage`/`plan`/`clean` to owners (config
  `HS_CACHE_OWNERS`), one manual clean at a time (advisory lock), audit row in `maintenance_runs` before anything is deleted.
  node-agent unchanged (it already reports node disks; free-space watermarks use `statvfs` of the PVC mount inside the owner).
* **Decoder revision across pods:** add `cache.key_threads` (fixed, default 4) used in keys instead of `os.cpu_count()`-derived
  `DECODE_THREADS`, so pods share proxies/indexes (a one-time key change: existing entries become orphans and are swept, rebuilt on
  demand). Gated by question Q5.

### 3.9 Recommendation: auto + manual

**Auto** handles garbage, orphans, per-class budgets and watermarks continuously; **manual** is for the operator who wants space now,
the results class, and pins. Defaults as in 3.4. Why it cannot break a measurement:
measurement inputs and outputs are outside the allowlist (I1); everything evicted is deterministic and rebuilt on the next request (I2);
anything in use holds a lease that the evictor checks under the same lock that grants leases, and pins protect recent comparisons (I3);
removal is rename-to-trash, so a reader sees all-or-nothing (I4) and every miss path rebuilds (I5); the cleaner is idle-priority and
rate-limited (I6); and the cache stops writing before the capture floor, so it can no longer be the reason a capture or a metric write
fails (I7). The worst outcome of a wrong eviction is a slower request (re-decode, re-encode), never a wrong or missing measurement.

---

## 4. Trade-offs

| Decision | Chosen | Alternatives | Why |
|---|---|---|---|
| Access tracking | catalog touch-on-hit, batched | atime; per-file `utime` | atime unreliable (`relatime`/`noatime`, NFS); utime costs a metadata write per hit on NFS. Cost: a catalog to keep consistent (reconcile covers drift). |
| Catalog store | SQLite (monolith), Postgres (containers) | flock files; one big JSON index | flock over NFS depends on lock support of the RWX class; JSON index has no transactions. |
| In-use protection | leases + idle grace | refcounts in memory | in-memory refcounts do not cross processes/pods; grace covers holders without a lease (paused browser). |
| Delete | rename to `.trash`, background unlink | direct `rmtree` | atomic for readers, crash-safe (trash purged at start), I/O shaped. |
| Cleaner placement | inside each owner, leader-elected | central cache-janitor service; CronJob | owners know their keys and leases; no new component; CronJob cannot react to watermarks in minutes. |
| Results inside `cache_dir` | classify as `results`, manual only | move them out | moving is a data migration with path changes in two services; deferred (open item). |
| Proxy budget 10 % FS | yes | count-based; no budget | proxies are 80 % of the cache and rarely re-used (7/45). |

---

## 5. Work streams, ownership, versions

| WS | Scope | Files (exclusive) | Depends |
|---|---|---|---|
| W0 | Miss-safe readers: `frame_index` read in try/except -> rebuild; proxy `_serve_file` 404 -> UI re-requests the proxy; `ESTALE` handled as miss everywhere | `src/streamscope/media.py` (l.710-720, `_cache_get`, ProxyManager.status), `framealign.py` l.133-145, `monitor.py` l.2700-2715, `media_jobs.py` read paths, `static/app.js` (proxy player retry only) | - |
| W1 | `cachectl` library: classes, catalog (SQLite/PG backends), leases, pins, planner, evictor, trash, reconcile, metrics; stdlib only | `src/streamscope/cachectl.py` (new), `tests/cycle24/test_cachectl*.py` | W0 contract |
| W2 | Monolith integration: writers publish via catalog, readers acquire/touch, PQ/align/report/viewer leases and auto-pins; inline `_cache_prune` replaced by a signal; emergency write refusal | `media.py`, `framealign.py`, `pq.py`, `pq_jobs.py`, `pq_reports.py`, `pq_frames.py`, `alignment.py`, `media_jobs.py`, `worker.py` | W1 |
| W3 | Cleaner thread + API (`GET /api/cache`, `POST /api/cache/plan`, `/clean`, `/pins`, settings), config keys, events, `/api/health` `cache` block, `CACHE_EMERGENCY` | `app.py`, `health.py`, `config` example, `docs/cycle24-*` | W1 |
| W4 | UI: Admin > Maintenance "Media cache" card, Health band "Manage" link and reclaimable bytes, Inspector pin toggle | `static/index.html`, `static/app.js`, `static/styles.css` | W3 contract |
| W5 | Containers: vendored `cachectl` + PG backend in media-inspector, media-batch, pq-service (lease client); health-service orchestration; chart values (`cache.*`, frames budget vs `sizeLimit`) | `services/{media-inspector,media-batch,pq-service,health-service}/`, `deploy/<same>/` | W1-W3 |

Versions: monolith/legacy-core **0.17.0** (W0-W4); web-ui **1.4.0** (W4 vendored); media-inspector, media-batch, pq-service,
health-service **1.2.0** (chart minor bump each). W0 alone can ship as 0.16.3 if wanted (pure hardening).

---

## 6. Test plan

* **Unit (W1):** policy maths (watermarks, budgets, priority score); planner never lists non-allowlisted paths, symlinks, other
  `st_dev`; lease vs evict race with 16 threads + 4 processes hammering `acquire`/`evict` on the same keys for 60 s: assert no reader
  ever gets a partial file or `ENOENT` after a successful acquire; crash mid-evict (kill between rename and commit) -> reconcile restores
  consistency; trash purge at start; `noatime` tmpfs fixture proves access tracking does not use atime.
* **Unit (W0/W2):** delete each class entry between `is_file` and read: request returns the correct result (rebuilt). Proxy deleted
  during a Range sequence (not leased) -> UI rebuild path; leased -> evictor skips.
* **Stress (lab-like, local):** run a PQ job (both sources), an alignment job, an open Inspector session stepping frames, a proxy
  playback, and a report render, while the cleaner runs with `proxy.max=0, frames.max=0` and emergency mode forced: assert PQ result
  JSON identical to a run without cleaner (byte-equal scores), viewer frames' checksums identical, no 5xx, receivers' metric gaps 0.
* **Container (cluster tester):** 2 media-inspector pods + ScaledJob worker; evict from leader while another pod serves the same proxy;
  pod frames emptyDir stays < 66 % of `sizeLimit` under a 10-minute frame-stepping load (no eviction events); leader failover.
* **Lab verification (read-only first, then with user approval):** install 0.17.0 with `cache.mode=dry-run`; after 24 h read
  `/api/cache/plan` (expected: ~1.5 GB of proxies over the 9.8 GB budget, 79 MB legacy `alignment/`, 1 stray tmp, orphans); show the
  plan to the user; then switch to `on` and run one manual "Clean" of `garbage` + `orphans`, compare `df` and the Health band.

---

## 7. Questions (recommended defaults)

1. Budgets: cache cap 20 % of the filesystem, proxies 10 %, frames 2 GiB, watermarks 15 %/20 % free, floor max(5 %, 4 GiB)?
   **Default: yes** (on the lab the first run frees ~1.5 GB of least-recently-used proxies).
2. Lab rollout: 0.17.0 first in `dry-run` for 24 h, plan shown to you, then `on`? **Default: yes.**
3. Treat `pq-jobs/` and `media-jobs/` (PQ results, alignment/caption results and exports) as results: never auto-cleaned, manual only
   for files whose sources are gone, typed confirmation? **Default: yes.**
4. Remove the legacy `cache/alignment/*.npy` (79 MB, no writer in current code) and the stray 0-byte `*.tmp.mp4` in the first manual
   clean (listed in the dry run)? **Default: yes.**
5. Use a fixed `cache.key_threads` in cache keys instead of the CPU-derived `DECODE_THREADS` (pods and hosts then share caches; existing
   entries become orphans once and are rebuilt on demand)? **Default: yes, in 0.17.0.**

Out of scope but noted: `/tsanalyser/backups` (37 GB) and `deployment-backup-*` in the data dir (4.2 GB) are the largest reclaimable
space on the lab; they are upgrade backups, not cache, and are left to the operator (the Health band will name them).

## User answers (2026-11-22)

1. Limits: as proposed (cache 20 % of the disk, proxies 10 %, frames 2 GiB, clean from 15 % free up to 20 % free), and **all
   limits must be configurable** (Admin > Maintenance, stored server-side, validated, applied without restart).
2. Rollout: **clean right away** after the upgrade (no 24 h dry-run window); the dry-run preview stays available in the UI.
3. `pq-jobs/` and `media-jobs/` results: manual removal only, never by the auto cleaner.
4. First manual clean removes the old `alignment/*.npy` files and the stray empty `.tmp.mp4` (shown in the preview first).
5. (Not asked; recommended default taken) fixed thread count in cache keys so hosts and pods share entries; existing entries
   are rebuilt once.
