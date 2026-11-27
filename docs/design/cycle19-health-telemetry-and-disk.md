# Cycle 19: Health page, telemetry alert root cause and real disk usage

Status: design only (architect). No code changed. Baseline `main` 54ce6cf (streamscope 0.15.0, web-ui 1.2.0, health-service 1.0.1).
Lab inspected read-only on 2026-11-21 (GET `/api/health`, `/api/status`, `/api/streams/<id>/series`; `ssh` read-only
`journalctl`, `ls`, `du`, `md5sum`, `tar -t/-xO` from the 0.15.0 pre-upgrade backup). Nothing was written on the lab.

---

## Part A: "&lt;input&gt;: telemetry is incomplete."

### A.1 Where the message comes from

| Layer | Code | What it does |
|---|---|---|
| Receiver child | `src/streamscope/receiver.py` `TelemetryStore.emit` (l.44-48) | Child puts every event (`state` every 0.5 s, `metric` 1/s, `pid_metrics` 1/s, `alarm`, `scte35`, `analyze`) on `queue.Queue(maxsize=256)` (l.95). On `queue.Full` it increments `self.dropped`. **Lifetime counter, never reset while the child lives.** |
| Receiver child | `_receiver_main` l.160 | `state["telemetry_drops"] = store.dropped` in every state snapshot. Also copied into each metric row (`monitor.py` l.920) and stored in `metrics.telemetry_drops`. |
| Supervisor (parent) | `ProcessWorker.run` / `_event` | Reads the pipe; `_event` calls `self.store.metric/alarm/...` (SQLite, under the global `Store.lock`). `telemetry_error` is set on heartbeat timeout, receive-loop stall, or an exception. |
| API | `monitor.py` `MonitorManager.health()` l.1968-1998 | Copies `telemetry_drops` and `telemetry_error` into `receivers[]`. |
| Container API | `services/health-service/src/health_service/report.py` `receivers()` l.98-107 | Same copy, from KV `SOURCE_STATE` (probe-worker runs the unmodified baseline `receiver.py`, commit 1eab3b9). |
| UI | `src/streamscope/static/app.js` `loadHealth()` l.5536-5539 | `if (receiver.telemetry_drops \|\| receiver.telemetry_error) alerts.push(... 'telemetry is incomplete' ...)` and the receivers table shows `N updates lost`. |

### A.2 Live evidence (lab, 0.15.0, 2026-11-21 22:23 EST)

`GET /api/health?range=3600` receivers (all `status: running`, `telemetry_error: ""`, `restarts: 0`, `snapshot_age_s` < 0.6):

| input | type | telemetry_drops | | input | type | telemetry_drops |
|---|---|---|---|---|---|---|
| hallmark | srt | 8 | | NEWS1-SRT-DIRECT-BACKUP | srt | 1 |
| sports1 | udp | 1 | | APBIO-vDCM-PATCH-TEST | srt | 9 |
| hbo | udp | 4 | | SPORTS1-VVC | srt | 16 |
| tsn | udp | 2 | | hallmark-source | srt | 10 |
| SPORTS2 | udp | 3 | | cloud-gw-pkg-us-west | srt | 7 |
| la | udp | 5 | | **euronews** | udp | **0** |
| apbio-tsoverhttp | srt | 4 | | **RIST-TEST** | rist | **0** |
| NEWS1-SRT-DIRECT-MAIN | srt | 1 | | **cloud-gw-pkg-us-east** | srt | **0** |

The 13 inputs with a non-zero counter are exactly the 13 inputs named in the alert list. UDP, SRT and RIST inputs are on
both sides, so it is not an input-type or field-population issue. `telemetry_error` is empty everywhere.

History from `metrics.telemetry_drops` (`GET /api/streams/<id>/series`, 30 days):

* Every input was at 0 from 2026-10-23 (start of retention) until **2026-11-19 04:25:12-04:25:18 UTC (2026-11-18 23:25 EST)**,
  when all 13 counters jumped at the same second (SPORTS1-VVC 0 -> 16, sports1 0 -> 1, hallmark 0 -> 8 ...). It has not changed since
  (re-checked twice on 2026-11-21).
* SPORTS1-VVC has a **6 s hole in its 1 s metric rows** exactly there (04:25:12 -> 04:25:18): real metric samples were lost, not
  just state snapshots.
* The service started 2026-11-18 15:34 EST (0.15.0 upgrade); the event happened about 8 h later. No restart, no
  `RECEIVER_RESTART`, journal has no lines for the service between 23:05 and 23:45, `access_log` is `false` in
  `/etc/streamscope/config.json`, so the HTTP request that coincided cannot be identified.

### A.3 Root cause

1. **The alert condition is wrong (primary cause of what the user sees).** `telemetry_drops` is a lifetime counter of the
   receiver child. The UI treats `> 0` as a *current* problem, so one 1-minute incident on 2026-11-18 keeps 13 alerts on the
   page until each receiver child restarts. Same pattern as `socket_drops_total` vs `socket_drops_recent`, but the "recent"
   half was never built for telemetry drops. The receivers table text `N updates lost` is correct as a lifetime number but has
   no time context.
2. **The counted loss was real but one-off.** Each child buffers about 4 events/s (2 state + metric + pid_metrics, plus
   alarms) in a 256-slot queue, plus the 64 KiB pipe (about 10 state snapshots of ~5 KB). A drop therefore means the parent
   did not read that receiver's pipe for **about 60-70 s**. All 13 dropping in the same second means one shared stall: every
   supervisor thread blocks on the single `Store.lock` (`store.py`) because `_event` writes synchronously. Every Store read
   (`metric_series`, `alarm_list/summary/timeline/facets`, `host_series`, `health_events`, exports) holds the same lock. A
   measured example: `GET /api/streams/euronews/series?seconds=2592000` took **10.6 s** on the 6.2 GB database (plus 0.55 GB
   WAL), all of it under `Store.lock`, during which no receiver's metrics can be written. A few such requests in a row (for
   example the Bitrate or Alarms page on a 30-day range for several inputs) block intake for over a minute. The three inputs
   with 0 drops have the lowest event rate and their queues did not fill. This trigger is **inferred, not proven** (no access
   log).
3. **Not a regression.** `receiver.py` in the 0.14.0 runtime (`/tsanalyser/backups/streamscope-before-0.15.0-*/runtime.tar.gz`)
   has the same md5 (`eebc1820...`) as 0.15.0 and the repo; the alert line exists in 0.14.0 `app.js` (l.5484) and dates from
   commit d3886a4 (0.9.6, 2026-10-27). The deployed `receiver.py`, `health.py`, `monitor.py`, `app.js` are byte-identical to
   `./src`. 0.14.0 would have shown the same alert after the same stall; the upgrade restart only reset the counters.
4. **Not a timing/startup issue**: the jump is 8 h after start and the counters were 0 through startup.

My own read-only checks (two 30-day series queries) did not change any counter (verified before and after).

### A.4 Fix (both runtimes)

**A-fix-1: "recent loss" semantics (required).** A pure tracker turns the lifetime counter into "lost in the last
`TELEMETRY_RECENT_S` (default 600 s)" plus "last loss at".

New class in `src/streamscope/health.py`:

```python
class TelemetryLossTracker:
    """Per input: lifetime telemetry_drops -> drops in the last `window_s` and time of the last increase."""
    def __init__(self, window_s: float = 600.0): ...
    def observe(self, rows: list[dict], now: float) -> None:
        # per id: first sighting -> baseline (if > 0: last_at=None, i.e. "before observation", not recent);
        # value > previous -> append (now, delta), last_at = now;
        # value < previous -> the child restarted: baseline = value (value > 0 counts as a new delta);
        # ids no longer present are forgotten.
    def recent(self, input_id: str, now: float) -> int: ...     # sum of deltas with t >= now - window_s
    def last_at(self, input_id: str) -> float | None: ...
```

Monolith wiring:

* `HealthSampler.__init__(paths, store=None, receivers=None)`: new optional callback returning the current receiver rows;
  `HealthSampler._run` calls `self.telemetry.observe(receivers(), now)` every 5 s; `_detect` adds per input
  `self._counter(f"TELEMETRY_LOSS:{id}", delta, "warning", "receiver", "{id}: {count} receiver update(s) lost; StreamInsight did not read the receiver's telemetry in time")`
  (existing 60 s coalescing, `EVENT_INTERVAL_S`). This also leaves a permanent trace in the event log, which was missing for
  the 2026-11-18 incident.
* `MonitorManager.__init__` (`monitor.py` l.1717): pass `receivers=lambda: self.streams()`.
* `MonitorManager.health()` (`monitor.py` l.1980-1997): each receiver row gets
  `telemetry_drops_recent: int` and `telemetry_drops_last_at: float | null`; the top level gets `telemetry_window_s: 600`.
  `telemetry_drops` is unchanged (lifetime, backward compatible).
* `notify.py` `HEALTH`: add `"TELEMETRY_LOSS": "Receiver telemetry lost"` (label only; not in `STATEFUL_HEALTH`).
  notification-service needs no change: `HEALTH.get(base, base.replace("_"," ").capitalize())` already labels unknown codes.

Container wiring (health-service 1.1.0):

* Vendor the tracker byte-identically as `services/health-service/src/health_service/telemetry_vendored.py` (test compares
  bytes with the class block of `health.py`, as for `rules_vendored.py`).
* `report.receivers()`: same two new row fields; `ctx` holds one tracker per replica, updated in `ctx.receivers_inputs(rows)`
  on every request and on the leader in `Runtime.periodic()` (5 s). The leader's `Engine.process_cluster` emits
  `TELEMETRY_LOSS:<id>` with the same coalescing (`_counter` in `rules_vendored.py`).
* Deviation: a replica started after an increase sees the counter as a baseline (`last_at = null`, not recent). The event
  from the leader keeps the history. probe-worker is **not** touched (it runs the baseline `receiver.py`; the field it
  publishes keeps its meaning).

UI (`app.js` `loadHealth()`), via a new pure function so it can be unit-tested:

```js
function healthAlerts(h, nowS) { ... }   // returns the array of alert strings; loadHealth() renders it
```

* Receiver telemetry rule: `const lost = r.telemetry_drops_recent ?? r.telemetry_drops;` (the `??` keeps the old behaviour
  against an old server); alert only if `lost > 0 || r.telemetry_error`. Text:
  `"<id>: <lost> receiver update(s) lost in the last 10 min (telemetry incomplete)"` or `"<id>: telemetry error (<error>)"`.
* Receivers table, last column: `ok` | `ok · 16 lost earlier (last 23:25)` (muted) | `16 lost · last 23:25` (amber when
  recent) | the error text (red). `fmtTime(r.telemetry_drops_last_at)`.

**A-fix-2: make the stall itself unlikely (recommended, separate work stream, question Q2).** In `store.py`:

* Open a second SQLite connection for reads (`sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)`,
  own `read_lock`); move the long read methods (`metric_series`, `bitrate_series`, `pid_rows`, `srt_history`,
  `alarm_list/summary/timeline/facets`, `host_series`, `health_events`, `scte35*` reads) to it. WAL allows readers and the
  writer concurrently, so a 10 s report no longer blocks receiver intake. Writes and `clean`/`VACUUM` stay on `self.lock`.
* `receiver.py` `TelemetryStore.emit`: when the queue is full and the event is `state`, do not count it (a newer state
  supersedes it); count `metric`/`alarm`/`scte35`/`pid_metrics` losses only. Optional: `dropped_by_kind`.
* Containers: legacy-core (monolith image) gets this automatically; probe-worker's `ProbeStore` publishes to NATS, so it does
  not have the SQLite lock problem and stays on its baseline.

### A.5 Tests that would have caught it

| Test | File | Asserts |
|---|---|---|
| Tracker unit | `tests/cycle19/test_telemetry_tracker.py` | increase -> recent = delta, `last_at` = now; after `window_s` recent = 0 but lifetime kept; decrease (restart) rebaselines; first sighting > 0 is not recent; unknown id forgotten. |
| Manager wiring | same | fake `streams()` with `telemetry_drops` 0 -> 5 -> 5: `health()` rows give 5 then 0 after the window (monkeypatched clock); one `TELEMETRY_LOSS` event per 60 s. |
| UI rule (node) | `tests/cycle19/test_health_alerts.py` | Runs `healthAlerts()` extracted from `app.js` with `node`: lifetime 16 / recent 0 -> **no** alert (the lab case); recent 3 -> alert; old payload without the field -> old behaviour. |
| Overflow integration | `tests/cycle19/test_telemetry_overflow.py` | Real `ProcessWorker` with a stub source, queue `maxsize` patched to 8, `Store.lock` held for 3 s (stands in for the 65 s production stall) -> drops > 0, `TELEMETRY_LOSS` event logged, recent alert set, then cleared after a shortened window (2 s). |
| A-fix-2 | `tests/cycle19/test_store_readers.py` | a reader blocked in `metric_series` (slow function via `create_function`) does not block `Store.metric()` (< 100 ms). |
| health-service | `services/health-service/tests/test_telemetry.py` | vendored bytes equal; `report.receivers` new fields; leader emits the event. |

---

## Part B: real disk utilisation per category

### B.1 What the page shows now and why it is useless

`HealthSampler.collect()` (`health.py` l.303-318) calls `psutil.disk_usage()` on four paths
(`MonitorManager.__init__` l.1717-1723: Captures, Uploads, Database parent, Cache). All four are on `/dev/sdb1` mounted at
`/tsanalyser`, so the table repeats the filesystem numbers four times (total 105.1 GB, free 26.5 GB, 73.4 %).

What actually uses that filesystem (lab, `du -x -s -b`, 2026-11-21, read-only):

| Consumer | Path | Size |
|---|---|---|
| **Pre-upgrade backups (root 0700, not readable by user `streamscope`)** | `/tsanalyser/backups` (17 dirs, ~2.2-2.5 GB each) | **32.9 GB** |
| Media cache | `.../streamscope/cache` (proxy 12.1 GB, frames 2.13 GB, alignment 82 MB, media-jobs 56 MB, index 13 MB, audio, pq-jobs, hdr) | 14.4 GB |
| Uploads | `.../streamscope/uploads` | 8.6 GB |
| SQLite database | `streamscope.db` 6.25 GB + `-wal` 0.55 GB + `-shm` 1 MB | 6.8 GB |
| Old deployment backups in the data dir | `.../streamscope/deployment-backup-2026102*` (5 dirs) | 4.4 GB |
| Captures | `.../streamscope/captures` | 2.1 GB |
| PQ files | `.../streamscope/pq` (references 1.57 GB, outputs 0.14 GB) | 1.7 GB |
| Release / staging dirs | `/tsanalyser/streaminsight-*`, `ffmpeg-9.0-stage` | ~2.5 GB |
| Stress-test leftovers | `.../streamscope/{real-tsn,receiver}-stress-090-*` | 0.28 GB |

Total entries on the whole filesystem: 14,392 (a full walk took 16 ms with `find`), so a scan is cheap on the lab; captures
can grow to many large files, which a stat-based walk handles in O(entries), not O(bytes).

### B.2 Design (monolith)

**New module `src/streamscope/diskusage.py`** (pure, stdlib only, also runnable as `python -m streamscope.diskusage`):

```python
def scan(spec: dict, deadline_s: float, max_entries: int) -> dict:
    """spec = {"categories": [{"key","label","path","kind": "dir"|"files","files": [...],"breakdown": bool}], ...}"""
```

* One iterative `os.scandir` walk per category root; no symlink following; **does not cross mount points** (`st_dev` of the
  root); **nested roots are owned by the most specific category** (the data directory walk skips `captures/`, `cache/`,
  `pq/`, `uploads/` and the database files, so "Other in data directory" is the remainder, never double counted).
* Size = allocated bytes `st_blocks * 512` (what `du` and `df` count) plus apparent `st_size` sum; hard links counted once
  per `(st_dev, st_ino)` when `st_nlink > 1`.
* `breakdown: true` returns the immediate children sizes (top 8 + "other") for Cache, PQ and Other-in-data-dir.
* Bounded: stops at `deadline_s` or `max_entries` and returns what it has with `complete: false` (the UI shows "≥").
  Permission errors are counted (`unreadable`) and flag the category, never fail the scan.
* `kind: "files"` categories (the database) are a plain `os.stat` of the listed files, no walk.

**Runner `StorageScanner` in `health.py`** (thread `storage-scan`, owned by `HealthSampler`):

* Every `storage_scan_interval_s` (default **300**, first run 30 s after start) it runs
  `[sys.executable, "-m", "streamscope.diskusage"]` with the spec on stdin, `subprocess.run(timeout=timeout+10)`.
  The child calls `os.nice(19)` and, if `ionice` exists, the runner prefixes `ionice -c 3`. **A subprocess, not a thread**:
  it keeps the walk off the GIL the receiver supervisors need (Part A), gives it idle I/O priority, and a hung NFS walk can
  be killed. Timeout default **60 s**, `max_entries` default **2,000,000**.
* Database files are re-stat'ed on every 5 s health sample (cheap, live), the rest comes from the last scan.
* Filesystems: for every category root, `os.stat(path).st_dev` groups categories; one `psutil.disk_usage` per group;
  mount point and fstype from `psutil.disk_partitions(all=False)` matched by `st_dev` of the mount point.
* `Not attributed` per filesystem = `used_bytes - sum(category bytes on it)` (clamped at 0). On the lab this is about
  34 GB (backups, releases, OS) and is the honest answer for paths the service user cannot read.
* Config keys (all optional, `config.json`): `storage_scan_interval_s`, `storage_scan_timeout_s`,
  `storage_scan_max_entries`, `storage_extra_paths: [{"label": "Backups", "path": "/tsanalyser/backups"}]` (extra
  categories, e.g. backups if the operator grants read access; unreadable -> shown with "no read access").

Default categories (built in `MonitorManager.__init__`, same place as today's four paths):

| key | label | source | breakdown |
|---|---|---|---|
| `captures` | Captures | `capture_dir` | no |
| `uploads` | Uploads | `upload_dir` | no |
| `media:<n>` | Media folder `<name>` | each `media_dirs` entry | no |
| `pq` | PQ files | `pq_dir` or `<db parent>/pq` (same expression as `app.py` l.776) | yes (references, outputs) |
| `cache` | Media cache | `cache_dir` | yes (proxy "MP4 proxies", frames "Decoded frames", alignment, media-jobs, index "Frame indexes", audio, pq-jobs, hdr) |
| `database` | Database | `database`, `-wal`, `-shm` (`kind: files`) | yes (main, WAL, shared memory) |
| `access_log` | Access log | `access_log` if it is a path | no |
| `data_other` | Other in data directory | `<db parent>` minus the above | yes (top 8) |
| `extra:<n>` | from `storage_extra_paths` | | yes |

Journald and `/var/log` are on the root filesystem and outside StreamInsight; not scanned (the root filesystem is not a
StreamInsight path; node-agent's existing node disk row covers it in the cluster).

**API contract (additive; `disks` stays exactly as is because DISK_LOW rules, notifications and health-service depend on
it).** New top-level key in `GET /api/health`:

```json
"storage": {
  "state": "ok | pending | scanning | error", "error": "",
  "scanned_at": 1795317000.1, "duration_s": 0.21, "entries": 14392, "complete": true, "interval_s": 300,
  "app_bytes": 38912000000,
  "filesystems": [{"id": "fs:2065", "mount": "/tsanalyser", "fstype": "ext4", "total_bytes": 105088212992,
                   "used_bytes": 73200000000, "free_bytes": 26524762112, "reserved_bytes": 5363000000,
                   "used_percent": 73.4, "attributed_bytes": 38912000000, "other_bytes": 34288000000,
                   "categories": ["captures", "uploads", "pq", "cache", "database", "data_other"]}],
  "categories": [{"key": "cache", "label": "Media cache", "path": "/tsanalyser/lib/streamscope/cache", "fs": "fs:2065",
                  "bytes": 14381017421, "apparent_bytes": 14300000000, "files": 4100, "complete": true,
                  "unreadable": 0, "live": false, "share_fs_percent": 13.7, "share_app_percent": 37.0,
                  "children": [{"name": "proxy", "label": "MP4 proxies", "bytes": 12097883430}]}]
}
```

`share_fs_percent = bytes / filesystem total_bytes`; `share_app_percent = bytes / app_bytes` (sum of StreamInsight
categories, all filesystems, excluding `extra:*`). Contract rules: fields are only added; an old UI ignores `storage`; a new
UI falls back to the old `disks` table when `storage` is absent (old health-service or old monolith).

### B.3 Design (containers)

The same UI reads the same `storage` key from health-service (owner of `/api/health`, migration plan section 4 row 14).

* health-service 1.1.0 vendors `diskusage.py` byte-identically (`diskusage_vendored.py`, bytes test). **Only the Lease
  leader scans** (`Runtime.periodic()` starts the subprocess when the interval is due); result is stored in a new table
  `health.storage_report(id text primary key, at timestamptz, body jsonb)` (migrate Job, schema version +1); every replica
  reads it (30 s in-memory cache) when building `/api/health` and `/v1/health`. Defaults for NFS: interval **900 s**, timeout
  **120 s**.
* Chart `deploy/health-service` 0.2.0: mount `si-media` **once, read-only, at its root** (`/mnt/si-media`) instead of the
  two subPaths, so captures, uploads and pq are categories of one PVC; keep `media-inspector-cache` read-only. New values
  block `storage.categories: [{key,label,mount,subdir,breakdown}]` with defaults for captures, uploads, pq, inspector cache.
  `disks` (statvfs table, HS_DISKS) unchanged, but its mounts move to the new root mount (logical paths unchanged).
* Filesystems = PVCs, grouped by `st_dev` (two subPaths of one NFS export report the same share, as today). `id` is
  `pvc:<claim>`; an NFS share reports the whole export's size, which the UI labels "NFS share" (`fstype` `nfs4`).
* Non-mounted stores, reported without a walk:
  * PostgreSQL: `pg_database_size(current_database())` plus per-schema `sum(pg_total_relation_size(oid))` grouped by
    `pg_namespace` (needs only CONNECT, which the health role has). Category `postgres` with schema children.
  * NATS JetStream: `$JS.API.INFO` account info `storage` bytes and `limits.max_storage` (health-service already has a NATS
    connection, `natsio.py`). Category `jetstream`.
  * legacy-core data PVC (`legacy-core-data`, local-path RWO) and `media-batch-data` are not mountable by health-service
    (RWO on another pod). Not shown in 1.1.0; legacy-core's own `/api/health` (monolith code) shows them when opened
    directly. Listed as a known gap.
* node-agent: unchanged (its node disk rows stay in `disks`).

### B.4 UI (Health page, "Disk space" band)

`index.html` l.284-300 (`<section class="health-band">` with `<h2>Disk space</h2>` and `#health-disks`) is replaced by:

```html
<section class="health-band" id="health-storage-band">
  <h2>Disk usage</h2>
  <p class="hint-text" id="health-storage-meta"></p>            <!-- "Sizes from a scan 3 min ago (0.2 s, 14,392 files); next in 2 min" -->
  <div id="health-filesystems"></div>                         <!-- one card per filesystem: stacked bar + legend -->
  <div class="table-wrap"><table>
    <thead><tr><th>Category</th><th>Path</th><th class="num">Size</th><th class="num">Files</th>
      <th>Share of disk</th><th class="num">Share of StreamInsight data</th></tr></thead>
    <tbody id="health-storage"></tbody>
  </table></div>
  <details id="health-disks-legacy"><summary>Configured paths (free space)</summary>
    <div class="table-wrap"><table>…existing thead…<tbody id="health-disks"></tbody></table></div>
  </details>
</section>
```

* Filesystem card: `"/tsanalyser · ext4 · 105.1 GB"`, a horizontal stacked bar (one segment per category, then
  "Not attributed", then free; reserved shown as a hatched tail), and a line
  `Used 73.2 GB (73.4%) · Free 26.5 GB · StreamInsight data 38.9 GB · Other 34.3 GB`. The bar is HTML `div`s with
  `title` tooltips and a text legend (no canvas, readable by screen readers).
* Table rows grouped by filesystem; categories with `children` are expandable (`<details>` row) showing the breakdown;
  incomplete scans prefix `≥`; `unreadable > 0` shows "partly unreadable"; the "Not attributed" row has the hint
  "files outside StreamInsight's data paths or not readable by the service (OS, backups, releases)".
* Summary stat "Minimum disk free" unchanged (it uses `disks`); low-space alerts unchanged.
* New pure functions in `app.js`: `storageModel(storage)` (rows, segments, shares, fallbacks) and `renderStorage(h)`
  called from `loadHealth()` in place of the `$('#health-disks').innerHTML = …` block (which moves into the `<details>`).
* `styles.css`: `.storage-fs`, `.storage-bar`, `.storage-seg`, `.storage-seg.other`, `.storage-seg.free`,
  `.storage-legend`, `.storage-child`. Segment colours are new tokens `--disk-1` … `--disk-8`, `--disk-other`,
  `--disk-free` defined in the light block **and** the dark block (`docs/ui-theme.md` rules; no literal colours).

### B.5 Performance and safety

* Walk cost is O(entries): ~14k entries on the lab (< 0.5 s in Python). 2 M entries take roughly 20-40 s on local disk and
  are cut at the 60 s timeout with `complete: false`.
* Runs at nice 19 / idle I/O class in its own process; the health thread never blocks on it (it keeps the last result).
* Read-only: `os.scandir`/`os.stat` only; never opens file contents; `-x` style (no crossing mounts) and no symlink follow,
  so a symlink to `/` cannot explode the scan.
* No database writes in the monolith (result kept in memory; lost on restart, recomputed after 30 s).

---

## Work streams and file ownership

| WS | Scope | Files | Depends on |
|---|---|---|---|
| WS1 | Telemetry recent semantics (A-fix-1), monolith | `src/streamscope/health.py` (`TelemetryLossTracker`, `HealthSampler.__init__/_run/_detect`), `src/streamscope/monitor.py` (`MonitorManager.__init__` l.1717, `health()` l.1968), `src/streamscope/notify.py` (`HEALTH`) | - |
| WS2 | Storage scan, monolith | new `src/streamscope/diskusage.py`; `health.py` (`StorageScanner`, `collect()`, `report()` adds `storage`); `monitor.py` (category list in `MonitorManager.__init__`) | - (WS1 and WS2 both edit `health.py`/`monitor.py`: same coder, WS1 first) |
| WS3 | UI | `index.html` (Health "Disk space" band l.284-300 only), `app.js` (`loadHealth()` alert block l.5517-5544, receivers table l.5596-5601, disks block l.5559-5565; new `healthAlerts`, `storageModel`, `renderStorage`), `styles.css` (new `.storage-*` rules and `--disk-*` tokens in both theme blocks) | WS1, WS2 contracts |
| WS4 | Store read connection (A-fix-2, if Q2 = yes) | `src/streamscope/store.py`, `src/streamscope/receiver.py` (`TelemetryStore.emit` only) | - |
| WS5 | health-service 1.1.0 | `services/health-service/src/health_service/{telemetry_vendored.py,diskusage_vendored.py,report.py,api.py,runtime.py,engine.py,rules_vendored.py,store.py,schema.py}`, migration, `deploy/health-service/*` | WS1, WS2 merged (vendored bytes) |
| WS6 | Tests | `tests/cycle19/**`, `services/health-service/tests/**` | all |

Parallel-design coordination (index.html/app.js/styles.css): this cycle touches only the Health view: the "Disk space"
band, `loadHealth()` and the receivers row template, plus new `.storage-*` CSS. It does not touch the Health summary tiles,
charts, events table, network table or any other page. If the parallel "Health page" design also rewrites `loadHealth()`,
merge this cycle's `healthAlerts()` extraction first.

## Versions

| Component | From | To | Why |
|---|---|---|---|
| streamscope (monolith, `pyproject.toml`) | 0.15.0 | **0.16.0** | new API fields, storage scan, event code |
| legacy-core image / chart appVersion | 0.15.0 (chart 0.1.0) | 0.16.0 (chart 0.1.1) | monolith image |
| web-ui | 1.2.0 (chart 0.2.0) | **1.3.0** (chart 0.2.1, appVersion only; no new static files) | byte-identical `src/streamscope/static` |
| health-service | 1.0.1 (chart 0.1.1) | **1.1.0** (chart 0.2.0) | new fields, storage report table, si-media root mount |
| probe-worker, node-agent, notification-service, others | unchanged | | |

If another parallel cycle also bumps the monolith, the main session assigns the final number.

## Test plan

Offline (`PYTHONPATH=src:tests python3 -m unittest discover tests/cycle19`):

* A tests in A.5.
* `test_diskusage.py`: temp tree with nested category roots (no double count), hard link counted once, symlink loop not
  followed, a bind/tmpfs mount not crossed (skipped on macOS), unreadable dir counted, deadline -> `complete: false` with a
  lower bound, `max_entries` cut, sparse file (allocated < apparent), database `kind: files`.
* `test_storage_report.py`: grouping by `st_dev`, `other_bytes` clamp, shares, JSON contract keys, `disks` unchanged
  (golden of today's keys), subprocess timeout -> `state: error` with the previous result kept.
* `test_health_ui.py` (static + node): `storageModel()` on the lab-shaped fixture (numbers of B.1) gives one filesystem, 7
  rows, "Not attributed" ~34 GB; fallback to `disks` when `storage` missing; `healthAlerts()` cases; `--disk-*` tokens
  defined in light and dark; no literal colours (reuse the `tests/ui-theme` checks).
* Screenshot tests (`tests/cycle19/ui/run_local.py`, like `tests/cycle17/ui`): real monolith on 127.0.0.1 with a temp data
  dir filled with sparse files (captures 2 GB, cache/proxy 12 GB apparent...) and a fake stream payload; shots of the Health
  page in light and dark: `01-storage-light.png`, `02-storage-dark.png`, `03-alerts-recent-loss-dark.png`,
  `04-receivers-lost-earlier-light.png`, `05-storage-incomplete-dark.png`, mobile width 375 px.
* health-service unit tests: vendored bytes, leader-only scan, PG schema sizes with a fake cursor, JetStream info fake,
  replica reads stored report, helm template renders the root mount.

Lab verification (after the user approves an upgrade of 192.0.2.159 to 0.16.0; nothing done now):

1. `GET /api/health`: every receiver has `telemetry_drops_recent: 0`; no "telemetry is incomplete" alert; receivers table
   `ok`. (Note: the upgrade restart alone resets the counters, so step 2 is the real check.)
2. Induce a short loss on a **local** instance only (WS1 overflow test); on the lab, check the event log shows no
   `TELEMETRY_LOSS` in normal operation over 24 h.
3. `storage`: categories within 2 % of a `du -x -s -b` taken at the same time (B.1 values), `scanned_at` advancing every
   ~300 s, `duration_s` < 2 s, `complete: true`; "Not attributed" ~= df used - sum.
4. During a scan: receivers `sample_interval_s` stays ~1.0 and `telemetry_drops` does not move; host CPU peak unchanged.
5. If A-fix-2 shipped: a 30-day series request (10 s) while watching that metric rows have no gaps.
6. Cluster (deployer + tester): health-service 1.1.0 `/api/health` has `storage` with `pvc:si-media` (captures, uploads, pq),
   `pvc:media-inspector-cache`, `postgres` schemas and `jetstream`; only the leader runs scans (logs); rollback to 1.0.1
   leaves the UI on the old table.

## Trade-offs

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Telemetry alert semantics | Server-side "recent" window + event | UI-only diff between polls | UI state is lost on reload and differs per browser; the server also writes the event history that was missing. |
| Tracker location | Aggregation layer (HealthSampler / health-service) | Receiver child or probe-worker | probe-worker runs a frozen baseline; one place covers both runtimes. Cost: per-replica tracker in health-service. |
| Disk sizes | Periodic bounded walk in a subprocess | inotify / incremental accounting in every writer | Many writers (recorder, uploads, cache, PQ, operators by hand); incremental accounting drifts and needs code in each. Walk is simple and cheap at current sizes. |
| Subprocess vs thread | Subprocess at nice 19 / idle I/O | Thread | Avoids GIL contention with receiver supervisors (the very path Part A shows is sensitive); killable on hung NFS. |
| Unreadable paths | Residual "Not attributed" | Run scan as root / setuid helper | The service runs as `streamscope` with `ProtectSystem=strict`; escalating privileges for a statistic is not worth it. Operators can grant read access and add `storage_extra_paths`. |
| `disks` key | Kept unchanged | Replace with deduplicated list | DISK_LOW rules and notifications key on `DISK_LOW:<label>`; changing it would re-key alarms. |
| Container scan | Leader only, result in PG | Every replica / node-agent | NFS walk once per interval; node-agent sees hostPaths, not PVC content on NFS. |

## Could not determine

* Which request or job caused the ~65 s intake stall at 2026-11-19 04:24-04:25 UTC: `access_log` is off and the journal is
  empty for that window. The `Store.lock` contention path is shown by code and by the 10.6 s measured hold, not proven for
  that minute.
* Container behaviour live: the cluster was cleaned after release 1.0 (memory note); health-service code was read, not run.
* Exact `reserved_bytes` on the lab (ext4 reserve ~5 % inferred from df: total 105.1 GB vs used+avail).

## Questions (with recommended defaults)

1. Recent-loss window for the telemetry alert: **default 10 minutes**.
2. Include A-fix-2 (separate read connection in `store.py`, uncounted superseded `state` drops) in 0.16.0? **Default: yes,
   as its own work stream WS4 with its own tests**; it removes the cause, not only the symptom.
3. `/tsanalyser/backups` is 32.9 GB (17 pre-upgrade backups, the largest consumer, ~31 % of the disk) and unreadable by the
   service. **Default: show it as "Not attributed" and document `storage_extra_paths`; pruning or granting read access is a
   host operation for you to decide** (not done by this cycle).
4. Scan interval: **default 5 min on the monolith, 15 min in the cluster (NFS), timeouts 60 s / 120 s**.
5. Log `TELEMETRY_LOSS` warning events (coalesced per input per 60 s) so they can be routed to notifications? **Default: yes.**
6. Show PostgreSQL and JetStream sizes on the cluster Health page in this cycle? **Default: yes (cheap queries, no new RBAC);
   legacy-core-data and media-batch-data PVCs stay a known gap.**
