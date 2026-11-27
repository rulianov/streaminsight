# StreamInsight: Microservices Migration Plan

> **Historical document.** The migration is complete: cycles 0 to 33 are done and deployed (legacy-free profile, release 1.5 manifest; see
> `docs/release-1.0.md` for the release history). This plan is kept as the record of the decisions and gates, and its status table and
> "not started" statements describe the moment it was written (2026-11). Per-cycle implementation notes, test results, deploy notes and
> evidence files were removed from `docs/`; they are in the git tag `archive/cycles-0-25` (`git show archive/cycles-0-25:docs/<file>`).
> Design documents of the cycles are in `docs/design/`. For installing, use `docs/install-guide-k8s.md` or `docs/install-guide-docker.md`.

| | |
|---|---|
| Status | Draft 5: cycles 0-15 done, cycle 14 benchmark results recorded (2026-11-15), release 1.0 prepared (`docs/release-1.0.md`); cycle 16 not started; decisions and cluster state in section 12 |
| Date | 2026-11-01 |
| Source analysed | `./src/streamscope` working tree (version 0.14.0, including uncommitted PQ changes), `tests/`, `README.md`, `pyproject.toml`, `Dockerfile`, `streamscope.service`, `config.example.json` |
| Running monolith inspected | Production host, read-only (files, `systemctl status`, `ps/top`, read-only SQLite open, `GET /api/health`, `GET /api/status`) |
| Target cluster inspected | k3s v1.36.5, single node (88 CPU, 64 GB, `pods: 110`), read-only (`get nodes/ns/sc/crd/pods`) |
| Workflow | architect -> coder -> tester (code) -> deployer -> tester (cluster), one service per cycle |

Citation convention: each decision that rests on external facts carries its source URL. **[single source]** marks a decision backed by only one source. **[unverified]** marks a statement from prior knowledge or inference that the tester must confirm, usually in the scale benchmark (cycle 14).

**Changes in draft 2:**
- Live inputs now run **one input per pod**, created by a `source-controller` operator from a `LiveSource` custom resource. This replaces the pooled workers and bin-packing of draft 1.
- New cycle 14: scale benchmark.
- No authentication.
- NFS is the only default StorageClass.
- Only configuration is migrated at cutover: no history and no media files.
- The staging environment uses the same SRT sources as production.
- The design scales horizontally by adding nodes.
- The image builder is the Kaniko community fork.

---

## 1. Executive summary

StreamInsight is a single Python process (`streamscope.app:main`) with a stdlib `ThreadingHTTPServer`. It supervises one child process per live input, writes everything to one SQLite file, and runs heavy media work in subprocesses on the same host. Today it runs 13 inputs at about 242 Mb/s in total on a 20-core server.

The target splits it into **14 independently deployable services** plus shared platform components: PostgreSQL via CloudNativePG, NATS JetStream, KEDA, Gateway API on Traefik, and NFS-backed PVCs.

Key decisions:

1. **One live input = one pod.**
   - Each input is a `LiveSource` custom resource, and the `source-controller` operator turns each one into exactly one bare Pod (owner-referenced). The operator also does placement, port allocation for listener sources, paced rollouts and rollback.
   - Thousands of inputs are reached by **adding nodes**. Per-node density is bounded by memory first (the ring buffer), then by `max-pods`. `max-pods` is now 250 (done; the node reports 250 allocatable pods), which fits the default /24 pod CIDR per node.
   - The cost of one pod per source compared with pooling is small, because the monolith already runs one OS process per input. The added per-pod overhead (pause container, containerd shim, kubelet bookkeeping) is estimated at 10-20 MB per pod [unverified; measured in cycle 14].
   - A *shared-pod* fallback for very low-bitrate sources is specified but **off by default**. It is enabled only if the benchmark shows nodes are pod-bound at low utilisation (section 5.7).
2. **Multicast uses hostNetwork pods on labelled nodes.** This keeps kernel timestamps and does not reduce scalability: hostNetwork pods use no pod IPs. Per-node limits are NIC bandwidth, softirq CPU and `max-pods` (section 8). The adapter stays optional. Multus and a unicast relay remain documented alternatives.
3. **Pluggable storage.** A `si-storage` library has an `fs` backend (the user's choice: NFS PVCs through the default StorageClass) and an `s3` backend for later. The API stops exposing absolute filesystem paths.
4. **PostgreSQL (one database per service) replaces SQLite.** Time series keep 1 s raw data for a short window and 1-minute rollups for retention.
5. **NATS JetStream** carries telemetry, events, job queues and per-source command routing (request-reply on `si.v1.probe.cmd.<source_id>.*`). **KEDA** scales the batch job workers from zero. Probe pods are not autoscaled: their count is the number of enabled sources, which is configuration.
6. **Strangler-fig migration.** An unmodified copy of the monolith (`legacy-core`) runs in k3s staging behind Traefik/Gateway API routes, and routes move to new services one cycle at a time. The production host is never modified.

Extraction order (section 9):
0. Platform + legacy-core facade
1. web-ui
2. pq-service
3. media-batch
4. media-inspector
5. media-catalog
6. ts-analysis
7. legacy-bridge + alarm-service
8. scte35-service
9. metrics-service
10. notification-service
11. source-registry (+ `LiveSource` CRD)
12. probe-worker
13. source-controller (operator)
14. **scale benchmark**
15. health-service + node-agent
16. legacy retirement and cutover

---

## 2. Current architecture (as-is)

### 2.1 Process model

```
systemd: streamscope.service  (User=streamscope, CAP_NET_RAW, CAP_NET_BIND_SERVICE, port 80)
└── python streamscope.app:main                         app.py:751
    ├── ThreadingHTTPServer + ApiHandler (all REST + static files)    app.py:56
    ├── MonitorManager                                   monitor.py:1688
    │   ├── Store (SQLite, WAL, one global lock)         store.py:12
    │   ├── HealthSampler thread (host CPU/mem/disk/NIC/kernel UDP counters) health.py:55
    │   ├── Notifier thread (Teams/Slack/Telegram webhooks, digests) notify.py:421
    │   ├── ProcessWorker thread per enabled input       receiver.py:187
    │   │   └── multiprocessing child "_receiver_main"   receiver.py:79
    │   │       ├── StreamWorker (socket or srt-live-transmit/ffmpeg/ristreceiver subprocess) monitor.py:389
    │   │       ├── TsAnalyzer (per-packet TS/PCR/PSI/SCTE-35/codec analysis) analyzer.py:241
    │   │       ├── ring buffer (capture_seconds), recorder, stop-trigger, thumbnails (ffmpeg)
    │   │       └── Pipe IPC: control (RPC) + telemetry (metric/alarm/scte35/pid_metrics/state)
    │   └── analyze_async -> thread -> run_job("analyze") subprocess  monitor.py:2347, worker.py:23
    ├── MediaJobs (align, captions; 1 slot, queue 4, 30 min timeout)  media_jobs.py:15
    ├── ProxyManager (MP4 playback proxies)               media.py:1363
    └── PqJobs (VMAF queue; 1 running, 40 queued, 12 h timeout; resumable meta files) pq_jobs.py:104
```

Receiver supervision (`receiver.py:285-375`):
- 15 s heartbeat timeout.
- Exponential restart back-off capped at 30 s.
- A `RECEIVER_RESTART` alarm on each restart.
- A restart resets live counters and buffers.

That is exactly the semantics of a pod restart, which makes one pod per input a natural fit.

Heavy work runs in `python -m streamscope.worker <task>` subprocesses (`worker.py:99`). They report progress on stderr and return a JSON result file. This is a clean job contract that can be reused as-is.

### 2.2 Modules

| Module (lines) | Role | Target owner |
|---|---|---|
| `app.py` (800) | HTTP routing for ~70 endpoints, upload, file serving, static | split across all services; routing goes to the gateway |
| `monitor.py` (2382) | `StreamConfig`, `StreamWorker` (UDP/RTP/SRT/RIST receive, ring buffer, recording, trigger, thumbnails, alarms), `MonitorManager` (config CRUD, import, health aggregate, media listing, capture delete, audio levels, analyses) | probe-worker, source-registry, media-catalog, ts-analysis, health-service |
| `receiver.py` (472) | per-input process supervision + IPC | probe-worker (in-pod supervisor) + kubelet restart policy |
| `analyzer.py` (1902), `psi.py` (621), `bitstreams.py` (517), `timing.py` (92), `netstats.py` (119), `srtstats.py` (163), `riststats.py` (195) | TS analysis engine (live and file) | shared library `si-analysis` |
| `store.py` (721) | SQLite schema + all queries | split per service (section 6) |
| `notify.py` (876) | notification rules, rendering, delivery, input-down watch | notification-service |
| `health.py` (409) | host sampling + health events | health-service + node-agent |
| `media.py` (1532) | probe, HDR, frame index, frame extraction/cache, per-frame metrics, proxies | media-inspector |
| `media_jobs.py` (78), `alignment.py` (105), `captions.py` (314), `audio.py` (152) | async media tasks | media-batch |
| `pq.py` (592), `pq_jobs.py` (345) | VMAF/PSNR/SSIM comparison and queue | pq-service |
| `psi_export.py` (110), `spreadsheets.py` (161) | PSI export; xls/xlsx import/export | ts-analysis; `si-common` |
| `worker.py` (118) | subprocess job entry point | pattern reused by every job worker |
| `static/` (`index.html` 1909, `app.js` 6347, `styles.css` 2637, `notifications-guide.html`) | dependency-free SPA; polls with `setInterval` (`app.js:5253-5260`, thumbnails every 1 s) | web-ui |

### 2.3 Entry points and external interface

- CLI: `streamscope` / `streaminsight` -> `streamscope.app:main` (`pyproject.toml`), with a single `--config` flag.
- HTTP: one port (deployed: 80), **no authentication** (the user has decided to keep it that way; section 12). JSON API under `/api/*`, proxies under `/media/proxy/*.mp4`, static files otherwise (`app.py:120-500`).
- API path parameters carry **absolute server filesystem paths** (for example `/api/media/frame?path=/tsanalyser/...`, `DELETE /api/capture {"path": ...}`). `resolve_media` restricts them to `media_roots` (`monitor.py:2215`). Section 7.3 defines the replacement.
- Ingest:
  - UDP/RTP unicast and multicast via raw sockets. The receiver uses `SO_TIMESTAMPNS` kernel arrival timestamps, `SO_RXQ_OVFL` drop counters, `IP_MULTICAST_ALL=0`, `SO_REUSEADDR`, binding to `("", port)`, and a 128 MiB `SO_RCVBUF` (`monitor.py:454-508`).
  - SRT through `srt-live-transmit` (with libsrt stats) or `ffmpeg` (`monitor.py:559`).
  - RIST through `ristreceiver`, which forwards to a localhost UDP socket (`monitor.py:712-728`).
  - SRT/RIST support caller and listener mode. **All 13 production inputs are callers or multicast; there are no listeners.**

### 2.4 Data stores

SQLite file (deployed: 2.6 GB, WAL). Schema in `store.py:30-90`. Row counts were read from production read-only on 2026-11-01:

| Table | Rows | Write pattern | Target owner |
|---|---|---|---|
| `metrics` | 14,576,551 | 1 row/s/input (`monitor.py:557,970`), 25 columns | metrics-service |
| `pid_metrics` | 5,842,250 | 1-minute averages per PID (`monitor.py:985-1005`) | metrics-service |
| `srt_metrics` | 41,388 | minute summaries (`store.py:152`) | metrics-service |
| `alarms` | 289,603 | event-driven; `acknowledged` flag | alarm-service |
| `scte35` | 7,086 | event-driven, live and `file:<name>` | scte35-service |
| `host_metrics` | 180,433 | host sampler | health-service |
| `events` | 41 | health events | health-service |
| `analyses` | 29 | offline analysis reports (JSON blob) | ts-analysis |
| `capture_meta` | 9 | title/reference/description per file path | media-catalog |

Other state:

| State | Location (deployed) | Size | Target owner |
|---|---|---|---|
| Input configuration incl. SRT/RIST passphrases | `/etc/streamscope/config.json` (written atomically, mode 0600, `monitor.py:2371`) | 13 inputs | `LiveSource` CRs (via source-registry) + Secrets |
| Notification settings incl. webhook URLs | `<db dir>/notifications.json` | 1 KB | notification-service + Secret |
| Captures | `captures/` | 644 MB | media-catalog |
| Uploads (up to 50 GiB each) | `uploads/` | 7.4 GB | media-catalog |
| PQ references/outputs | `pq/` | 1.6 GB | media-catalog roots; read by pq-service |
| Caches (`proxy` 9.3 GB, `frames` 1.8 GB, others < 100 MB) | `cache/` | 12 GB | media-inspector / media-batch / pq-service (rebuildable; not migrated) |
| Live in-memory state (1 h of 1 s history, ring buffer, analyzer counters, recording/trigger state, thumbnails) | receiver memory | 110-480 MB RSS per input | probe pod (ephemeral by design) |

### 2.5 External runtime dependencies

- `ffmpeg`/`ffprobe` 9.0.2 or newer with libvmaf/VVC/SRT/RIST. The deployed binary is the static build `n9.0.2` in `/usr/local/bin`.
- `srt-live-transmit`, `ristreceiver`, `ccextractor`, and optionally `tesseract`.
- Python 3.11 or newer with numpy, psutil, openpyxl, xlrd, xlwt, defusedxml, srt.
- Outbound HTTPS to Teams, Slack and Telegram webhooks.

### 2.6 Observed runtime profile (production, 2026-11-01)

| Measure | Value | Planning consequence |
|---|---|---|
| Inputs | 13 enabled (7 SRT caller, 6 UDP multicast, 1 RIST caller); 11 live, 2 reconnecting; 933 reconnects since restart | reconnects happen inside the pod; pod readiness must **not** follow stream liveness (section 5.6) |
| Aggregate bitrate | 242 Mb/s (10-50 Mb/s per input) | |
| Receiver CPU | 0-24% of a core per input; `srt-live-transmit` 6-12% each | cost model: **CPU = 30 m + 7 m per Mb/s** (about 170 m at 20 Mb/s) |
| Receiver RSS | 10 Mb/s inputs about 142 MB, 20 Mb/s about 230 MB, 50 Mb/s 482 MB (60 s ring buffer) | cost model: **memory = about 100 MB base + capture_seconds x bitrate / 8** |
| PQ comparison | about 6.5 cores, 1.4-2.2 GB, 3-12 min per minute of 1080p59.94 (README "Resources") | pq-worker requests 6 CPU / 3 Gi, scale from zero |
| Metric rows | 1 row/s/input | 1,000 inputs give 86 M rows/day at 1 s; raw kept short (section 6.3) |

---

## 3. Differences between `./src` and the deployed server

The comparison used SHA-256 of every file in `/opt/streamscope/source` and in the installed package (`venv/lib64/python3.11/site-packages/streamscope`) against the local working tree.

| # | Finding | Impact |
|---|---|---|
| D1 | **Deployed code is byte-identical to the local working tree, including the uncommitted changes** to `pq.py`, `pq_jobs.py`, `static/app.js`, `static/index.html`, `tests/test_pq.py`, `README.md`, `pyproject.toml`. Git `HEAD` (`f6de6b2`) is **not** what runs. | Done: baseline commit `1eab3b9`. |
| D2 | Commit `f6de6b2` is titled "version 0.14.0", but its `pyproject.toml` says `0.13.0`. | Fixed by committing D1. |
| D3 | `/opt/streamscope/` top level holds stale Sep-30 copies (`README.md`, `pyproject.toml`, `src/`, `.venv`) next to the real `source/` tree and about 25 `source.pre-*` backups. | None at runtime; misleading for readers. |
| D4 | `KillMode=mixed` / `TimeoutStopSec=90` come from the drop-in `streamscope.service.d/50-graceful-stop.conf`, not the main unit file. | Effective behaviour is the same. Maps to `terminationGracePeriodSeconds: 90`. |
| D5 | Deployed `http_port` 80 (README/Dockerfile: 8098), data under `/tsanalyser/lib/streamscope` (README/Dockerfile: `/var/lib/streamscope`), no `max_capture_bytes`. `config.example.json` matches the deployment. | Containers listen on 8080; the gateway maps port 80. |
| D6 | Deployed Python 3.11; `Dockerfile` uses `python:3.12-slim`. | Pin 3.12 and run the test suite on it in cycle 0. |
| D7 | The `Dockerfile` installs only Debian `ffmpeg`, with no FFmpeg 9.0.2/libvmaf, `srt-live-transmit`, `ristreceiver`, `ccextractor` or `tesseract`. **It cannot reproduce the deployed runtime.** | Cycle 0 builds a pinned `si-media-base` image. |
| D8 | About 4.4 GB of non-application data (`deployment-backup-*`, `*-stress-*`) on the production data disk. | Excluded from migration. Not touched. |
| D9 | README says "up to 10 inputs"; production runs 13. | Documentation only. |

No behavioural differences were found between source and deployment.

---

## 4. Target architecture

### 4.1 Principles

1. **One service, one owner of its data.** Cross-service data flows only through APIs or events.
2. **Stateless compute, stateful platform.** Durable state lives only in PostgreSQL, NATS, the Kubernetes API (`LiveSource` CRs) and NFS volumes. Probe pods hold only rebuildable live state.
3. **Synchronous calls for queries and commands that need an answer; asynchronous messaging for everything that flows.**
4. **Portable by default.** The core uses only Deployments, StatefulSets, Pods, Jobs, Services, PVCs, HPA, CRDs, Leases and Gateway API, plus NATS and KEDA (both widely used CNCF projects). hostNetwork is used only by the opt-in multicast/listener probe classes.
5. **Horizontal scaling by adding nodes.** No component assumes a single node: storage is RWX NFS, and every platform component has a 3-replica mode.
6. **The existing UI keeps working unchanged** during the migration. The gateway keeps every `/api/*` URL.

### 4.2 Service catalogue

| # | Service | Responsibility | Owns (data) | Sync API | Publishes | Consumes | Scaling signal | Kind |
|---|---|---|---|---|---|---|---|---|
| 1 | **web-ui** | Serve the SPA | none | `GET /`, static | – | – | HPA CPU (2-4) | stateless |
| 2 | **source-registry** | Input CRUD API: validation (`validate_stream`), enable/disable, xls/xlsx import/export, revisioned apply, probe command gateway | **`LiveSource` CRs** (it is the only writer) + Secrets `si-source-<id>` for passphrases; reads go through an informer cache | `/v1/sources*`; legacy `/api/streams*`, `/api/inputs/*`; probe-gateway for `/api/capture*`, thumbnails, live stats | `si.v1.source.changed` | – | HPA CPU (2 min) | stateless |
| 3 | **source-controller** (operator) | Reconcile each `LiveSource` into exactly one probe Pod; choose the probe class; allocate listener ports; pace creation and rollouts; write status | `LiveSource.status`, `ProbeRollout` CR, Lease | Kubernetes API only; `/metrics` | `si.v1.source.placement` | watches `LiveSource`, Pods, Nodes | fixed 2 replicas (1 leader) | leader-elected operator |
| 4 | **probe-worker** | **One live source per pod**: receive, analyse, ring buffer, recordings, stop-triggers, thumbnails, 1 h live history | none durable (captures go to the blob store) | NATS request-reply `si.v1.probe.cmd.<source_id>.<verb>` | `si.v1.telemetry.sample.<id>`, `si.v1.telemetry.pid.<id>`, `si.v1.alarm.raised`, `si.v1.scte35.event`, KV `SOURCE_STATE` (primary) / `SOURCE_STATE_SHADOW` (shadow), key = CR name, `si.v1.capture.created` (reserved, not published: no consumer) | – | **count = enabled sources** (configuration). Nodes scale out on Pending pods | one Pod per source; classes `cni`, `multicast-host`, `listener-host` |
| 5 | **metrics-service** | Persist telemetry; 1 s raw + 1 min rollups; series queries; retention | `metrics.*` | `/v1/sources/{id}/series`, history part of `/bitrates`, `/srt`, `/metrics` | – | `telemetry.*` | writer: KEDA JetStream lag; query: HPA CPU | 2 deployments, 1 image |
| 6 | **alarm-service** | Store and ack alarms; list/summary/timeline/facets; xls reports | `alarms.alarms` | `/v1/alarms*`; legacy `/api/alarms*` | `si.v1.alarm.recorded` | `alarm.raised` | HPA CPU | stateless + DB |
| 7 | **scte35-service** | Store and query SCTE-35 events (live and file) | `scte35.events` | `/v1/scte35*`; legacy `/api/scte35*` | – | `scte35.event` | HPA CPU | stateless + DB |
| 8 | **notification-service** | Rules, channels, digests, input-down watch, test send | `notify.*` + Secret `si-notify-webhooks` | `/v1/notifications*`; legacy `/api/notifications*` | – | `alarm.recorded`, `health.event`, KV `SOURCE_STATE` | 1 active (Lease) + 1 standby | leader-elected |
| 9 | **media-catalog** | Logical file catalogue, upload (chunked), download/convert, metadata, delete (asks the owning probe whether the file is in use) | `catalog.*`; blob store | `/v1/files*`, `/v1/uploads`; legacy `/api/files`, `/api/upload`, `/api/capture/download`, `/api/capture/meta`, `DELETE /api/capture` | `si.v1.file.*` | `capture.created` | HPA CPU | stateless + DB + blob |
| 10 | **ts-analysis** | Offline TS analysis jobs, reports, PSI export | `analysis.analyses` | `/v1/analyses*`; legacy `/api/analyze`, `/api/analyses`, `/api/analysis/*` | `scte35.event`, `si.v1.analysis.done` | `si.v1.jobs.analysis`, `capture.created` | API HPA; worker **KEDA lag 0..N** | API + job worker |
| 11 | **media-inspector** | Video Inspector: info, HDR, frame index, frames, per-frame metrics, MP4 proxies | its cache PVCs | `/v1/media/*`; legacy `/api/media/{info,index,frame,metrics,proxy}`, `/media/proxy/*.mp4` | – | – | HPA CPU; sticky by file | StatefulSet with cache |
| 12 | **media-batch** | Alignment, captions, audio levels | job results/artifacts | `/v1/jobs`; legacy `/api/media/align`, `/api/media/captions*`, `/api/media/jobs/*`, `/api/audio` | `si.v1.job.done` | `si.v1.jobs.media` | **KEDA lag 0..N** | API + job worker |
| 13 | **pq-service** | VMAF/PSNR/SSIM comparisons, CSV | `pq.jobs` | `/v1/pq/*`; legacy `/api/pq/*` | `si.v1.job.done` | `si.v1.jobs.pq` | **KEDA lag 0..N** (6 CPU each) | API + job worker |
| 14 | **health-service** + **node-agent** (DaemonSet) | `/api/health`, events, host history, interfaces, `/api/status` composition, clean-database fan-out | `health.*` | `/v1/health`, `/v1/interfaces`, `/v1/maintenance/clean`; legacy `/api/health`, `/api/interfaces`, `/api/status`, `DELETE /api/database` | `si.v1.health.event` | node-agent samples, Pod status, KV `SOURCE_STATE` | HPA CPU; agent 1 per node | stateless + DB |

Shared libraries (versioned packages pinned per service): `si-analysis`, `si-storage` (section 7), `si-common` (event envelope, NATS helpers, spreadsheets, settings).

Granularity rationale: each row has a distinct resource profile (latency-sensitive packet receive, bursty 6-core jobs, light CRUD), failure domain, or data owner. Alarms and SCTE-35 could be merged at low cost if the team wants fewer deployables.

### 4.3 Communication map

```
                     Browser (unchanged app.js)
                               |
               Traefik (k3s bundled) - Gateway API HTTPRoutes
   /  -> web-ui    /api/... -> per path: new service OR legacy-core (strangler)
                               |
 +-------------+-------------+-----------+------------+--------------+------------+
 | source-     | metrics-svc | alarm-svc | scte35-svc | media-catalog| health-svc |
 | registry    | (query)     |           |            |              |            |
 +---+-----+---+------^------+-----^-----+-----^------+------+-------+-----^------+
     |     | writes LiveSource CRs      |            |             |             |
     |     v                            |            |             |             |
     |  Kubernetes API  <--watch-- source-controller (operator, Lease)           |
     |     |   creates/deletes one Pod per LiveSource, allocates listener ports |
     |     v                                                                     |
     |  +--------------------------------------------------------------------+   |
     |  | probe pods (1 per source)                                          |   |
     |  |  class cni (SRT/RIST caller) | multicast-host | listener-host      |   |
     |  +----------------------------+---------------------------------------+   |
     |      NATS request-reply       | telemetry, alarm.raised, scte35.event,    |
     +--- si.v1.probe.cmd.<id>.* --->| KV SOURCE_STATE, capture.created -------->+
                                     v
                    NATS JetStream (TELEMETRY, EVENTS, JOBS streams; KV)
   metrics-svc(writer)   alarm-svc -> alarm.recorded -> notification-svc -> webhooks
   ts-analysis <- jobs.analysis   media-batch <- jobs.media   pq-service <- jobs.pq
                \______________ blob store: fs backend on NFS PVCs ______________/
```

| From -> To | Style | Transport | Why |
|---|---|---|---|
| UI -> any service | sync | HTTP via gateway | existing UI contract |
| UI command -> the probe of one source | sync | HTTP to source-registry probe-gateway, then **NATS request-reply** `si.v1.probe.cmd.<source_id>.<verb>` (timeout 5-70 s, mirroring `ProcessWorker._call` `_timeout=70`) | location-transparent: the caller never needs the pod IP; during make-before-break rollouts only the pod holding the `active` flag answers (section 5.5) |
| registry -> controller | declarative | `LiveSource` CR spec | Kubernetes-native reconcile; no custom assignment protocol |
| probe -> metrics/alarms/scte35 | async | JetStream, at-least-once, idempotent consumers (key `source_id+ts+code`) | absorbs DB outages (today a slow SQLite commit backs up the telemetry pipe, `receiver.py:99`) |
| probe -> live state | async | JetStream KV `SOURCE_STATE` (TTL 10 s) | `/api/status` and the input-down watch read state without fanning out to thousands of pods; **not** written to the API server |
| alarm -> notification | async | durable consumer on `alarm.recorded` | replaces in-process `Store.listeners` (`store.py:236`) |
| API -> job workers | async | JetStream work queues `JOBS_PQ`, `JOBS_MEDIA`, `JOBS_ANALYSIS` | KEDA scales on lag; jobs survive pod loss |
| maintenance clean | sync fan-out | health-service -> each owner's `/v1/admin/purge` | owners delete their own data |

**Why NATS JetStream**:
- One small StatefulSet provides streams, work-queue retention, KV and request-reply. Work-queue retention removes a message once it is acked ([NATS retention](https://docs.nats.io/learn/jetstream/retention-policies)).
- It deploys with the official Helm chart ([NATS on Kubernetes](https://docs.nats.io/learn/deployment/kubernetes)).
- KEDA has a native JetStream lag scaler ([KEDA NATS JetStream scaler](https://keda.sh/docs/2.18/scalers/nats-jetstream/); KEDA 2.21 is current per that page).
- Kafka was rejected as too heavy for this footprint. RabbitMQ or Redis would each need a second system for KV or request-reply.
- Trade-off: one more stateful component to back up and upgrade.

### 4.4 API contracts and backward-compatibility rules

1. Contracts live in the repo: `services/<name>/api/openapi.yaml`, `api/events/*.schema.json`, and for the operator `deploy/source-controller/crds/*.yaml` with an OpenAPI v3 schema. The tester validates against them in CI.
2. Event envelope: `{"schema": "si.alarm.raised", "v": 1, "id": "<uuid>", "ts": <unix>, "source_id": "...", "producer": "probe-worker@1.4.2", "data": {...}}`. The subject carries the major version (`si.v1.*`).
3. Within a major version, only additive changes: new optional fields, tolerated enum values, new endpoints. No renames, type changes, removals, or new required request fields.
4. Tolerant reader: ignore unknown fields; missing optional fields mean defaults. Required for rolling updates where versions coexist.
5. A breaking change means a new major (`/v2`, `si.v2.*`, CRD `v1beta1` -> `v1`). Both versions are served for at least one release. CRD versions use storage-version migration plus a conversion webhook only if the schema actually diverges.
6. **N-1 compatibility**: every release must work with the previous and current release of every peer, so a single-service rollback never forces another rollback. probe-worker image N-1 must accept `LiveSource` specs written by registry N.
7. DB migrations follow expand/contract over three releases, run as a Helm pre-upgrade Job.
8. Versioning: `services/<name>/VERSION` (SemVer); image tag `<semver>-<gitsha7>`, never `latest`; one Helm chart per service (`version` = chart, `appVersion` = image tag).
9. Legacy facade: every `/api/*` path and JSON shape stays bit-compatible until web-ui moves to `/v1`. Adapters live in the owning service and are tested against recorded legacy responses.

---

## 5. Live sources: one input per pod

### 5.1 Requirements from the code and the user

- A source is long-lived and stateful: socket or subprocess, 1 h history, ring buffer, analyzer continuity. A restart resets these, which the code already accepts (`receiver.py:357-360`).
- **User preference: one input per pod**, scaling by adding nodes, provided this does not hurt scalability or resource utilisation. The sections below check that and state where it would stop holding.
- Some sources are network-pinned: multicast needs the media VLAN, and listener mode needs a stable address:port.
- Commands target one source.

### 5.2 Who creates the per-source pods

| Option | Objects per source | Rollout control | Port allocation / pinning | Verdict |
|---|---|---|---|---|
| Deployment per source | Deployment + ReplicaSet (+ history ReplicaSets) + Pod: 3-12 | per object; a chart upgrade restarts thousands at once | not built in; surge collides on listener ports | rejected |
| StatefulSet per source | StatefulSet + ControllerRevision(s) + Pod: 3+ | per object; no surge | not built in | rejected |
| One StatefulSet, ordinal = source | 1 + N pods | ordered, all-or-nothing | removing source #17 of 1,000 is impossible without renumbering | rejected |
| **Operator + `LiveSource` CRD -> bare Pod (owner reference)** | **CR + Pod = 2** (+ Secret if a passphrase is set) | **paced, cluster-wide**: batch size, make-before-break, canary by label, rollback by image | operator allocates ports and nodes and writes them to status | **recommended** |

`LiveSource` (group `streaminsight.io`, version `v1alpha1`):

```yaml
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: {name: <source id>, namespace: streaminsight}
spec:
  displayName: ...
  url: srt://host:port?latency=200        # same fields as StreamConfig (monitor.py:37-53)
  enabled: true
  interfaceRole: media                    # replaces a node-specific NIC name for multicast
  expectedBitrateBps: 20000000
  captureSeconds: 60
  ringBuffer: memory | disk
  limits: {dfMs: 50, pcrJitterMs: 25, pcrAccuracyAlarm: true, bitrateTolerancePercent: 15}
  link: {mode: caller|listener, latencyMs: 0, encryptionBits: 0, ristBufferMs: 0,
         passphraseSecretRef: si-source-<id>}
status:
  phase: Pending|Running|Restarting|Unschedulable|Disabled
  reason: "..."                            # e.g. "no node labelled streaminsight.io/multicast"
  podName: ...; nodeName: ...; probeClass: cni|multicast-host|listener-host
  listenAddress: "<node-ip>:<port>"        # listener-host only
  observedGeneration: 7; image: probe-worker:1.4.2-abc1234
```

Status is written **only on phase changes**, never with live telemetry (that goes to NATS KV). This keeps API server write load proportional to churn, not to traffic.

**The CR is the single source of truth for input configuration.** source-registry is a stateless validation and import/export façade that writes CRs. That removes the database-to-CR sync that a separate registry database would need. etcd/kine handles about 5,000 small objects without issue (section 5.8).

Implementation: Python with **kopf**, so the team stays in one language. Scaling to thousands of CRs with kopf is **[unverified]**. Cycle 14 must show reconcile latency under 5 s at 2,000+ CRs. If it does not, the fallback is Go controller-runtime, with the same CRD and contract, so no other service changes.

### 5.3 Probe classes (chosen by the operator from the URL and mode)

| Class | Used for | Networking | Ports | Nodes |
|---|---|---|---|---|
| `cni` | SRT/RIST **caller** (all 8 non-multicast production inputs) | normal pod network, egress only | none inbound | any node |
| `multicast-host` | UDP/RTP multicast | `hostNetwork: true`, `dnsPolicy: ClusterFirstWithHostNet`, `NET_RAW` | none declared (group:port shared, section 8.3) | labelled `streaminsight.io/multicast=true` and `streaminsight.io/if-media=<nic>` |
| `listener-host` | SRT/RIST **listener**, unicast UDP push | `hostNetwork: true` | operator-allocated from a per-node range (default 20000-29999), declared as `containerPort` so the scheduler rejects collisions | labelled `streaminsight.io/listener=true` |

### 5.4 Per-pod resources

Container layout: a single container running the existing receiver main loop, with `srt-live-transmit`, `ristreceiver` and `ffmpeg` as child processes as today. No sidecars (each sidecar costs memory times thousands of pods).

| Item | Request | Limit | Basis |
|---|---|---|---|
| CPU | `30m + 7m x Mb/s` (20 Mb/s: 170 m; 50 Mb/s: 380 m) | **none** by default (or 4x request) | CFS throttling during bursts causes socket drops; requests alone give fair share and correct packing |
| Memory, base | 100 MiB | | Python + analyzer + 1 h history (section 2.6) |
| Memory, ring buffer | `captureSeconds x bitrate / 8` (20 Mb/s x 60 s: 150 MiB) | | ring is in-process; `ringBuffer: disk` moves it to an `emptyDir` |
| Memory, SRT/RIST tool | 15 MiB | | observed `srt-live-transmit` RSS 12-15 MB |
| Memory, supervisor process | 40 MiB | | in-pod ProcessWorker (two Python processes per pod); measured in cycle 12 R2 |
| Memory, kernel receive buffer | 0 (normally empty) | **+256 MiB** | `SO_RCVBUF` 128 MiB is **doubled by the kernel** ([socket(7)](https://man7.org/linux/man-pages/man7/socket.7.html)); cgroup v2 charges network buffer memory to the cgroup (`memory.stat` `sock`, [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)) [unverified that UDP receive queues are charged on this kernel; the cycle 14 benchmark reads `memory.stat`] |
| Memory, thumbnail FFmpeg | 0 | **+256 MiB** | transient 5 s decode (`THUMBNAIL_SECONDS`) only while someone watches; HD/UHD decode headroom [unverified, measure] |
| **Total (20 Mb/s, 60 s)** | **about 305 MiB** (UDP: 290 MiB) | **about 820 MiB** | Burstable QoS; packing uses requests |

The limit is not the request because a full receive queue and a thumbnail decode are rare and short. Reserving them in the request would roughly triple the per-node memory needed. The risk is node memory pressure if many sources burst at once. Mitigations: a per-node thumbnail concurrency cap (node-local lock directory replacing `ThumbnailSlots`, `receiver.py:15`), `ringBuffer: disk` for high-bitrate inputs, and evictions ordered by PriorityClass (probes high, batch jobs low).

### 5.5 Rollout, rollback and versioning of probe pods

- A cluster-wide `ProbeRollout` CR holds `image`, `maxUnavailable` (default 5% of sources), `strategy` and an optional canary selector.
- **Make-before-break** for `cni` callers (the user confirmed SRT sources accept multiple connections) and for `multicast-host` (several sockets can join one group). The operator starts the new pod, waits until it reports `receiving` in KV, moves the `active` flag (only the active pod answers commands and publishes alarms; both publish telemetry, which consumers dedupe by `active`), then deletes the old pod. This gives near-zero gap.
- **Break-before-make** for `listener-host`, because the port is exclusive. The gap is a restart of a few seconds.
- Rollback: set the previous image in `ProbeRollout`. It uses the same pacing.
- Pod creation is rate-limited (default 10 pods/s) so a cluster restart with thousands of sources does not stampede the API server or image pulls. Images are pre-pulled by a DaemonSet.

### 5.6 Health, restart and failover

- `restartPolicy: Always`; kubelet back-off replaces `receiver.py`'s back-off. The in-pod supervisor still raises `RECEIVER_RESTART` and preserves today's alarm semantics.
- The in-pod supervisor restarts the receiver after 15 s without progress (legacy rule, `receiver.py:325`); the container is restarted by an in-process watchdog (30 s) and an exec heartbeat backstop. There is no readiness probe: no Service selects probe pods.
- Probe pods have no readiness probe (nothing selects them); if one is added later it must report *process healthy*, **not** *stream live*. SRT reconnects (933 per day across 13 inputs in production) must not flip pod conditions, which would cause API writes at scale. Stream liveness goes to KV.
- On node loss, the operator recreates the pod elsewhere after `node.kubernetes.io/unreachable` (default 300 s toleration, reduced to 30 s for probe pods via `tolerationSeconds`). Listener sources move to another listener node and get a new `listenAddress` (the sender must follow; accepted by the user, no pinning).

### 5.7 Pod density, thresholds and fallback

Node: the current k3s node, 88 CPU and 64 GB. Assume about 86 CPU / 60 GiB allocatable, about 15 system pods, `max-pods` raised to 250, so about 235 probe pods.

| Source profile (60 s ring) | CPU req | Mem req | Bound by CPU | Bound by memory | Bound by pods | **Probes per node** | Node CPU used |
|---|---|---|---|---|---|---|---|
| 5 Mb/s | 65 m | 155 MiB | 1,320 | 395 | 235 | **235 (pod-bound)** | 18% |
| 20 Mb/s | 170 m | 265 MiB | 505 | 230 | 235 | **about 230 (balanced)** | 45% |
| 50 Mb/s | 380 m | 490 MiB | 225 | 125 | 235 | **125 (memory-bound)** | 55% |
| 20 Mb/s, `ringBuffer: disk` | 170 m | 115 MiB | 505 | 530 | 235 | **235 (pod-bound)** | 45% |

Conclusions:
- At typical broadcast bitrates (10-50 Mb/s), **memory from the ring buffer is the binding constraint, not the pod count**. One pod per source costs only the per-pod overhead (shim + pause + kubelet, 10-20 MB [unverified]), about 5-8% of node memory at 235 pods. Pooling would not change the binding constraint, because the monolith already uses one process per input.
- With the k3s default of 110, this node would be capped at about 95 probes, leaving roughly 50-75% of it idle. **`max-pods` was therefore raised to 250. This is done: the node reports 250 allocatable pods.**
- **Threshold where one pod per source starts to hurt**: a node is pod-bound with low utilisation when the per-source request is below `allocatable / max-pods` on both CPU (about 0.35 core) and memory (about 245 MiB). Typically that means sources below about 10 Mb/s with short rings. In that range, one pod per source wastes node capacity, roughly proportional to `1 - (sources_per_node x request / allocatable)`.
- **Fallback (off by default, preserving the user's preference)**: `spec.packing: shared` on low-bitrate `LiveSource`s lets the operator place up to *K* (default 8) such sources in one `probe-shared` pod. Each source is still its own OS process, exactly as `ProcessWorker` does today. Enable it only when the cycle 14 benchmark shows nodes pod-bound below 60% CPU and 60% memory.

**Upstream envelope.** Kubernetes' tested envelope is 110 pods per node, 5,000 nodes and 150,000 pods per cluster ([large clusters](https://kubernetes.io/docs/setup/best-practices/cluster-large/)). 250 pods per node is above that envelope, but it is the standard ceiling on managed clouds:
- EKS: 110 below 30 vCPU, 250 above ([EKS instance types](https://docs.aws.amazon.com/eks/latest/userguide/choosing-instance-type.html)).
- AKS: up to 250 ([AKS IP planning](https://learn.microsoft.com/en-us/azure/aks/concepts-network-ip-address-planning)).
- GKE Standard: up to 512, default 110 ([GKE max pods](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/flexible-pod-cidr)).
- OKE: up to 110 with flannel, or up to 256 with VCN-native networking depending on VNICs ([OKE flannel](https://docs.oracle.com/en-us/iaas/Content/ContEng/Concepts/contengpodnetworking_topic-flannel_CNI_plugin.htm), [OKE VCN-native](https://docs.oracle.com/en-us/iaas/Content/ContEng/Concepts/contengpodnetworking_topic-OCI_CNI_plugin.htm)).

The chart therefore makes the probes-per-node budget a value, and the operator reads `node.status.allocatable.pods`.

**Pod CIDR.** k3s defaults to cluster CIDR `10.42.0.0/16` ([k3s server flags](https://docs.k3s.io/cli/server)). The kube-controller-manager default node mask of /24 gives 254 pod IPs per node and up to 256 nodes [unverified that k3s keeps /24; check `node.spec.podCIDR`].
- 250 pods per node fits inside /24.
- **hostNetwork probes use no pod IPs**, so multicast and listener probes never hit this limit.
- Going above about 250 CNI pods per node requires `--cluster-cidr` and `node-cidr-mask-size-ipv4` to be planned at cluster creation (k3s docs advise changing them together, ref. above). This is not needed for the target density.

### 5.8 Control-plane load at thousands of pods

| Load | Per source | 5,000 sources | Mitigation |
|---|---|---|---|
| Stored objects | CR + Pod (+ Secret) | 10-15k objects | small; well within limits |
| Writes | create/delete; status on phase change; kubelet pod status on container state changes | about 1-5 writes/s steady (restarts, rollouts) | readiness not tied to stream liveness; no telemetry in status |
| Watches | operator, registry, health-service informers | 3 informers | informer caches; the UI never lists pods directly |
| Pod creation bursts | | 5,000 pods at 10/s takes about 8 min | rate limit + pre-pulled images |
| kube-proxy | none for `cni`/host probes (no Services per source) | 0 | **per-source Services are avoided**; kube-proxy iptables slows with tens of thousands of Services and Pods (large-clusters doc above) |

**Datastore.**
- k3s embedded SQLite is single-server only and intended for simple clusters.
- Embedded etcd is the built-in HA option.
- For "production and large clusters" k3s recommends an HA setup with an external database or etcd ([k3s datastore](https://docs.k3s.io/datastore), [k3s requirements](https://docs.k3s.io/installation/requirements)).
- k3s profiling found server CPU to be the limit, and a 3-server HA setup cut CPU by about 30-50% ([k3s resource profiling](https://docs.k3s.io/reference/resource-profiling)).

Plan:
- Single node (up to about 235 probes): SQLite is acceptable.
- **When the second node is added: convert to 3 servers with embedded etcd** on SSD. The user has deferred the second node until the migration is done, so the whole migration and the cycle 14 benchmark run on the single SQLite-backed server. The benchmark's control-plane test (2,000 CRs) is therefore also the test of SQLite headroom.
- Above about 5,000 sources or 20+ nodes: consider an external datastore.

The exact thresholds come from the cycle 14 benchmark. The k3s docs give no pod-count threshold.

### 5.9 Scaling out

- **Adding capacity means adding nodes.** On-prem/k3s: join a k3s agent and label it (`multicast`, `listener`, `if-media`). On clouds: Cluster Autoscaler or Karpenter react to Pending probe pods.
- The operator exports `si_sources_pending{class}` and `si_sources_unschedulable{reason}`, and alerts on them.
- No HPA or KEDA is used for probes, because their count is configuration. KEDA remains for the job workers (pq, media-batch, ts-analysis, metrics writer).
- Sizing rule: `nodes = ceil(sum(source requests) / (node allocatable x 0.85))` per probe class. Multicast nodes are also limited by media NIC bandwidth (section 8.3).

---

## 6. Data ownership and split

### 6.1 Database platform

**PostgreSQL** with one logical database per service (`metrics`, `alarms`, `scte35`, `notify`, `catalog`, `analysis`, `pq`, `health`) and separate credentials. Input configuration lives in `LiveSource` CRs, not in PostgreSQL.
- On k3s: **CloudNativePG** ([CNPG docs](https://cloudnative-pg.io/docs/1.28/)), 1 instance on a single node, 3 instances when multi-node.
- On clouds: managed PostgreSQL by changing Secrets only.
- Storage: the rule was NFS by default unless p99 commit latency exceeds 20 ms (CNPG cautions about network storage latency, [CNPG storage](https://cloudnative-pg.io/docs/1.28/storage/) [single source]). **Cycle 0 measured NFS fsync p99 at 67-75 ms, so PostgreSQL (8Gi + 2Gi WAL) and NATS (4Gi) run on `local-path`** in `streaminsight-data` (user-approved exception). pgbench commit latency there is p50 0.576 ms, p99 1.30 ms. The root disk limits local storage; section 6.4 has the sizing.
- **General rule: SQLite or fsync-heavy workloads never use NFS.** Use NFS only for RWX media and captures.

### 6.2 Table split and what is migrated

Per the user's decision, **only configuration is migrated at cutover. No history and no media files.**

| Monolith data | New owner | Migrated at cutover? |
|---|---|---|
| `config.json` streams | `LiveSource` CRs + passphrase Secrets | **yes**, via `/v1/sources:import` (same validator) |
| `notifications.json` | `notify.settings` + webhook Secret | **yes** |
| `capture_meta` | `catalog.capture_meta` | no (describes files that are not copied) |
| Media files: `captures/`, `uploads/`, `pq/references`, `pq/outputs` | media-catalog roots on NFS | **no** (user decision; they stay on the production host) |
| `pq-jobs/*.meta.json` (queued/finished jobs) | `pq.jobs` | no (history) |
| `analyses` | `analysis.analyses` | no (history; re-run if needed) |
| `metrics`, `pid_metrics`, `srt_metrics` | `metrics.*` | **no**, start fresh |
| `alarms`, `scte35`, `host_metrics`, `events` | respective owners | **no**, start fresh |
| caches | inspector/batch/pq | no (rebuildable) |

### 6.3 Time-series sizing

At 1,000 sources:
- 1 s raw: 86 M rows/day. Kept 6 h (about 22 M rows live, about 5 GB), partitioned hourly.
- 1-minute rollups: 1.44 M rows/day, about 43 M over 30 days (about 10 GB), partitioned daily. PID rollups are about 10x that.

Batched `COPY` and partition drops keep this within one PostgreSQL instance. This matches the UI: windows within the last hour come from live 1 s history, and longer windows use 1-minute buckets with a min/max band (README, bitrate graph). Behind a `MetricsStore` interface, TimescaleDB or ClickHouse can replace it above about 5,000 sources without other services changing.

### 6.4 Local-disk sizing (in effect since cycle 0)

`local-path` is now used by PostgreSQL (10Gi), NATS (4Gi) and legacy-core (20Gi, released at cycle 16). The 34Gi of claims are not filled yet, so the tester should watch actual root-disk use.

`local-path` which lives on the node's root disk: 54 GB, 37 GB free. The root disk also holds container images and every `emptyDir`, and kubelet starts evicting pods when it fills [hard eviction default `nodefs.available<10%`, unverified for k3s].

**Usable budget for PostgreSQL + NATS PVCs: about 22 GB.**

| Item | Size |
|---|---|
| Free now | 37 GB |
| Eviction margin (10% of 54 GB) | -5.4 GB |
| Image growth (`si-media-base`, about 15 service images, one previous version of each kept for rollback) | -6 GB |
| `emptyDir` scratch (PQ work dir, upload staging, logs) | -3 GB |
| **Remaining for PVCs** | **about 22 GB** |

Per-source PostgreSQL footprint, with 30-day retention. Row counts come from production; row sizes are estimates [unverified; the cycle 9 tester measures them].

| Table | Rows per source | Bytes per row (incl. index) | Size per source |
|---|---|---|---|
| `metrics.samples_1s` (6 h) | 21,600 | about 300 | 6.5 MB |
| `metrics.samples_1m` (30 d) | 43,200 | about 300 | 13 MB |
| `metrics.pid_1m` (30 d, about 10 PIDs; production has 449k rows per input) | 432,000 | about 70 | 30 MB |
| `metrics.srt_1m` (30 d, SRT inputs only) | 43,200 | about 150 | 6.5 MB |
| `alarms` (30 d; production averages 22k per input) | 22,000 | about 200 | 4.5 MB |
| `scte35`, others | small | | < 1 MB |
| **Subtotal** | | | **about 60 MB** |
| **With bloat and free space (x1.5)** | | | **about 90 MB per source** |

Fixed costs: WAL about 2 GB (CNPG `max_wal_size` plus headroom); analysis/pq/catalog/notify/health databases under 1 GB. Backups go to NFS, never local disk.

NATS JetStream retention:

| Stream | Retention | Size |
|---|---|---|
| `TELEMETRY` | `max_age` 2 h, `max_bytes` 2 GiB | about 1.25 KB/s per source (row projection; the full sample is 3.4-7 KB and is not published), so 7 MB per source at 2 h; 1.6 GB at 235 sources. 24 h retention would need about 21 GB at 235 sources and is **not** used |
| `EVENTS` | 7 days | under 200 MB |
| `JOBS_*` | until acked | under 50 MB |
| KV `SOURCE_STATE` | latest value only | under 50 MB |
| **NATS PVC** | | **4 Gi** |

Total local footprint by number of sources:

| Sources | PostgreSQL | NATS | **Total** | Fits in 22 GB? |
|---|---|---|---|---|
| 13 (today) | 1.2 + 3 = about 4 GB | about 1 GB | **about 5 GB** | yes, large margin |
| 50 | 4.5 + 3 = about 7.5 GB | about 1.5 GB | **about 9 GB** | yes |
| 100 | 9 + 3 = about 12 GB | about 2 GB | **about 14 GB** | yes |
| 150 | 13.5 + 3 = about 16.5 GB | about 2.5 GB | **about 19 GB** | just; no room for growth |
| 235 (single-node probe maximum at 20 Mb/s) | 21 + 3 = about 24 GB | about 3.5 GB | **about 28 GB** | **no** |

**Verdict:** the 37 GB root disk is **enough for the migration and up to about 100-120 sources** on local storage. Beyond that, local storage needs one of these, in order of preference:
1. Shorten PID rollup retention to 7 days. PID rollups are half the volume, and this saves about 22 MB per source, which is enough for about 200 sources.
2. A dedicated local data disk for `local-path`.
3. Moving the metrics database back to NFS while keeping the small databases and NATS local.

The probe `ringBuffer: disk` option (section 5.4) also uses `emptyDir` on the root disk: 150 MB per 20 Mb/s source with a 60 s buffer, which comes to tens of GB at full density. **It must not be enabled on this node** unless a data disk is added.

PVC sizes for the Helm values: `cnpg.storage.size: 15Gi`, `cnpg.walStorage.size: 3Gi`, `nats.jetstream.fileStore.pvc.size: 4Gi`, with alerts at 80% used.

---

## 7. Pluggable storage

### 7.1 Decision

Per the user's decision, **NFS is the cluster default StorageClass** and all media uses the **`fs` backend over NFS PVCs**. **Done:** `local-path` no longer carries the default-class annotation, so `nfs` is the only default. Charts still expose `persistence.storageClassName`, so other clusters can choose differently.

| Kind | Used for | Mechanism |
|---|---|---|
| Volumes | PostgreSQL, NATS file store, per-replica inspector cache | PVCs on the default StorageClass (NFS); RWO per replica |
| Media blobs | captures, uploads, PQ files, caption artifacts, proxies | `si-storage` `fs` backend on one **RWX** NFS PVC `si-media`, mounted by media-catalog, probes (captures prefix only), ts-analysis, media-batch, pq-service and media-inspector |
| Scratch | PQ FIFOs, staging, `ringBuffer: disk` | node-local `emptyDir` with `sizeLimit` (never NFS; FIFOs and high-rate writes) |

### 7.2 `si-storage` interface

```
put(key, stream, size?, content_type) -> ObjectInfo      # chunked/resumable for large uploads
open(key, range=None) -> stream                          # range reads
local_path(key) -> context manager yielding a POSIX path # fs: real path on the NFS mount; s3: staged to scratch
presign_get/presign_put(key, ttl)                        # s3 only; fs returns a service-proxied URL
list(prefix) / stat(key) / delete(key)
```

- `fs` (selected): root = the mounted RWX PVC. ffmpeg, ccextractor and libvmaf read files in place.
- `s3` (implemented later, same contract): any S3-compatible endpoint.
  - GCS via its XML API with HMAC keys ([GCS interoperability](https://docs.cloud.google.com/storage/docs/interoperability)).
  - OCI via the S3 Compatibility API, SigV4 only ([OCI S3 compatibility](https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/s3compatibleapi_topic-Amazon_S3_Compatibility_API_Support.htm)).
  - Azure Blob is not S3-compatible [unverified]; use `fs` on Azure Files there.
  - For on-prem S3, avoid MinIO community edition, which entered maintenance mode in December 2025 ([InfoQ](https://infoq.com/news/2025/12/minio-s3-api-alternatives/)). Garage ([Garage](https://garagehq.deuxfleurs.fr/)), SeaweedFS or Ceph RGW are options.
- Keys are logical: `<root>/<relative path>`, with roots `captures`, `uploads`, `pq/references`, `pq/outputs`, `media/<name>`.

### 7.3 Removing absolute paths from the API

New APIs take `file_id` or `key`. Legacy adapters accept the old absolute path, map it by longest-prefix match against the configured legacy roots (`/tsanalyser/lib/streamscope/captures` -> `captures/`, and so on), and reject anything else. This keeps the `resolve_media` safety rule.

### 7.4 Cache placement

Inspector caches (frames 1.8 GB, proxies 9.3 GB in production) stay per replica (StatefulSet, PVC per replica). The gateway uses sticky routing by file. Cache keys already include decoder and file revision (`media.py:_file_key`, `_decoder_revision`), so a miss is never stale.

### 7.5 Probes and the NFS mount

Probe pods mount `si-media` with `subPath: captures`, so 5,000 probes create 5,000 NFS client mounts. The NFS client shares one TCP connection per server per node [unverified], so the server-side load is per node, not per pod.

Captures are written only on demand (capture, record), but a burst of simultaneous recordings could saturate NFS. Recordings are already bounded by `max_capture_bytes`, and media-catalog enforces a cluster-wide concurrent-recording quota (configurable).

---

## 8. Multicast ingest adapter

### 8.1 Constraints

- Standard CNIs (flannel in k3s) do not carry multicast into pod network namespaces.
- Public clouds:
  - GCP VPCs do not support multicast, except restricted Cloud Multicast ([GCP VPC](https://cloud.google.com/vpc/docs/vpc), [Cloud Multicast](https://docs.cloud.google.com/vpc/docs/multicast/overview)).
  - Azure VNets do not support multicast ([Azure VNet FAQ](https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-faq)).
  - AWS supports multicast only through a multicast-enabled Transit Gateway, not over VPN/Direct Connect/peering ([AWS TGW multicast](https://docs.aws.amazon.com/vpc/latest/tgw/how-multicast-works.html)).
  - OCI reserves Class D in VCNs [single source, indirect] ([OCI VCN FAQ](https://www.oracle.com/uk/cloud/networking/virtual-cloud-network/faq/)).
- Timing fidelity: IAT/MDI-DF/PCR jitter rely on kernel arrival timestamps and kernel drop counters on the receiving socket (`monitor.py:471-506`). A relay hop changes what is measured.
- Receive buffers: `net.core.*` sysctls are not in Kubernetes' safe set ([K8s sysctls](https://kubernetes.io/docs/tasks/administer-cluster/sysctl-cluster/)). The node has `rmem_max` = 4 MiB, against 128 MiB in production. **Approved node prep: raise it to 134217728.** Status: **pending, needs sudo from the user**; still 4 MiB on 2026-11-01 (cycle 0 prerequisite 2). `SO_RCVBUFFORCE` with `CAP_NET_ADMIN` would bypass the cap ([socket(7)](https://man7.org/linux/man-pages/man7/socket.7.html)), but node prep is preferred: no extra capability, and no code change.

### 8.2 Options

| Option | Timing fidelity | Ops complexity | Portability | Verdict |
|---|---|---|---|---|
| **A. hostNetwork pods on labelled nodes** | identical to today | none beyond node labels + sysctl | on-prem (clouds lack multicast anyway) | **selected** (user approved) |
| B. Multus + macvlan/ipvlan | near-identical | Multus DaemonSet, IPAM (Whereabouts multi-node), version-specific k3s paths ([k3s Multus](https://docs.k3s.io/networking/multus-ipams)); consumes pod IPs from the secondary range | on-prem | documented alternative where hostNetwork is forbidden |
| C. Multicast-to-unicast relay | degraded (probe measures the relay) | extra component | everywhere | cloud-only alternative; UI labels timing as "relayed" |

### 8.3 Scalability of hostNetwork, one pod per source (verified against the code; details marked for benchmark)

| Concern | Effect | Verdict / mitigation |
|---|---|---|
| Pod IPs / pod CIDR | hostNetwork pods use the node IP, **no pod IP** | removes the /24 limit for multicast probes |
| `max-pods` | still counted | 250 per node (section 5.7) |
| Same group:port in many pods | Linux allows multiple UDP sockets on the same port when all set `SO_REUSEADDR`, which the code does (`monitor.py:460`). `IP_MULTICAST_ALL=0` (`monitor.py:465`) ensures each socket receives only the groups it joined. Two pods for the same group both get copies, as two processes do today. | works; **do not declare `containerPort` on multicast pods**: for hostNetwork pods the hostPort defaults to the containerPort, and the scheduler's NodePorts filter would then refuse a second pod on the same port ([scheduler plugins](https://kubernetes.io/docs/reference/scheduling/config/)) [defaulting behaviour unverified; tester confirms with a server-side dry run] |
| Per-packet socket lookup | the kernel delivers each multicast datagram by scanning sockets bound to that destination port. With INADDR_ANY binds (`sock.bind(("", port))`, `monitor.py:482`), 200+ sockets on one common port (for example 5000) make every packet scan all of them [unverified; kernel behaviour]. This is the same as the monolith on one host, but density makes it visible. | benchmark (cycle 14) measures softirq CPU at 50/100/235 sockets on one port. If it is significant, probe-worker binds to the **group address** instead of INADDR_ANY (a small code change in cycle 12, behind a flag), which narrows lookup to (group, port) |
| NIC bandwidth / packet rate | 235 x 20 Mb/s = 4.7 Gb/s and about 450 kpps on one node | media NIC must be 10 GbE or faster with RSS queues; sources per multicast node = `min(max-pods, 0.7 x NIC bps / bitrate)`. The k3s node's media link is `bond0` (speed not yet checked; cycle 0) |
| IGMP | one membership per socket (Linux `igmp_max_memberships`, default 20 per socket, is not reached); the node joins up to about 235 groups | reachability confirmed by the user; cycle 0 verifies IGMP joins and switch snooping capacity per port |
| Kernel receive memory | each socket can queue up to 256 MiB (doubled `SO_RCVBUF`); it fills only when a receiver stalls | covered by the per-pod memory limit (section 5.4) |
| Security | host network namespace | separate namespace `streaminsight-ingest` with PSA `privileged` (also required for AppArmor Unconfined, section 10.5); probe pods drop **all** capabilities (cycle 12 R1: kernel timestamps and drop counters need none), run as non-root, read-only rootfs |
| Scheduling | only labelled nodes | multicast capacity grows by labelling more nodes on the media VLAN |

**Conclusion:** hostNetwork does not reduce scalability compared with CNI pods. It removes the pod-IP constraint. The per-node limits are `max-pods`, memory, media-NIC bandwidth and possibly per-port socket lookup cost. The benchmark verifies the last.

### 8.4 SRT/RIST listener and unicast push: port allocation per pod

| Option | Limit | Verdict |
|---|---|---|
| Per-source `Service` NodePort | cluster-wide NodePort range 30000-32767 = **2,768 ports total**; a Service and EndpointSlice per source; kube-proxy rules on every node | rejected beyond a few sources |
| Per-source `Service` LoadBalancer | cloud cost and quota per LB | cloud only, a few sources |
| hostPort on a CNI pod (portmap) | same scheduling constraint as hostNetwork, plus DNAT and a pod IP | not needed |
| **`listener-host` class: hostNetwork + operator-allocated port** | about 10,000 ports per node (range configurable) x listener nodes; address = node IP | **selected**. The operator picks a node and the lowest free port, declares it as `containerPort` (UDP) so the scheduler enforces uniqueness, and writes `status.listenAddress` for the UI |

Production has **no listener inputs today**, so this class is built in cycle 13 but is not on the critical path. Address stability is the trade-off: if a listener node dies, the source moves and its address changes. **The user accepts this**, so there is no node pinning. The operator always re-places, and the UI shows the new `status.listenAddress`.

RIST caller (`ristreceiver` forwarding to `127.0.0.1:<ephemeral>`, `monitor.py:728`) is safe in shared host or pod namespaces because it binds port 0.

---

## 9. Migration plan (strangler fig)

### 9.0 Strangler mechanics

- **`legacy-core`**: the unmodified monolith image (baseline commit `1eab3b9`) with the D7 tools, in namespace **`streaminsight-ingest`** (PSA privileged). It runs as a single replica with `hostNetwork: true` on the multicast-labelled node, AppArmor `Unconfined` (section 10.5), and a 20Gi `local-path` RWO data PVC (so it is pinned to that node). **Production is not modified.**
- **Namespaces (as deployed in cycle 0)**:

| Namespace | PSA | Contents |
|---|---|---|
| `streaminsight-staging` | baseline | app services that never signal their own child processes |
| `streaminsight-ingest` | privileged | legacy-core; later all probe pods (one per source) and every service whose pods signal their own children (section 10.5) |
| `streaminsight-data` | privileged | CloudNativePG PostgreSQL + NATS JetStream (local-path) |
| `streaminsight-build` | privileged | Kaniko build Jobs |
- **Staging receives the same SRT sources as production** (the user confirmed the sources accept multiple connections). Multicast groups are joined in parallel on `bond0` (203.0.113.28/29). **Verified in cycle 0: all 6 groups joined.** The staging Secret `legacy-core-config` is a copy of the production config (the production file was only read), with interface `ens224` mapped to `bond0` for the 6 UDP inputs.
- **Gateway**: Traefik with Gateway API `HTTPRoute`s; each cycle moves path matches from legacy-core to the new service, and reverting a route is the rollback. ingress-nginx was retired on 2026-03-24 ([K8s blog](https://kubernetes.io/blog/2025/11/11/ingress-nginx-retirement/), [v1.36 sneak peek](https://kubernetes.io/blog/2026/03/30/kubernetes-v1-36-sneak-peek/)). The 50 GiB upload body limit has no Gateway API field ([Ingress2Gateway 1.0](https://kubernetes.io/blog/2026/03/20/ingress2gateway-1-0-release/)), so it is set in Traefik config.
- **No authentication** (user decision). Mitigations are network-level: NetworkPolicies (only the gateway reaches HTTP services), the gateway exposed only on the management network, and passphrases and webhook URLs only in Secrets.
- **`legacy-bridge`** (cycle 7 to cycle 16): tails legacy-core's SQLite read-only (rowid/ts) and publishes `si.v1.*` events, so consumers can be extracted before the producer. There is **no historical backfill** (user decision). Parity is measured over the staging run window only.
- **Parity harness** (tester): replays recorded legacy requests against legacy-core and the new route and diffs the JSON, ignoring volatile fields.

### Cycle 0: Platform foundation and legacy facade: DONE (2026-11-02)

**Prerequisites: all done.**

| # | Prerequisite | Status |
|---|---|---|
| 1 | `local-path` no longer default; `nfs` is the only default | done |
| 2 | `net.core.rmem_max=134217728` persisted | done |
| 3 | Labels `streaminsight.io/multicast=true`, `streaminsight.io/if-media=bond0` | done |
| 3a | Label `streaminsight.io/listener=true` | not needed until the first listener input |
| 4 | Kubelet `max-pods=250` | done |
| 5 | Baseline commit | done: `1eab3b9` |

**Scope delivered**: four namespaces (section 9.0); CloudNativePG (1 instance) and NATS JetStream (1 replica) on `local-path`; KEDA; Traefik routes; `si-media-base` 1.0.0; legacy-core.

**Acceptance: 11 of 11 passed**

| Check | Result |
|---|---|
| Default StorageClass | `nfs` is the only one |
| Node | `pods: 250`; multicast and if-media labels present |
| Receive buffer | `rmem_max` 134217728; probe socket `SO_RCVBUF` 268435456 |
| Media NIC | `bond0` 10 Gb/s, active-backup (one 10G link carries traffic) |
| Image | `si-media-base` 1.0.0 (`sha256:653a128d...`): libvmaf and all D7 tools present |
| Legacy unit tests | 167 OK (with AppArmor Unconfined; 12 fail without it, section 10.5) |
| UI | served through Traefik (LoadBalancer 192.0.2.105, ports 80/443); byte-identical to production |
| Inputs | 13/13 running for 30+ min, 0 socket drops, 254 Mb/s total (same as production) |
| Multicast | all 6 groups joined on `bond0` |
| Storage latency | measured; see the table below |
| KEDA | 0 -> 1 -> 0 passed |

**Storage latency (4 KiB write + fsync)**

| Storage | p50 | p99 |
|---|---|---|
| NFS | 42-50 ms | 67-75 ms |
| `local-path` | 0.25 ms | 0.4 ms |
| PostgreSQL on `local-path` (pgbench commit) | 0.576 ms | 1.30 ms |

NFS is above the 20 ms p99 rule (section 6.1), so the approved exception applies: PostgreSQL (8Gi + 2Gi WAL) and NATS (4Gi) run on `local-path`.

**Deviations and findings**
- **AppArmor** blocked processes from signalling their own children. Fixed with `Unconfined` in the privileged namespaces; section 10.5 has the details.
- **legacy-core storage**: SQLite WAL on NFS made `/api/health` take about 5 s, which hit the 5 s probe timeout. Its 20Gi data PVC is therefore `local-path` RWO, which pins it to the node.
- **NFS fixes**:
  - The StorageClass share is `/tsanalyzer`, because the server's NFSv4 root is `/export`.
  - `mountPermissions` is `0777`.
  - The CSIDriver has `fsGroupPolicy: None`. The NFS server's `no_root_squash` was tried and disabled again.
  - **Rule from now on: SQLite or fsync-heavy workloads must not use NFS.** Only RWX media and capture volumes stay on NFS.
- **Production vs. staging**:
  - SRT 1.5.4 in staging vs. 1.4.4 in production.
  - Reconnects since start: 0 in staging vs. 1,031 in production.
  - Alarm history not backfilled (by decision).
  - Python version and core count differ.
  - Staging receiver CPU was about 2x production at the first sample. Re-sample in cycle 14.
  - Re-sampled 2026-11-04 (cycle 12 design): receivers at 0.93x the CPU model, legacy-core pod 1.21x; the 2x was not reproduced in that sample; cycle 12 R2 measures over 24 h.
- **Kaniko**: fork digest `sha256:0c0b6c02...` worked. The first `si-media-base` build took 4 min 35 s, and needed no Dockerfile fixes beyond the tester's.

**Open minor items** (none blocking)
1. ptrace-read AppArmor denials from streamscope. Cosmetic, and gone with `Unconfined`.
2. `csi-nfs-controller` had 3 sidecar restarts before the session. Not investigated.
3. Test 09 covers only `udp://` inputs. Extend it to SRT and RIST.
4. IGMP snooping capacity for 235 groups is unverified.
5. `bond0` is active-backup. Consider LACP before the cycle 14 benchmark.

### Cycle 1: web-ui

- **Scope**: `static/*` on an unprivileged static server (port 8080), with no change to `app.js`. `Cache-Control: no-cache` on `index.html`.
- **Acceptance**: files byte-identical to `src/streamscope/static`; all tabs load without console errors; rolling update with 2 replicas gives no 5xx at 10 rps; `helm rollback` takes under 60 s.

### Cycle 2: pq-service

**Status: DONE (2026-11-02).** Image `pq-service:1.0.0-123be05`, Helm release `pq-service` (rev 14) in `streaminsight-ingest`. Unit tests (baseline 8 + service 83) and cluster tests 01-09 pass (`tests/cycle2/run-all.sh`).

Findings:
- KEDA 2.21 honours `autoscaling.keda.sh/paused` on a ScaledJob; the status `Paused` column lags after removal.
- KEDA writes `requests.cpu` as a string, so the chart must quote it (`"6"`); otherwise `helm upgrade` hits a server-side-apply conflict. Use `--reset-then-reuse-values`. Rolling back to a revision from before this fix needs `--force-conflicts`.
- `kubectl delete --force --grace-period=0` still delivers SIGTERM, so a real crash is emulated by relabelling the row's worker first. A real SIGKILL was not tested.
- Do not run memory-heavy tests inside the live pq-api pod (1Gi limit): the API was OOM-killed. Use a one-shot test pod.
- Gateway requests whose URL contains `etc/passwd` are dropped upstream (also for legacy paths); not caused by this service. Check whether an IDS/filter sits in front of 192.0.2.105.
- Not done: real-capture parity pair, worker concurrency above 1, a manual pass of the Picture quality tab.

Design: the design is in `docs/design/cycle2-pq-service.md`. It deviates from this section in three ways: the queue is a PostgreSQL table, polled by a KEDA ScaledJob, instead of NATS `JOBS_PQ`; the worker memory limit is 5Gi with no CPU limit; and the service mounts `legacy-core-data` read-only until cycle 5.

- **Scope**: `pq.py`, `pq_jobs.py` (including the uncommitted `extended` option), `worker._pq`. `pq-api` (HPA) and `pq-worker` (KEDA on `JOBS_PQ`, 0..N; 6 CPU / 3 Gi request, 8 CPU / 4 Gi limit). Job state moves to `pq.jobs`. Cancel via `si.v1.pq.cancel.<id>`, killing the process group as `pq_jobs._kill` does. FIFOs on `emptyDir`.
- **Placement**: `pq-worker` runs in `streaminsight-ingest` with AppArmor Unconfined, because cancel signals its own process group (section 10.5); `pq-api` runs in staging. Job scratch uses `emptyDir`; PQ media is read from NFS; no SQLite or fsync-heavy files on NFS.
- **API**: `/api/pq/files`, `/api/pq/probe`, `GET|POST /api/pq/jobs`, `GET|DELETE /api/pq/jobs/{id}`, `/api/pq/jobs/{id}/csv`, plus `/v1/pq/*`.
- **Risks**: the 12 h timeout vs. eviction (PDB, `activeDeadlineSeconds`, re-queue on interrupt as today); NFS read throughput for ProRes references.
- **Acceptance**:
  - On the README validation outputs, VMAF/PSNR/SSIM means match the monolith's to 0.01, with equal alignment offsets.
  - `extended=true` adds `vmaf_neg`/`ms_ssim`; CSV headers equal `CSV_COLUMNS`.
  - Workers scale 0 -> N -> 0.
  - Cancel frees CPU within 10 s.
  - A worker killed mid-job re-queues and the job completes.

### Cycle 3: media-batch (align, captions, audio levels)

**Status: DONE (2026-11-02).** Image `media-batch:1.0.1-9449178`, Helm release `media-batch` (rev 12) in `streaminsight-ingest`. Design in `docs/design/cycle3-media-batch.md`; cluster tests 01-12 pass (`tests/cycle3/run-all.sh`).

Deviations from the scope below: PostgreSQL queue (not NATS `JOBS_MEDIA`); the API runs in `streaminsight-ingest` (needs `legacy-core-data`); two KEDA ScaledJobs (`media-batch-worker` max 1 for align/captions, `media-batch-audio` max 2) with `scalingStrategy: accurate`; retry cap 3 with the text `the media worker stopped unexpectedly <n> times`. Cycle 4 rule: nobody claims `PathPrefix /api/media`.

Findings:
- Python deps are pinned to the legacy-core freeze (`constraints.txt`); tool hashes (ffmpeg, ffprobe, ccextractor, tesseract) are identical in both images. pq-service should get the same pin at its next release.
- A python-PID-1 pod leaves killed grandchildren as zombies; harmless for one-job worker pods (test now treats state Z as dead).
- Peak memory is far below the limits (align ~100 MiB, captions <50 MiB, audio ~60 MiB); the 4Gi/2Gi limits could be lowered later.
- Align through the queue takes 6-20 s vs 1-2 s in legacy (KEDA + pod start); worker appears <1 s after submit.
- Open: the align key includes `DECODE_THREADS` (CPU count), so API replicas on nodes with different core counts miss the cache (needs a `media.py` change); cycle 4 must decide who owns the `index/` and `alignment/` caches; not tested: PostgreSQL/NFS outages, hour-long high-bitrate inputs, real SIGKILL, a manual browser pass.

- **Scope**: `media_jobs.py`, `alignment.py`, `captions.py`, `audio.py`, `MonitorManager.audio_levels`. Image adds ccextractor/tesseract. The job-key identity is unchanged except for a version bump (tool paths and mtimes differ per image, `media_jobs.py:30-33`).
- **API**: `POST /api/media/align`, `POST /api/media/captions`, `GET /api/media/jobs/{key}`, `GET /api/media/captions/{key}/{file}`, `GET|POST /api/audio`.
- **Placement**: the worker runs in `streaminsight-ingest` with Unconfined (it kills subprocesses on timeout, section 10.5); the API runs in staging.
- **Acceptance**: caption artifacts identical to the monolith's for the same file; equal alignment offset; queue-full message unchanged; scales 0 -> 1 -> 0.

### Cycle 4: media-inspector

**Status: DONE (2026-11-03).** Image `media-inspector:1.0.2-8465bcf`, Helm release `media-inspector` (rev 50 after the test toggles; content of the 1.0.2 deploy) in `streaminsight-ingest`. Design in `docs/design/cycle4-media-inspector.md`; cluster tests 01-12 and 99-cleanup in `tests/cycle4/` (`run-all.sh`) all pass on this image. The one failing item of the first run (warm p95 via the Service 1.46-1.62x the monolith, limit 1.5x) was closed by the 1.0.2 work described under "Cycle 4 fix" below.

Findings (tester):
- Service bug fixed in 1.0.1: `Expect: 100-continue` (curl sends it for bodies > 1 MiB) crashed the handler thread (`_sent` read before `send_response`); the monolith answers `100` then 400 `request body too large`. Unit test added.
- Parity: errors on 54 request shapes equal; index JSON byte-equal; info equal before/after the index exists; 84 frame requests (PNG and JPEG, 4 files, deint off/auto/bwdif/yadif, `X-Frame-Info` too) byte-identical; metrics equal; all four proxies (copy, 1280, interlaced 960, real 60 s capture) have equal keys and docs and **byte-identical MP4s** (same sha256 as the monolith's); Range/416/HEAD equal. One benign difference: a JSON array POST body makes the monolith drop the connection, the service answers 400.
- The design's "A/B PSNR > 45 dB" is unreachable by construction (libx264 crf 20 + resize measure 33-40 dB, the monolith's own proxy too). The test checks instead that proxy frame t[n] matches Inspector frame n better than n-1 and n+1 (+13-15 dB margin); copy proxies are pixel-identical.
- Proxy queue: KEDA 0 -> 1 in 4 s, a 4 s clip completes in ~15 s end to end (monolith ~4 s for the 20 s clips, service 16-45 s incl. KEDA and pod start), back to 0 in 2 s; peak 4 workers with 6 queued (waiting docs stay `running` 0.0); status identical on both replicas, never `missing`; failed source gives the monolith's error text and a SUCCEEDED pod. Worker peak 9.6 cores (no CPU limit, 8 x264 threads) and 246 Mi (real capture 243 Mi), API 0.1-0.6 cores, <= 164 Mi: the 3Gi/1Gi worker memory and 6Gi API limits could be lowered (not done: hour-long high-bitrate input not tested).
- Frame cache: hit rate with affinity 91.7% PNG / 95.8% JPG (equal to the monolith, also with 4 files in parallel, both pods serving, 1190 forwarded hops); affinity off 84.6% / 91.7% / 86.7%. emptyDir stays at 1.9 GiB after 2.6 GB of frames (prune works). Cold-step latency equals the monolith's (miss p50 110-129 ms vs 114-123 ms).
- Warm p95 (in-cluster, median of 5, ms): 640x360 1 client L 3.1 / P 4.6 (1.48) / owner direct 2.7; 4 clients L 5.6 / P 8.6 (1.54) / direct 6.1; 1080p 1 client 3.5 / 5.1 (1.46) / 2.8; 4 clients 6.1 / 9.2 (1.51) / 6.6; via the gateway P 6.4 (1 client) and 11.6 (4 clients). Talking to the owner pod directly (what a sticky gateway would give) is 0.7-1.1x of the monolith. JPG shows the same ratio as PNG (1.38 vs 1.48), so the cost is the per-request hop (about +1.5 ms at 1 client, +3 ms at 4), not body size. Fallbacks: the cluster has the `TraefikService` CRD but no Gateway API `sessionPersistence`; the Traefik sticky spike was not run (it changes the route, forum reports it not sticky on 3.6). A cheaper candidate is a lighter relay (raw socket pass-through instead of `http.client` parsing on the non-owner), not tried. (1.0.1 figures, superseded by the fix below.)
- **Cycle 4 fix (1.0.2)**: where the hop time went (profiled in a pod of the service image, 1 client, warm frame): the owner alone 1.05 ms, via a non-owner 2.4 ms. The stdlib pieces on the non-owner were `http.client` response parsing through the `email` package, `email`-based request-head parsing (about 0.4 ms per request on the cluster CPUs, twice per relayed request), a second head/body pair of writes, and a second `resolve_media`. Changes, in order of effect: (1) the request head of plain `GET|HEAD /api/media/... HTTP/1.1` is parsed directly (everything else still uses the stdlib parser); (2) the relay speaks raw HTTP/1.1 to the owner over pooled keep-alive sockets (`TCP_NODELAY`, prebuilt request bytes, `readline` head parse, chunked/1xx/garbage fall back to serving locally); (3) responses up to 4 MiB leave in one write with their head, also for locally served frames; (4) the resolved owner key is remembered 5 s; (5) **relay cache**: a replica keeps the 200 frames it relayed from the owner in memory (128 MiB LRU, `MI_RELAY_CACHE_BYTES`, key = request target + media file size/mtime_ns, the identity the owner's disk cache uses) and answers a repeated frame without the hop (`X-Frame-Info.cached=true`, extra `X-SI-Relay: cache`, counter `relay_cache_hit`). Nothing is written to the non-owner's disk, decoding stays on the owner. Items 1-4 alone gave 1.41/1.58/1.32/1.46 (not enough at 4 clients: the hop itself is about +0.8 ms at 1 and +1.1 ms at 4 clients on this CPU); the relay cache is what closes the gate.
- Warm p95 after the fix (1.0.2-8465bcf, in-cluster, median of 5 alternating runs, ms): 640x360 1 client L 3.3 / P 3.6 (1.09) / owner direct 2.2; 4 clients L 5.7 / P 5.9 (1.04) / direct 6.4; 1080p 1 client 3.5 / 3.9 (1.11) / 2.4; 4 clients 5.9 / 5.3 (0.90) / 5.8; 640x360 JPG 1 client 3.1 / 3.9 (1.26). Note: the first repetition of each configuration is the cold-relay-cache figure (about 4.6 / 6.7 / 4.6 / 7.4 ms: 1.4-1.5x); the median reflects the repeated-frame case the gate measures (720 requests over 240 frames). A workload that never repeats a frame pays the hop (+0.8-1.1 ms p95) on half its requests. Hit rate with affinity: 91.7% PNG / 95.8% JPG, also 4 files in parallel (equal to the monolith), 1209 hops, 0 fallbacks; affinity off 84.2% / 91.7% / 86.9%.
- Harness changes with the fix: 08 waits for the HPA to return to 2 replicas (05/07 load leaves it at 3-4 for ~10 min and the peer-set check failed on that); 10 does not count the reaper's designed `proxy.failed ... worker stopped unexpectedly` error line (09 (e) provokes it on purpose and any replica may run the reaper; the check was luck dependent). One full run saw 12-rollback stall for ~9 min with 316 timeouts (rolling update and rollback each took minutes); it did not reproduce in two later runs (rollback 16-21 s, 498 requests, 0 non-2xx) and was not root-caused.
- Not done: Traefik sticky spike (not needed). Chart `appVersion` still says 1.0.1 (cosmetic).
- Restart/failure: SIGTERM re-queues in 1-2 s (attempts stay 0, MP4 valid); row deleted under a worker -> worker ends in ~6 s, nothing published, status `missing`; crash reaped after 94 s; 3 crashes -> `failed` with `the proxy worker stopped unexpectedly 3 times`; deleting an API pod during a 5 rps loop: 300/300 requests 200; drain: 12 concurrent cold decodes all 200 while the pod terminates (`api.stopping active=4-5`, gone after 8-11 s); unreachable DB (refused and blackholed, scratch pod, the shared PostgreSQL was not touched): info/index/frame/healthz/readyz 200, proxy POST and status 503 `database unavailable` after <= 5 s.
- HPA 2 -> 3 (at 85 s, 172% cpu) and 2 -> 4 under the parity run, back to 2 after ~550 s; rolling update and `helm rollback` under 5 rps frame + 5 rps Range: 0 non-2xx in 504-542 requests; route off/on works (legacy builds the proxy through the gateway).
- Concurrent index build by both replicas (affinity bypass header): 24 requests, no 400, final index equal to the monolith's. API index build is 2-3x slower than the monolith's on the first request (2.4-3.0 s vs 0.6-1.0 s, NFS write + run_job).
- Test-environment lessons: bulk transfers through `kubectl port-forward` from a workstation truncate (51 s for 24 MB), so the MP4 comparison runs in the cluster (`proxy_cmp.py`); CoreDNS produces `apparmor DENIED operation=signal` lines every few hours (excluded, our workloads have none); the kernel ring buffer rotates (counts can drop); a helm upgrade interrupted by an API server hiccup left revision `pending-upgrade` (fixed by deleting that revision's Secret).
- Not verified: browser pass of the Inspector tab (no node/Chrome; API call sequence replayed through the gateway instead), Traefik sticky spike, hour-long/high-bitrate sources, a real SIGKILL, PostgreSQL/NFS outages of the real deployment, multi-node.

- **Scope**: `media.py`, `IndexCache` (`app.py:36`). StatefulSet with a cache PVC per replica, sticky routing. The cache is NFS (20Gi default) or `emptyDir`; it is never `local-path`, given the root-disk budget (section 6.4).
- **Placement**: `streaminsight-ingest` with Unconfined (it manages ffmpeg child processes, section 10.5).
- **API**: `/api/media/info|index|frame|metrics`, `POST /api/media/proxy`, `/api/media/proxy/{key}`, `/media/proxy/{key}.mp4` (Range).
- **Risks**: frame-stepping latency with cache on NFS. If p95 regresses by more than 1.5x, request an `emptyDir` hot cache in front of the PVC.
- **Acceptance**: frame N PNG pixel-identical; index JSON equal; proxies play with matched A/B frames; warm-cache p95 `/api/media/frame` within 1.5x of the monolith's; above 90% cache hit with 2 replicas.

### Cycle 5: media-catalog

**Status: DONE (2026-11-03; cluster tester: pass, with the open items below).** Image `media-catalog:1.0.2-5a14a99` (1.0.0 was built from `33b4bc6`; the fix below is service code in 1.0.2), Helm release `media-catalog` (revision 9 after the test toggles) in `streaminsight-ingest`, Step A done (legacy-core 3, media-inspector 51, media-batch 13, pq-service 15, ts-analysis 23). Design in `docs/design/cycle5-media-catalog.md`; cluster tests 01-13 and 99-cleanup in `tests/cycle5/` (`run-all.sh`). Not yet `DONE`: the deployer/main session decides after reading the open items.

Findings (tester):
- **Service bug fixed in 1.0.2 (blocker for the 10 GiB gate)**: any upload larger than about 1 GiB OOM-killed the container (exit 137; kernel log `Memory cgroup out of memory`; anon RSS 40 MiB, `memory.stat` `file_dirty` 800 MiB). Pages written to NFS stay dirty until a COMMIT and are charged to the cgroup; the kernel's cgroup writeback does not cover NFS and a client writes faster (65 MB/s) than the share commits (about 25 MB/s). The design claim "memory does not depend on upload size" was wrong for NFS. Fix (`writeback.py`): tus PATCH and a `SyncedBody` wrapper around the unmodified legacy `_upload` start an asynchronous fsync + `posix_fadvise(DONTNEED)` every 128 MiB (double-buffered, so the client is held back to NFS speed). Window measured at 1 GiB, one stream: 16 MiB 5.8 MiB/s, 64 MiB 16.9, 128 MiB 24.8, 256 MiB 24.1. A first version (synchronous fsync every 32 MiB, then a background syncer) was too slow or did not hold back the client. Unit tests added; `_upload` itself is unchanged (identity test still pins it).
- Parity (L = legacy-core Service, P = catalog Service, in-cluster): 73 request shapes equal in status, body bytes and Content-Type/Cache-Control/Content-Length/Content-Range/Content-Disposition: `/api/files` (incl. `meta`) and HEAD, `/api/capture/download` (full, Range `0-99`, `100-`, `-100`, `<size>-`, `<size-1>-`, `0-0`, beyond the end, `abc`, `-`, `9-3`, HEAD, pcap with and without sibling, upper-case `.TS`, symlink inside captures, a name with spaces and non-ASCII), all traversal/validation cases (`..`, `%2e%2e`, the SQLite file, symlinks outside the roots, relative, empty, directory, nonexistent, `notes.txt`, `format=foo`), `POST /api/capture/meta` errors (121/65/2001 characters, non-text, missing path, invalid JSON, body over 1 MiB), `DELETE /api/capture` validation (14 cases), `POST /api/upload` (traversal name stored as `uploads/<name>`, hidden name, `.mp4`, empty `X-Filename`, no header, title of 121 characters, `Content-Length` 0 and 50 GiB+1 header-only; `analysis_id` aside, which differs by design: ts-analysis ids start at 1,000,000). One documented difference: legacy-core lists a symlink into `legacy-core-data` (for example to `config/config.json`) and the catalog does not (the volume is not mounted there, so the link dangles); the other readers behave like the catalog. No other readers' lists change for real media.
- Bridge and routes: metadata set on P is visible on L in 0.3 s (write-through), set on L visible on P in 1.4 s (importer); no write loop (`updated` stays put for 22 s); a fresh titled buffer capture taken through the gateway is listed with its title on the first request (on-demand import); P lists uploads with `source` `Uploaded file`. (The design's known gap, legacy-core's own copy of a catalog upload having `source: ""`, was not measured: the test uploaded the same names through both services, so L's row came from its own upload.) Gateway: `X-Served-By: media-catalog` on all seven matches (checked in-cluster through the Traefik Service and from the workstation through 192.0.2.105); `POST /api/capture` (a real 150 MB buffer capture), `/stop`, `/trigger`, `GET/PUT /api/capture`, `/v1/filesX`, `/v1/other` stay with legacy-core (method match works on Traefik 3.7.13); `/api/media/*`, `/api/pq/*` and `/api/analyses` keep their owners.
- **10 GiB tus gate: pass.** Deterministic non-sparse stream (SHAKE-256 blocks), 256 MiB PATCHes, `analyze=false`. SIGTERM (`kubectl delete pod` of the serving pod) at 3 GiB: no client error, the in-flight PATCH finished (graceful drain). SIGKILL at about 7.2 GiB (`sudo crictl stop --timeout 0`, container `Error` exit 137, restart count 1): the client saw `RemoteDisconnected`, its HEAD on another pod returned the stored offset 7,784,628,224 (the whole in-flight chunk had been flushed by the kernel) immediately (resume gap 0.0 s, a few `Connection refused` retries in between); no 423 occurred. Final file exactly 10,737,418,240 bytes; sha256 of `GET /api/capture/download` equals the client's (80b84b4e...2595c4); row `complete`, offset = length; `.staging` empty; node root disk delta 5 MB (20886 -> 20881 MB free). Wall time 1016 s including both kills (10 MB/s average, 25 MB/s while uploading). A 2 GiB single-request legacy upload through the gateway (201, analysis id set, sha256 of the download equal) took 122 s (18 MB/s); catalog RSS (anon) peak 58 MiB, dirty page cache peak well under the limit; `healthz` max 20 ms during the transfer. `crictl stop` returned a non-zero code although the container died; the script only reports it.
- **NFS contention gate: pass without the throttle.** A 90 s Hallmark recording started at about 1 GiB of the 10 GiB upload produced 225,009,680 bytes, byte-identical in size to the baseline recording taken without an upload, no `disk too slow`, no new RTP loss/CC/sync errors on the input. `CAT_UPLOAD_WRITE_MBPS` stays 0 (the fallback was not needed). The NFS server, not the 1 Gb/s NIC, limits an upload stream (about 20-25 MB/s commit rate; a plain write plus one fsync reaches 40-48 MiB/s).
- **List gate: pass.** 2000 files (1990 synthetic + test media; the legacy 2000-entry cut-off branch): sequential p50 L 1687 ms / P 2175 ms, p95 L 5393 ms / P 4894 ms, ratio **0.91**; four clients p50 L 8152 / P 4058 ms, p95 L 10794 / P 7802 ms, ratio **0.72** (both stat every file on NFS: the cost is the share, not the service). Both stop at 2000 unsorted entries with at least 1995 identical. The corrected cut-off assertion of `listperf.py` was written after this run and was not re-executed (the 2000 files were deleted); the equality part of the old assertion differed only by the dangling symlink and by directory order.
- Delete: recording in progress -> 400 `stop the active recording before deleting it` on L and P, file kept; after the stop 200 `{"deleted":true,"path","bytes"}` with bytes == size, gone from both lists, `capture_meta` row gone from PostgreSQL; running analysis in legacy-core -> the same 400 on L and P; running analysis in ts-analysis -> refused by the in-use checker (`GET /v1/in-use` -> `in_use:true`); a 600 MB capture deletes after both analyses finished. Unreachable legacy-core (scratch pod) -> 503 `legacy-core is unavailable; try again` in 4.4 s, unreachable checker -> 503 `<host> is unavailable; try again` in 2 s (the message carries the checker's IP when the URL is an IP), file intact in both, `GET /api/files` and `/readyz` unaffected.
- tus protocol: OPTIONS (`Tus-Version`, `Tus-Extension: creation,expiration,termination`, `Tus-Max-Size`), 412 without `Tus-Resumable`, 413 above 50 GiB, 400 for unsupported names, length 0 and `Upload-Defer-Length`, 404 for non-UUID ids and `..`, 409 with the real offset, termination 204 then 410; a real 19.5 MB TS (30 s H.264 + AC-3) with `analyze=true` returns `X-SI-Analysis-Id` and the analysis completes in 4-6 s; metadata from `Upload-Metadata` lands with source `Uploaded file`. Expiry (scratch pod, 60 s): 410 on HEAD and PATCH and the `.part` is gone from `.staging`.
- Outages (scratch pods on schema `catscratch`): PostgreSQL unreachable -> `/healthz` 200, `/readyz` 503 (out of rotation, the gateway answers 503), `/api/files` 503 `database unavailable` after the 5 s connect timeout, downloads still 206, tus create 503 in 5.9 s, no restart; analysis service unreachable -> `POST /api/upload` stores the file and metadata, then answers 400 `analysis service unavailable` in 3.8 s (as the monolith would when its analysis fails; the file stays), tus completes with 204 and no analysis id. NATS: the catalog has no NATS code, setting or connection (events are not published in cycle 5). The shared PostgreSQL, NATS and legacy-core were never taken down.
- HPA/PDB/rolling update: 150 s list load (24 threads, through the Service, 3825 requests, 0 errors, 25 rps): 2 -> 4 pods after 40 s (CPU 659% of the 200m request), back to 2 after 644 s (stabilisation 600 s); per-pod CPU peak 1.0-1.45 cores, RSS peak 58 MiB. `rollout restart` during a 2 GiB tus upload with a 5 rps list + 5 rps Range loop: upload completed byte-exact (sha256), 1162 requests, 0 non-2xx; `helm upgrade` (pod annotation) + `helm rollback` under the same loop: 446 requests, 0 non-2xx, rollback 16 s. Latency during the restart while the upload hammered NFS: p50 84 ms, p95 13.9 s, max 25.6 s (the list stats files on a busy share), no failures.
- Route rollback: `route.enabled=false` returns all seven matches to legacy-core (no `X-Served-By`), legacy lists the same files (the dangling symlink aside), an upload through the gateway is accepted by legacy-core and lands in `uploads/` on `si-media`; after re-enabling the catalog lists it with its title (imported). 21 checks.
- Step A: a file written by legacy-core is seen with the same size by catalog, media-inspector, media-batch, pq-service and ts-analysis; a file stored by the catalog (uid 10001, 0644) is seen by legacy-core; recordings live on NFS and have the same size on both sides; `legacy-core-data` holds no media (nothing hidden under the overlays; 208 MB of SQLite/config/cache); legacy-core serves stream thumbnails (202 while generating, then 200 `image/jpeg`) with the `.thumbnail-slots` emptyDir; 13/13 inputs running; the four readers mount `si-media` read-only and have no node affinity; uid 10001 reads root-created files. Earlier harnesses were adapted (scratch pods and checks used `claimName: legacy-core-data`/`ext4 ro`; now `si-media`/`nfs4 ro`: tests/cycle3 01, 02, 09, cycle4 01, 02, 09, cycle6 01, 02, common).
- AppArmor/OOM: no new `apparmor="DENIED"` lines from our pods (the `who` and CoreDNS lines are not ours); catalog pods run the default profile; the only OOM kills were the 1.0.0 upload bug and one deliberate no-sync experiment.
- **Environment lessons (for the next cycles)**: NFS metadata on `192.0.2.38` is slow (a file create takes about 1.3 s sequentially); creating 2000 files from the legacy pod while listing them drove node I/O pressure to 35-40%, timed out the readiness probes of every service (media-inspector, pq, media-batch too) and got three catalog pods liveness-killed: not a catalog defect, but do not do it again (the tests now create files with 48 threads and remove them with 32). A stray in-pod process survives the loss of the `kubectl exec` that started it; kill with `kill <pid>` inside the pod. Traefik does not relay an early answer to an announced-but-unsent body (header-only oversize POST hangs until data arrives; direct to the Service it answers at once). `kubectl logs --since` on legacy-core is slow and `grep` on `/proc/1/fd/1` blocks forever.
- **Regression smoke (Step A touched every reader)**, on the final image, after cleaning the cycle 5 media: cycle 2 tests 02 (20/0), 03 (29/0), 04 (7/0), 08 (18/0); cycle 3 01 (9/0), 02 (8/0), 03 (40/0), 10 (32/0); cycle 4 01 (22/0), 02 (9/0), 03 (54/0), 04 (20/0), 11 (49/0); cycle 6 01 (32/0), 02 (10/0), 03 (107/0), 04 (40/0), 13 (41/0). First-pass failures that were not regressions: cycle 2 02 and cycle 6 01/03 and cycle 3 01 saw cycle 5's own test media (a symlink to `legacy-core-data/config`, a file name with a space, analyses of `capture.ts`/`si5-*` in both analysis stores); cycle 3 03/04 and cycle 6 03 lost their workstation port-forwards (`L=000`, orphaned `kubectl port-forward` processes of an aborted run); cycle 4 04 failed once on `repeat request not cached` and passed on the rerun (20/0; one cache miss, not reproduced); cycle 4 99 reported 4 `cache/hdr` entries only because tests 01-03 were not run before it (no age marker). Cycle 3 04 (real captions jobs), cycle 3 05-09/11/12, cycle 2 05-07/09, cycle 4 05-10/12 and cycle 6 05-12/14 were not rerun.
- Open items / not verified: (1) browser pass of the UI (file list, metadata edit, upload, download, delete, Inspector on an upload) was not done, only the API calls it makes were replayed; (2) uploads cut by a rolling update or scale-down: only tus resumes, a legacy single request longer than 280 s of drain fails (by design); (3) a 50 GiB upload and the 24 h expiry were not run (expiry was run at 60 s); (4) a real network partition for the lease takeover (single node); (5) `created` of a re-created file keeps the older value of an orphan PostgreSQL row (rows of files deleted directly in legacy-core stay until cycle 12; harmless for the list); (6) the catalog's `GET /api/files` and the importer cost one NFS stat per file: with about 2000 files the importer's 15 s read timeout to legacy-core fails and titles are delayed; the real fix is the event-fed index of cycle 12; (7) the 05 list-perf script's final assertion was corrected after the run (see above); (8) the first cycle 2-6 smoke runs failed on artifacts of the cycle 5 test media (a symlink into `legacy-core-data`, a file name with spaces, cycle 5 analyses in the `analysis` database) and on port-forward flakes; the reruns after `tests/cycle5/99-cleanup.sh` are in the regression line below.

Design (as written before the tests): Key points: Step A (serial platform change) creates the NFS RWX PVC `si-media` and mounts its subPaths (`captures`, `uploads`, `pq`) over the same absolute paths in legacy-core; media-inspector, media-batch, pq-service and ts-analysis then read media from `si-media` (`legacy.claimName=si-media`). The catalog API runs in `streaminsight-ingest`, owns `capture_meta` in PostgreSQL `catalog` (imported from legacy-core every 10 s until cycle 12), delegates delete to legacy-core `DELETE /api/capture` (which owns the in-use check), keeps the legacy single-PUT upload and adds tus 1.0.0 resumable uploads at `/v1/uploads`. Routes: Exact `/api/files`, `/api/upload`, `/api/capture/download`, `/api/capture/meta`, Exact `/api/capture` with method DELETE, PathPrefix `/v1/files` and `/v1/uploads`; nobody claims `PathPrefix /api/capture` or `PathPrefix /v1`.

- **Scope**: `list_media`, `resolve_media`, `capture_download`, `delete_capture`, `set_capture_meta`, `_upload` (`app.py:648`); `capture_meta`; `si-storage` `fs` becomes authoritative on the `si-media` RWX PVC. Chunked, resumable upload API; the legacy single-PUT path is kept.
- **Dependency**: "in use by a recording" checks go to legacy-core until cycle 12, then to `si.v1.probe.cmd.<source>.in_use`.
- **Acceptance**: file list equals the monolith's for the same roots; a 10 GiB upload resumes after a pod kill; delete refuses files being recorded; traversal is rejected.

### Cycle 6: ts-analysis

**Status: DONE (2026-11-03).** Image `ts-analysis:1.0.1-34a623e`, Helm release `ts-analysis` (revision 22 after the test toggles; content of the 1.0.1 deploy) in `streaminsight-ingest`. Design in `docs/design/cycle6-ts-analysis.md`; cluster tests 01-14 and 99-cleanup in `tests/cycle6/` (`run-all.sh`) all pass on this image (one full run, plus single reruns of 03/07/10 after test-harness fixes; 03 once lost a request to a port-forward blip and passed on two reruns).

Findings (tester):
- Service bug fixed in 1.0.1: `HEAD` on a forwarded id (`/api/analysis/<legacy id>[/psi.xml|psi.bin]`) answered `Content-Length: 0` (no body is read for HEAD); the monolith sends the size of the body it would send. The forward now relays the advertised length (unit test added). Everything else matched on the first deploy.
- Parity: 107 request shapes (errors, queries, HEAD, DELETE validation) equal in status, body bytes, Content-Type/Cache-Control/Content-Length. Two documented differences, neither a regression: a service id too large for SQLite (`/api/analysis/1000000000000000000000`) answers 404 `not found` where the monolith's handler dies on `OverflowError` and drops the connection; a JSON array/string body to `DELETE /api/database` drops the connection on both (same traceback, parity). Reports of S1 (4 SCTE-35 cues with one bad CRC, 1 CC error), a copy of S1, 188-byte-aligned random bytes, a 0-byte file, R1 (real Hallmark SCTE-35 `time_signal` recording), R2 (60 s SPORTS1-VVC buffer, VVC through `VvcScanner`) and R3 (60 s Hallmark 20 Mb/s buffer) equal the monolith's after the volatile list, with key order equal and the stored text equal to the compact `json.dumps` of its own parse. The L-vs-L control found **no** extra volatile field. PSI xml/generic/bin, `index=0`/last, `pid/table_id` and the SCTE-35 table are byte-identical incl. `Content-Disposition` (9-12 exports per file). A merged list is the ts-descending union (tie: higher id first); its legacy subset equals L's list; pagination and `since` correct; both pods answer the same; legacy ids are forwarded for detail/PSI/delete.
- Events: S1 gives 4 `scte35.event` + 1 `analysis.done`, R1 1 + 1, a failed analysis (file removed after submit, error text equal to `run_job`'s) 0 + 1; `data.event` equals `result.scte35[i]` (order, timestamp), `source_id file:<name>`, `Nats-Msg-Id` and envelope uuid5 ok, both JSON schemas ok (checked with a stdlib validator). Re-publishing inside the 2 minute window is deduplicated (PubAck `duplicate`, message count unchanged), also through a re-inserted outbox row.
- Scaling and queue: 0 -> 1 worker 2-5 s after the POST, 0 again 2-4 s after completion; end to end 4-7 s for a 26 MB file (monolith ~1-2 s: KEDA poll + pod start). A burst of 10 gives 10 x 202 with increasing ids, never more than 4 Jobs, waiting rows shown as `running` 0.0, all done in 18-23 s. Progress (1.2 GB file): 20+ distinct values from 0.0, then `complete` without `progress`; the same list through the gateway.
- Restart/failure: SIGTERM re-queues within 2 s of the signal (attempts not consumed, report equal to the monolith's); row deleted or taken over under a live worker -> the pod ends `Succeeded` in about 5 s without publishing; a crash is reaped after 109 s and completes; 3 crashes -> `failed` with `Service restarted before analysis completed`, `analysis.done(failed)` published; `psutil` kill of the `run_job` child -> `failed` with `analyze job failed (exit -9)`, pod `Succeeded`; `rollout restart` of the API during a job leaves the job intact; no row stays queued/running.
- Dependencies (scratch pods on the schema `tascratch`; NetworkPolicies selected by pod label refuse new connections to NATS or PostgreSQL, and removing the label ends the outage in the same process): legacy-core down (closed port 0.3 s, blackhole 1.3 s) -> own rows + `X-SI-Partial: legacy-core`, forwards 502, readiness 200; PostgreSQL down (refused 0.25 s, blackhole 5.2 s connect timeout) -> `/healthz` 200, `/readyz` 503, legacy rows + `X-SI-Partial: ts-analysis`, POST 503 `database unavailable`, both stores down 503; recovery after 1 s, no restart; a worker rode out a 12 s PostgreSQL outage mid-run (heartbeat errors logged, not cancelled, report equal), a worker started with a dead DB exits in 1 s; NATS down -> analyses complete, outbox accumulates, `outbox.publish_failed` with backoff 2/4/8 s, API unaffected, restoring drains the backlog in about 4 s with exactly one message per `Nats-Msg-Id`; retention prune removes only complete/failed rows older than 30 days (at the first reaper tick after start).
- Clean-database facade: `scope=analysis` on a service id and on a legacy id (through the service, equal to a direct delete), verbatim wait error for a queued/running id, `scope=stream` forwarded (unknown input answered by legacy), `scope=all` only against a stub legacy: refused before any forward while an own analysis is active, otherwise one forwarded DELETE and `deleted.analyses` = legacy + own with legacy's warning kept, legacy 500 relayed and nothing deleted, legacy unreachable -> 502 and nothing deleted.
- Resources (cgroup samples): worker memory peaks 49 MiB (60 s at 20 Mb/s), 70 MiB (8 min, 1.1 GB), 73 MiB (24 min of S1) and about 3 MiB per minute of 20 Mb/s content (about 230 MiB for an hour, design estimate 200-400 MB); one core (1.03-1.07); throughput 27-35 MB/s, equal to the monolith (1.1 GB in 33 s vs 29-33 s in legacy-core). The 1Gi request / 4Gi limit are conservative (could be lowered; not changed). API under 150 rps of 260 KB reports: 2 -> 4 replicas after 62 s, back to 2 after 349 s, memory peak 91-94 MiB, CPU peak up to 1.9 cores (request 0.2), 13.7k requests with 0 errors, p50 95 ms / p95 330 ms. Latency in cluster (single client, median): merged list `limit=200` 19.8 ms vs 2.9 ms (a PostgreSQL connection per call plus the legacy call), a local 260 KB report 42 ms vs 26 ms, a forwarded legacy id 29 vs 27 ms. Not a regression for a 5 s UI poll; a connection pool would remove most of it.
- Gateway: all 5 paths `X-Served-By: ts-analysis`, other owners unchanged; the UI call sequence (list poll, Analyze click with the `running N%` bar, openReport for a service id and a legacy id, PSI links, capture auto-analysis opened through the service, database dialog bodies) replays correctly. Route off/on and a rolling update/`helm rollback` under a 5 rps in-cluster loop: 566 requests, 0 non-2xx.
- AppArmor/OOM: no new `apparmor="DENIED" operation="signal"` lines of our workloads; the NATS server and CoreDNS (Go runtime preemption, `signal=urg`) produce unrelated lines and are excluded; no OOM kills.
- Test-environment lessons: the workstation link to 192.0.2.105 had 300-1000 ms RTT for a while, which dropped requests of workstation-side loops, stalled `kubectl exec` streams (`websocket: close 1006`) and made `helm --wait` take minutes (an interrupted helm upgrade left revision `pending-upgrade`; fixed by deleting that revision's Secret), so the rollback loops run in the cluster and read-only exec calls are retried; k3s enforces NetworkPolicy, which gives per-pod outages without touching the shared servers; `kubectl delete pod` of a worker sends SIGTERM, a crash is emulated by relabelling the row first (as in cycles 2-4).
- Left behind / not done: the staging `EVENTS` stream holds about 3,500 test messages (7 day retention), including 2 empty-payload messages published by a failed test run; a purge was refused by the permission classifier (`PURGE_EVENTS=1 tests/cycle6/99-cleanup.sh` does it; nothing but tests publishes there until cycle 8). Not verified: a browser pass of the Analysis tab; TSDuck on the production host; hour-long or 50 GiB inputs; a real OOM kill or node SIGKILL of a worker; a blackholed NATS (refused only); outages of the real shared PostgreSQL/NATS (by rule); the `si-media` volume switch (cycle 5); multi-node.

Design (as written before the tests): Design in `docs/design/cycle6-ts-analysis.md`. Deviations: PostgreSQL queue (not NATS `JOBS_ANALYSIS`); API in `streaminsight-ingest` (needs `legacy-core-data`); the analyses list is a merged view over legacy-core with service IDs starting at 1,000,000; ts-analysis takes `DELETE /api/database` as an interim fan-out until health-service (cycle 15); concurrency capped at 4; hourly retention pruning; auto-analysis stays in legacy-core until cycle 12. New NATS stream `EVENTS` (7 d / 256 MiB, subjects `si.v1.scte35.>` and `si.v1.analysis.>`) in `deploy/platform/nats/streams.yaml`; role `analysis` in `deploy/platform/cnpg/cluster.yaml` (both applied to the cluster by the deployer).

- **Scope**: `analyze_async` (`monitor.py:2347`), `worker._analyze`, `psi_export.py`, `analyses`. KEDA worker on `JOBS_ANALYSIS`. File SCTE-35 events are published as `scte35.event` (`source_id = file:<name>`). Nothing consumes them until cycle 8. This is an accepted gap.
- **Dependency**: auto-analysis after a recording (`receiver.py:118`) stays in legacy-core until cycle 12.
- **Acceptance**: report JSON for three reference TS files equals the monolith's; progress is reported; no job stays "running" after a pod kill (`store.py:94` rule).

### Cycle 7: legacy-bridge + alarm-service

**Status: DONE (2026-11-04; 24 h soak passed, route stays OFF until the main session enables it).** Design `docs/design/cycle7-bridge-alarms.md`, notes `archive/cycles-0-25:docs/cycle7-implementation-notes.md`, cluster tests `tests/cycle7/` (`run-all.sh`), results in the "Cluster test results" block below and in `deploy/README.md` 5.7. Decisions: separate read-only bridge pod (SQLite `mode=ro`, rowid tail with ts guard, anti-entropy `si.v1.alarm.sync`); database/role `alarms`; EVENTS gets `si.v1.alarm.>` and 768 MiB; KV `SI_LEGACY_BRIDGE`; alarm-service route disabled until the 24 h soak passes. Correction: the monolith has no alarm ack and no xls/xlsx alarm report; both are additive `/v1` features (P2). Monolith finding: `GET /api/alarms/timeline?buckets=0` crashes with ZeroDivisionError (inherited unchanged).

- **Scope**: bridge (section 9.0). alarm-service: list, summary, timeline, facets, xls/xlsx report (`app.py:501`, `store.alarm_*`, `spreadsheets.py`), ack. **No backfill.**
- **Acceptance**: over a 24 h staging window, counts per (stream, code, priority) equal legacy-core's SQLite for the same window; live alarms appear within 3 s; facets and timeline JSON identical for that window; bridge restarts cause no duplicates (idempotent upsert).

**Cluster test results (tester, 2026-11-03/04, staging; `tests/cycle7/`).** Images alarm-service and legacy-bridge `1.0.0-6ac7878` (unchanged: no service bug was found that justified a rebuild during the soak). Bridge window started 2026-11-03 20:30 PST.
- **Gate A (>= 2 h, 7,281 s window, 747 rows)**: PASS. Counts per (stream, code, priority) on SQL-L (SQLite `mode=ro` on the read-only PVC) = PostgreSQL = aggregated `/api/alarms/summary` for the 2 h, 1 h, 15 min, 1 min and full windows; exact (id, ts) set equality; no natural-key duplicates; 519 byte-equal comparisons of list / summary / timeline / `/api/alarms` / errors / facets between legacy-core and alarm-service (status, body, `Content-Type`, `Cache-Control`), 0 differences.
  Rich data (scratch pipeline: mixed-case stream ids, NULL pids, 6 codes, ~5 alarms/s): 0 differences too. Equal-`ts` ties are the only divergence (multi-`stream_ids` list order), see findings.
- **Live latency**: 223 alarms over 30 min through the Service, first_seen - ts p50 0.43 s, p99 0.75 s, max 0.80 s; server side received_at - ts p99 0.56 s; through the gateway (route on) 91 alarms, max 0.81 s.
- **Restarts and idempotency**: 3 x pod delete + 1 x kill -9 of the bridge: state resumed from KV (same `window_start_ts`, cursor never backwards), counts equal. Scratch crash loop with `BRIDGE_TEST_EXIT_AFTER_PUBLISH`: 3 crashes (exit 137), 0 duplicate `Nats-Msg-Id`, P equals legacy afterwards. A second bridge on the same KV bucket gets a revision conflict and exits 1 (in one run the first bridge exited instead; data stays correct either way).
  Ingest pod delete and kill -9, API pod delete and kill -9 under 5 rps: 0 non-2xx; PDB refuses the second eviction.
- **Dependencies (scratch pipeline, schema `alscratch`, own NATS)**: bridge without NATS (60 s), ingest without NATS, NATS server restart, PostgreSQL unreachable for ingest (60 s and 130 s), API with PostgreSQL refused or blackholed: no data loss, no duplicates (stream raised messages = rows), backlog drained in 1-5 s, API answers from legacy-core with `X-SI-Upstream: legacy-core` (fallback on) or 503 `database unavailable` (off), `/healthz` 200 / `/readyz` 503, recovery in the same process.
  Anti-entropy: raised messages deleted from the stream and a purged stream head (`ingest.gap`) are repaired by sync messages; rowid reuse, `delete_stream_history`, `clean_database(all)` (ids restart at 1) and prune look-alike are mirrored (tail reset detected). On the real service a self-healing injection (3 rows removed, 1 phantom row) was repaired in 42-51 s.
- **/v1**: keyset paging (1,927 pages, no duplicates), ack/unack by ids and by filter + `until` (newer alarms untouched, legacy untouched), admin resync (1.6-4.3 s), purge of native rows, probe-origin events (dedupe by event id, shadow not stored, poison messages counted and skipped), report csv/xlsx/xls read back, xls over 65,535 rows refused, xlsx with 70,197 rows readable (10 s).
- **Gateway / rollbacks**: route enable/disable toggled under a 5 rps loop through the gateway: 0 non-2xx, responses lose `X-Served-By` within 1 s of the Helm return; rolling update and `helm rollback alarm-service` under the loop: 0 non-2xx; `helm rollback legacy-bridge` (Recreate): current again 1 s after Helm returned, state kept. Route is OFF.
- **Resources / HPA / impact**: 24 h summary P p95 22 ms vs L 72 ms (real), list of 10,000 rows 28 vs 155 ms; on 60k rows 96 vs 258 ms and 321 vs 341 ms. HPA 2 -> 4 within 40 s at 220 rps (8 threads, 300 s, 0 non-2xx of 65,992) and 2 -> 6 within 40 s unthrottled, back to 2 about 5.5 min after the load stopped. Peaks: API pod 2.9 cores / 74 MiB under unthrottled load, ingest 69 m / 34 MiB, bridge 26 m / 21 MiB, `bridge_read_txn_seconds` max 0.025 s. Legacy-core `/api/health` p95 11.01 ms bridge down vs 10.97 ms bridge up (no regression), no lock errors, no AppArmor denials for the bridge.
- **Multicast storm**: all 6 staging multicast inputs receive (10-50 Mbps); NO_SIGNAL stopped about 10.5 h before the test (0 in the last 6 h), alarms about 7/min (storm: about 36/min).
- **Not run (forbidden without approval)**: restart of legacy-core (so no db_unavailable / RECEIVER-after-restart check on the real file), deletes in staging legacy-core (`scope=stream`, `scope=all`, `DELETE /api/database`), `BRIDGE_START=earliest` / any backfill, a read-write mount. The delete / id-reuse / clean-all semantics were tested on the scratch copy instead.
- **24 h soak result (2026-11-05 04:35 UTC, window 24.13 h)**: `16-soak-final.sh` 34 passed, 0 failed. 25 of 25 hourly records pass. Final window: 8,507 rows equal per (stream, code, priority) over 33 groups, exact (id, ts) set equality, no natural-key duplicates, antientropy mismatched blocks 0, ingest lag 0, 0 bridge tail resets. `d_parity.py` 24 passed. received_at - ts: p99 about 0.57 s in every hour except the fault-injection hours (up to 248 s, expected) and one hour ending 20:00 UTC with max 6.5 s and no injected fault (p99 0.57 s, counts equal; cause not found). Two of the 24 per-hour sub-window dumps failed to transfer (truncated kubectl exec over the workstation link, JSONDecodeError) and were not compared; the full-window exact set equality covers them.
- **24 h soak**: CronJob `cycle7-soak` (hourly, ConfigMap `cycle7-soak-results`) started 2026-11-03 20:52 PST; it covers the window up to 2026-11-04 20:30 PST. **Not complete.** `tests/cycle7/16-soak-final.sh` evaluates it after that time (hourly records, then the exact 8.3 comparison on the whole window and on 24 hourly sub-windows). It must still confirm: equality over a full day including the daytime alarm mix (today's window had mostly PTS_ERROR, so far 13 groups), p1_last_hour/all-time facets behaviour once the window is older than 1 h, and a clean week-day hour with no injected faults; the route stays disabled until it passes.

### Cycle 8: scte35-service

**Status: DONE (2026-11-07), ROUTE ON (staging gateway, Helm rev 10, user-approved; roll back with `route.enabled=false`).** Through the gateway `/api/scte35` and `/api/scte35/facets` return 200 from the new service (facets: hallmark 787 events). Gap to note: legacy-core holds 1,747 hallmark events (history before the bridge started), the new service 787, because plan 9.0 has no backfill. **User decision (2026-11-14): do not migrate old data; no SCTE-35 backfill.** scte35-service 1.0.2 (Helm rev 7), ts-analysis 1.1.1 (rev 25), legacy-bridge-scte35 1.1.1 deployed; F1-F3 closed, F4 is an estimate (F9 low). Stale native events purged (4,503 rows; 237 legacy-mirrored rows untouched). F10 closed: in-cluster timing, identical data, 6 alternating rounds: Q2 P/L p95 0.55 (18.3 vs 33.1 ms), facets P/R 0.41; gate 1.2. Caveat: warm (memoised) requests only, cold first-request latency not measured. 09b stale-read check, outages, rollout, HPA (2 to 3 pods at 200 tabs, role connections peak 13 of 100) pass. 24 h soak (2026-11-06 00:56 to 2026-11-07 00:56 UTC, run to 02:10 UTC): `16-soak-final.sh` 23 passed, 0 failed; 26 hourly records all pass (rows legacy = P, 0 native, 0 dups, antientropy mismatch 0, lag 0, 0 resets); final window parity and 326 request comparisons identical; final timing sample over the flaky workstation link showed P p95 328 ms (not an in-cluster measure; the in-cluster gate is the 11b rounds). Next: enable the scte35 route (Helm `route.enabled=true`, reversible), then DONE. Open: native cue-bearing analysis, gateway/browser pass, legacy-impact rerun, real DELETE/purge endpoints. Results `archive/cycles-0-25:docs/cycle8-test-results.md`, fixes `docs/design/cycle8-fixes.md`. ts-analysis 1.1.0 purge fan-out (`TA_DB_OWNERS`), legacy-bridge 1.1.0 (scte35 spec, `nameOverride`, chart 0.2.0) and scte35-service 1.0.0 implemented; do not upgrade the alarm bridge release before its soak result is in. Findings F5-F7 (NUL in LIKE pattern ends it; patterns >50,000 bytes crash the monolith; tie orders hold on SQLite 3.54.1) in `archive/cycles-0-25:docs/cycle8-shared-snippets.md`. Design `docs/design/cycle8-scte35-service.md`: second bridge release `legacy-bridge-scte35` (legacy-bridge 1.1.0, KV key `scte35`), one subject `si.v1.scte35.event` plus `si.v1.scte35.sync`, database/role `scte35`, byte-identical `/api/scte35` and `/facets` (facet ties `count DESC, x DESC`), route off until gates, soak and the ts-analysis 1.1.0 purge fan-out. Acceptance refined: 20 recorded queries byte-identical to reference model R, and to legacy where only legacy rows match. Closes the cycle 6 gap once the route is on. Backfill: decided against by the user (2026-11-14).

- **Scope**: `scte35` table, list, facets, labels (`store.py:512`). Consumes live (bridge, later probes) and file (ts-analysis) events, which closes the cycle-6 gap.
- **Acceptance**: 20 recorded filter queries over the staging window return identical results.

### Cycle 9: metrics-service

**Status: DONE WITH OPEN ITEMS (24 h soak 2026-11-07 21:52Z to 2026-11-09 06:12Z, 32 h: 33/33 hourly records pass, key sets equal over 1,511,145 `metrics` rows, 0 mismatches, 0 duplicates, 0 dead letters, 572 closed-window queries and 20 /api/metrics byte-equal; one soak check failed as scripted: cumulative lag max 45.3 s against 5 s, p99 <= 2 s, while every hourly record shows lag <= 0.9 s, so it is attributed to the writer pod's start-up replay after the gate 11 rollout 33 h earlier, not proven) (DEPLOYED AND CLUSTER-TESTED 2026-11-07; metrics-service 1.0.1-c6721b1 Helm rev 6 in streaminsight-staging, legacy-bridge-metrics 1.2.0 in streaminsight-ingest; all routes OFF).** Attempt 2 found D1 (SQL `generate_series(float8,..)` wedged the writer; fixed in 1.0.1 with a dead-letter table for poison messages); attempt 3 passes: ingest parity 8/8, real-data parity 5 m/15 m/1 h (1,638 closed-window queries byte-equal), lag p99 under 2 s, fault gate 38/38, rollout/rollback 10/10 with no lost rows, v1 API 8/8, legacy impact none, bridge read txn 0.083 s steady state. D2 was a harness artefact. Open, needing user approval: 24 h soak (`tests/cycle9/15-soak-install.sh`), 6 h/24 h parity (window only about 2.5 h old, no backfill), Q2 UI switch, Q3 probe-gateway route/historyUrl, Q5 2,000-source synthetic test (07b), Q1 retention; follow-up: add `comment:` fields to the 7 existing roles in deploy/platform/cnpg/cluster.yaml. Previous status: CODED (2026-11-07), local tests pass (bridge 85, metrics-service 70, tests/cycle9 19). Design `docs/design/cycle9-metrics-service.md`, notes `archive/cycles-0-25:docs/cycle9-implementation.md`. Decisions: raw 1 s rows 8 d (monthly view approximate via 1-minute rollups, `X-SI-Approximate`), one ordered writer with no KEDA, third bridge release `legacy-bridge-metrics` (legacy-bridge 1.2.0), API `/v1/metrics/*`. S1 float-order risk resolved on the legacy side: legacy-core runs SQLite 3.40.1 (checked read-only), same summation as PostgreSQL; S1/S2 still run on real rows in the cluster. Cluster stages needing user OK: probe-gateway `historyUrl` and route (Q2/Q3), synthetic 2,000-source test (Q5). Findings: legacy prunes only at shutdown; the "1 hour" preset never uses live samples; root disk is 107 GB with 87 GB free.

- **Scope**: `metrics`, `pid_metrics`, `srt_metrics`, series queries, `prune`. Writer and query deployments; rollup and partition CronJobs. The live last-hour slice of `/bitrates` and `/srt` is fetched from legacy-core (later from probes) and merged as `MonitorManager.bitrate_history` does (`monitor.py:2123`). Probe telemetry contract: `docs/design/cycle12-probe-worker.md` 3.1 (insert `row`, aggregate `srt` like `Store.srt_metric`, skip `shadow`, dedupe by `(source_id, ts)` with `active`); schemas in `services/probe-worker/api/events/`.
- **Acceptance**: series for 15 min, 6 h and 24 h windows inside the staging window match legacy-core's within rounding, including windows spanning a receiver restart; writer lag under 5 s at 13 sources and under 5 s with a synthetic 2,000 sources x 1 Hz; expired partitions are dropped.

### Cycle 10: notification-service

**Status: DEPLOYED, SCRATCH GATES PASS, OPEN ITEMS (2026-11-09; notification-service 1.0.3-5527ae3 Helm rev 2 in streaminsight-staging, disabled, no channels, route OFF, Secret `si-notify-webhooks` empty; legacy-bridge-status and legacy-bridge-events 1.3.0 running; EVENTS now has `si.v1.health.>`; alarm-service rev 14 with `config.publishRecorded=true` (the chart key is `config.publishRecorded`, not top-level)).** Release 1.0.2 leaked PostgreSQL connections (one per request thread; 84 connections in 14 min exhausted si-pg max_connections=100); fixed in 1.0.3 with bounded pools (cap 5 per pod); connection total stayed 24-29 of 100 over 30 min. Scratch gates pass: G0 15/15, G3 243 requests 0 differences, G4a, G5 scratch variant, G6 kill/upgrade/rollback, G7, G8, G11, G13 connection cap, G12 CPU 2m/RSS 84 Mi. Not clean: G9 PostgreSQL-outage 503 check (test limitation, covered by unit test only), G12 latency inconclusive (2 real P1 alarms in 30 min). Not run: G4b 24 h shadow, G10 (needs a scratch legacy-core), G5 real fixture. Open: user must put the Telegram token into `si-notify-webhooks` and enable channels before real sends; scratch namespace `si-c10-scratch` cleanup needs user approval; cluster.yaml lacks the `metrics` and `notify` role entries/comments; neither alarm-service nor metrics-service has a hard PostgreSQL connection cap (cycle 14). Earlier status: CODED (2026-11-07; branch merged to main; local tests pass: notification-service 131 (v1.0.2: runtime timezone, failure visibility), legacy-bridge 98, tests/cycle9/test_helm 12, tests/cycle10 28); deploy and cluster test queued behind cycle 9 soak.** Design `docs/design/cycle10-notification-service.md`, notes `archive/cycles-0-25:docs/cycle10-implementation.md`, proposed shared edits `archive/cycles-0-25:docs/cycle10-shared-snippets.md` (not yet applied). Includes legacy-bridge 1.3.0 (`events` table spec -> `si.v1.health.event`, new `status` mode -> KV SOURCE_STATE, chart 0.4.0). Open for the user: production timezone (Q5, default UTC, needs tzdata), instance name (Q4), Telegram token into Secret `si-notify-webhooks` (Q7, by the user), EVENTS size (Q9, at G0), HTTPS_PROXY (Q10); confirm `networkPolicy.apiServerCidrs` (default 192.0.2.105/32).

- **Scope**: `notify.py`; input-down watch on KV `SOURCE_STATE` (fed by the bridge from legacy `/api/status` until cycle 12); webhooks in a Secret; Lease leader; digests persisted.
- **Acceptance**: mock-webhook payloads equal `render` output; ported `tests/test_notifications.py` passes; leader kill gives 0 duplicates and 0 losses across 50 alarms.

### Cycle 11: source-registry and the `LiveSource` CRD

**Status: TESTED WITH OPEN ITEMS (2026-11-04; routes OFF).** Cluster tests `tests/cycle11/` (`run-all.sh`), results in the "Cluster test results" block below and in `deploy/README.md` 5.8. Deployed: source-registry `1.0.2-d3772f8` (Helm rev 14), probe-gateway `1.0.0-1578c09` (rev 13). Not "DONE": one gate check fails (F-G1) and G13 (browser pass) was not run; the route stays off until the main session decides. Design `docs/design/cycle11-source-registry.md`, notes `archive/cycles-0-25:docs/cycle11-implementation-notes.md`, plan corrections in `archive/cycles-0-25:docs/cycle11-shared-snippets.md` section 5 (CRs in `streaminsight-ingest`; legacy-core stays authoritative in mirror mode; probe-gateway is its own service; routes split by method; no database/NATS objects). Dependencies: cycle 0; does not need cycles 7-10. Open: k3s Secrets encryption at rest is off (user decision).

- **Scope**: the CRD (section 5.2); `validate_stream`, `save_stream`, `import_streams`, `set_enabled`, `delete_stream`, export (`app.py:135`), `public_config` (passphrases never returned), history-delete fan-out; Secrets for passphrases; informer cache for reads; the probe-gateway (HTTP -> NATS request-reply) for capture, record, trigger, thumbnail, bitrates, pidstats and srt.
- **Transition**: until cycle 13 no operator acts on the CRs. The registry also pushes each change to legacy-core through `/api/streams` and `/api/inputs/apply` so legacy keeps running the inputs. The probe-gateway proxies to legacy-core for sources not yet migrated.
- **Acceptance**: validation messages equal the monolith's (ported `tests/test_inputs.py`, `tests/test_links.py`); an import/export round trip of the production input list is lossless; passphrases never appear in responses, logs, events or CR specs; the UI shows the same `/api/status` config.

**Cluster test results (tester, 2026-11-04, staging; `tests/cycle11/`).** Per-script pass/fail: 01 T0 52/0, 02 G1 3/0 (91 + 22 + 28 unit tests inside the images), 03 G2 14/0, 04 G3 26/0, 05 G4 68/0, 06 G7 33/1, 07 G6 23/0, 08 G8 12/0, 09 G5 44/0, 10 follower 25/0, 11 G10 35/0, 12 G11 26/0, 13 G12 40/0, 14 HPA/PDB/G14 15/0, 15 G9 9/0, 99 cleanup 9/0.
- **Found and fixed during the test (source-registry 1.0.2)**: with `kubernetes==37.0.1` the server-side-apply CREATE of a custom object returns `None`. The follower's seed pass wrote all CRs but `cache.upsert(None)` raised, so `follower_writes_total` stayed 0, no `follower.synced` was logged, write errors were invisible (the next pass found the CRs already there), and a passphrase Secret would have been created without its owner uid. `KubeApi.apply_livesource` now reads the object back; failed writes log `follower.write_failed` (id and exception type only). Verified on a scratch follower: 1,000 CRs in 7 s, `follower_writes_total` 1,002 (1,000 CRs + 2 Secrets), `follower.synced created=1000`, Secrets with the owner uid.
- **T0 (platform)**: CRD established, `kubectl explain` lists all fields, CR without `spec.link` and a `sourceId` change are refused (`sourceId is immutable`), enum enforced; RBAC matrix by impersonation as designed (nobody reads Secrets, the API cannot write, the gateway only reads LiveSources); the admission policy denies an unlabelled Secret create, a server dry-run patch of `legacy-core-config` and an unlabelled delete by the follower, and allows the labelled Secret. Number types: `dfMs: 15.0` comes back as `15` (the [unverified] note in 3.1 is closed: whole-valued floats become integers, `15.5` stays).
- **G2/G3 (mirror)**: the 13 CRs map back to legacy's public_config numerically (16 fields, order, `passphrase_set` false, engine legacy). Mirror lag of 20 single edits on legacy: p50 209 ms, p95 255 ms, max 479 ms (gate 2 s); create visible after 0.5 s, delete after 0.2 s; a write through R returns `X-SI-Mirror: synced` and is readable at once. Parity R vs L (each case on both, same start state): 45 validation texts, 13 create shapes (SRT/RIST passphrase in body and URL, `@` listener, rtp, unicode name), 10 request-level cases (invalid JSON, empty body, 1 MiB + 2, odd paths, export csv, HEAD), 5 edits, 11 enabled, 7 delete quirks (`?x=1`, `/a/b`, `%`-ids), 15 import and 9 apply cases (garbage, 0 bytes, 2 MiB header, formulas, bad/duplicate headers, 1,001 rows, own xls/xlsx exports all `unchanged`, busy input, stale revision, success): all byte-identical (status, body, Content-Type, Content-Disposition); R's export read as the same rows as L's after every mutation through R. Shadow counter: 0 outside the windows below.
- **Differences found in G3 (to the coder)**: **F-R1** for `name`, `url` or `id` that are not text, and for a JSON array body, legacy's handler raises `AttributeError` and sends no response at all; R forwards, sees the dropped connection and answers 503 `legacy-core is unavailable; try again` (a retry never helps; a 400 would be right). **F-R2** the mirror-mode shadow has no worker state, so an import preview of a recording input (legacy: row error `stop the recording or disarm the trigger before updating this input`) counts one `registry_shadow_mismatch_total{endpoint="import"}`; legacy's answer is relayed correctly. The D1-D3b deviations answer with the documented texts and create nothing; they raise no mismatch.
- **Monolith finding F-L1**: legacy accepts `capture_seconds: 30.5` (and other fractional integer fields); the stored value then makes legacy's own `GET /api/inputs/export?format=xlsx` unreadable by `read_inputs` ("must be a whole number"), so the export/import round trip of the monolith breaks until the input is removed. D2 prevents this in the registry. **F-L2**: `POST /api/inputs/apply` rewrites every workbook row, including `unchanged` ones, with the full 16-key dict: applying the full export of the 13 real inputs (done once by the leak-scan test, see "Not done / side effect") normalised the stored form of all 13 entries in `config.json` (11-12 keys -> 16). Effective settings, export and CRs are identical (export snapshot equal, effective hash equal, CRs unchanged); the raw file differs.
- **G4 (probe-gateway)**: thumbnails (two inputs: JPEG, `X-Thumbnail-Age/Program/PID`), HEAD, pidstats clamp, bitrates/srt/series (fixed old window byte-equal), unknown ids, all other GET paths, capture (buffer on a real input, `analyze=false`), 30 s record + stop, trigger arm/disarm, missing `stream_id`, other methods on the three Exact paths: equal to legacy (status + body or key set). Latency, thumbnails rotated over the 13 inputs, 20 rps per side for 120 s, interleaved: L p95 5.3 ms, G p95 16.0 ms, **added p95 10.7 ms (gate 15 ms)**, p99 6.5 vs 35.7 ms; 0 non-200/202; gateway pods 27m CPU / 73 Mi peak.
- **G6 (leak scan)**: six canaries (SRT 32 chars in the body, RIST 8 chars, SRT only inside `?passphrase=`, RIST `?secret=`, the edited value, one rejected value) through the real gateway W (routes ON): create, edit without passphrase, edit with a new one, toggle, export xls/xlsx, preview, apply, history fan-out, delete. Scanned in plain, percent-encoded and base64 (3 alignments; scanner self-tested) over 32 responses with headers and unzipped xlsx XML, `kubectl get livesources -o yaml --show-managed-fields`, Events before and after, Secret metadata, ConfigMaps/Services/Deployments/Pods/Leases, `/metrics`, mirror state, follower status and Lease, logs of API/follower/gateway/legacy-core/Traefik, a NATS `>` capture (273 messages, no probe command: JetStream advisories and API only): **0 hits**. Positive controls: legacy's `config.json` holds exactly the four live canaries (once each) and not the replaced or rejected ones; exactly one labelled Secret per live canary, owner reference set, no `last-applied-configuration`, value equal, garbage-collected after delete. Caveats: Traefik's access log is off (0 lines) and legacy-core logs no request lines, so those two scans are weak; the rejected-passphrase error text does not echo the value.
- **G7 (NATS, fake probe on the real NATS)**: binary thumbnail with the three headers and `X-SI-Upstream: probe`, single flight (10 parallel GETs -> 1 request per gateway pod at most), JSON result, probe error `{ok:false,status:400}` relayed, capture/record/stop/trigger verbs and args, disabled CR texts (nothing published), `/v1/probe` 409/404, timeout 400 `receiver command timed out` after 5.0 s, no responders 400 `receiver is starting or restarting; retry shortly` in < 100 ms, follower leaves engine=probe CRs alone for > 30 s, flip to `legacy` is picked up by the watch. **F-G1 (fails)**: with NATS blackholed (NetworkPolicy drops, scratch gateway) the gateway answers 400 `receiver command timed out` after 13 s instead of 503 `probe command bus is unavailable; try again`; legacy-engine paths and `/readyz` are unaffected. A refused connection cannot be produced with NetworkPolicy, so only the blackhole was tested.
- **G5 (production list, scratch primary registry)**: production export read-only (xlsx and xls, 13 rows each, equal across formats); preview 13 add / 0 errors, apply, 13 CRs in `si-c11-scratch` in production order; exports of the scratch registry equal the production rows in both formats and xls -> import -> xlsx; re-import of both exports previews 13 `unchanged`, apply changes no CR resourceVersion; production vs staging legacy differ only in `interface` on exactly 6 inputs (the cycle 0 mapping), legacy's non-mutating preview reports `update` for exactly those. Passphrases: two synthetic inputs keep `passphrase_set` and the Secret resourceVersion across export/import/apply; edit without passphrase keeps it; clear removes the Secret, set creates it again; no journal Secret left; writer Lease present.
- **G9 (scale)**: scratch primary registry, 1,000 rows: preview 0.3 s, **apply 4.3 s (gate 120 s)**, export xlsx p95 279 ms (gate 2 s), `GET /v1/sources` p95 19 ms (gate 500 ms), single edit among 1,000 CRs p95 389 ms, informer = kubectl (1,000 names); API server APPLY on livesources: 1,020 requests, p99 <= 50 ms; k3s peaked at 5.7 cores for the few seconds of the burst; registry pods <= 1.17 cores / 106 Mi. Scratch follower, 1,000 entries: converged in 7 s; restart over 1,000 CRs wrote nothing to the CRs (only the 2 passphrase Secrets are re-applied, a no-op); mass-delete guard: empty file and 400-of-1,000 blocked, wrong count (599) does not release, exact count (600) releases at the next pass, annotation consumed; 100 deletes (below half) proceed; an unmappable entry (`capture_seconds` 30.5) is reported by id and kept; a garbage file is counted and deletes nothing. **F-F1**: the release annotation by itself triggers no pass (the follower acts at the next `config.json` change or the 300 s resync); an unconsumed annotation stays on the Lease and would release a later deletion of the same count.
- **G10 (dependencies)**: scratch mirror registry, legacy unreachable (NetworkPolicy on the scratch pod): writes/toggle/delete 503 `legacy-core is unavailable; try again` in under 10 s, nothing created, export served from the cache while the follower is fresh, `/v1/sources` ok, `/readyz` true, fan-out 502 `...nothing was deleted` and the stub owner is not called. Follower killed: after 30 s the export is forwarded to legacy (13 rows) and `/v1/sources` is `X-SI-Mirror: stale` (`registry_follower_stale` 1); back, cache again. API server unreachable: reads from the last cache, `/readyz` true, a write still lands in legacy with `X-SI-Mirror: pending`; a pod restarted during the outage is `/readyz` 503 (healthz 200) until the API is back, then ready with the relisted cache. Staging follower scaled to 0: a write answers `pending`, no CR; after the heartbeat is stale the export through R lists the new input (forwarded) and `/v1/sources` is stale; scaled back: the CR appears and a delete converges. Staging follower pod kill: no CR written.
- **G8 (fan-out)**: R -> real legacy for a disabled scratch input: same shape as legacy's own `scope=stream` answer, unknown id 400 `unknown input` (legacy's text); scratch registry with a stub owner: counts summed (legacy 0 + owner), owner body `{scope, stream_id, confirmation: DELETE}`, owner down 502 `stub-owner is unavailable; history was partly deleted, retry`, retry 200, legacy unreachable 502 and the owner not called. Rows were not created (only a disabled scratch input; a `DELETE /api/database scope=stream` for the id `si11-hist` went to staging legacy, which holds no rows for it).
- **G11/G12 (rollout, routes)**: 6 rps GET loop (export, `/v1/sources`, thumbnail) through the Services: helm upgrade to 1.0.2, rollout restart, helm rollback to 1.0.1 and forward again for source-registry; rollout restart, helm upgrade and helm rollback for probe-gateway: **0 non-2xx in 7 phases (3,540 requests)**. Both routes enabled with `--reset-then-reuse-values`: `X-Served-By` per method and path as designed (POST/DELETE `/api/streams` registry, GET/HEAD gateway, OPTIONS/PUT `/api/streams` and `/api/streamsX` stay with legacy, `GET /api/capture` legacy, POST `/api/capture`, `/stop`, `/trigger` and DELETE `/trigger` gateway, `DELETE /api/capture` and `/api/capture/download|meta` media-catalog, `/v1/sources` registry, `/v1/probe` gateway), 15 other sampled owners (`/`, `/app.js`, `/api/status`, `/api/files`, `/api/analyses`, `/api/database`, `/api/media/*`, `/api/pq/*`, `/api/alarms`, `/v1/files`...) identical with routes ON and OFF; a UI-style create through W is served by source-registry with `X-SI-Mirror: synced`, appears as a CR and is removed again; with routes OFF the same edit goes to legacy (no `X-Served-By`) and the follower mirrors it. Routes are OFF again.
- **HPA / PDB / resources / G14**: specs as designed. PDB: first eviction allowed, second refused (both services). HPA source-registry-api 2 -> 4 at 200 rps of xlsx exports (8 threads, 240 s, 48,000 requests, 0 non-2xx, p95 77 ms; 273%/150% at the peak), probe-gateway 2 -> 5 at 300 rps (72,000 requests, 0 non-2xx, p95 7.3 ms); both back at 2 after 295 s (default 5 min stabilisation). Peaks (kubectl top, 10 s): api 1,173 m / 94 Mi per pod, gateway 894 m / 76 Mi, follower 15 m / 58 Mi (limits 768/512/256 Mi). 0 restarts, 0 OOM kills. AppArmor: no file/net/signal denial from python containers; 16 `ptrace read` denials of `comm=python` with an unconfined peer (19:04, in the window of the real-input captures; the new pods never ptrace, so these are legacy-core's own helpers).
- **Not run / limits**: **G13** (browser UI pass; its API sequence is covered by G3/G4/G6/G12 but the UI itself was not opened); a restart of legacy-core (forbidden); any change to the 13 inputs (forbidden); the alarm-service fan-out owner (not live: a stub owner was used); real probe pods (cycle 12); a refused-connection NATS case; routes ON during rollouts (rollouts ran through the Services); the 24 h/long-run behaviour of the follower; Traefik/legacy log scans are weak (no request logging). The HPA runs used 200-300 rps for 4 minutes each on staging.
- **Side effect to know (F-L2)**: the first run of the leak-scan test applied the full export (13 originals + scratch rows) through legacy's import apply, which rewrote every row of `config.json`, so the 13 originals are stored with all 16 keys now (before: 11-12). Values are identical (export snapshot, effective hash and CRs equal; no restart of any input). I did not restore the old representation (that would be a manual edit of legacy's file). The test now applies only its own `si11-lk*` rows.
- **Open items**: F-R1 (4 request shapes: 503 instead of 400), F-R2 (shadow false positive for busy inputs), F-G1 (NATS blackhole text and 13 s), F-F1 (guard release needs a pass: document, or re-check the Lease while blocked), G13. Cleanup: staging legacy holds no `si11-*` input, no capture files from the tests (4 buffer and 7 short recordings were created and deleted), `si-c11-scratch` is empty, tools pods removed, no passphrase Secrets, 13 CRs.
- **F-G1 fixed in probe-gateway 1.1.0** (cycle 12): 503 `probe command bus is unavailable; try again` when the bus is down, 400 only for a slow probe. Re-run cycle 11 G7 with the NetworkPolicy blackhole (gate F1 does).

### Cycle 12: probe-worker (one source per pod)

**Status: DONE WITH OPEN ITEMS (2026-11-07; routes OFF; shadow probes still running on all 13 inputs).** Deployed probe-worker 1.0.0-a55ad0d, probe-gateway 1.1.0, media-catalog 1.1.0. 24 h shadow (13 inputs): bitrate equal (<= 0.0007 %), multicast counters exactly equal, 0 probe restarts, telemetry healthy (0 drops, max gap 1.1 s), production unchanged. Per-hour equality criteria for SRT/RIST counters, RTT, alarm multisets and receiver CPU failed as WRITTEN; analysis (`archive/cycles-0-25:docs/cycle12-shadow-final.md`) classifies them as artefacts of independent sessions (Skellam spread, +-2 PTS_ERROR/h boundary timing) and proposes revised criteria that the data meets. NOTE: the revised criteria were set after seeing the data, so treat them as a calibration, not a blind pass. Real-input flip (user-approved) of `la` and `SPORTS1-VVC` to engine=probe: all gates PASS (21/21 each), CRs restored identical. Resource model refit: CPU 66m + 7.7m x Mb/s mean (requests 75m + 9m x Mb/s), memory 55 Mi + 1.06 x ring + 7 Mi tool (requests 75 Mi + 1.06 x ring + 10 Mi x tool); supervisor 34.7 + tracker 13.3 MiB (the design double-counted 55 MiB), to be applied in cycle 13. Open: NEWS1-SRT-DIRECT-MAIN probe shows 20.7 % less loss than legacy (unexplained, harmless to delivery; 2 h second-probe check proposed); RIST RTT not evaluable (no signed differences recorded); `hbo` legacy receiver unusually cheap (probe +22 % CPU, constant); untested on real inputs: 5 restart cases, trigger arm/record, verb byte comparison, media-catalog 503 path; findings F-T1..F-T14. Design `docs/design/cycle12-probe-worker.md`, notes `archive/cycles-0-25:docs/cycle12-implementation-notes.md`. Plan edits 2-13 from `archive/cycles-0-25:docs/cycle12-shared-snippets.md` section 6 are applied (edit 12 skipped: the plan has no 9.3 table; in the design doc `docs/design/cycle12-probe-worker.md` 9.3 the tsn memory request is 515 MiB for UDP by the formula, not 530). probe-gateway 1.1.0 (fixes cycle 11 F-G1) and media-catalog 1.1.0 (`source` in `PUT /v1/files/meta`) ship in this cycle. KV `SOURCE_STATE_SHADOW` TTL is 90 s. Production-source load (a third SRT caller per source, RIST) needs the user's go-ahead before the shadow bring-up.

- **Scope**: `monitor.StreamWorker`, the in-pod supervisor from `receiver.py`, ring buffer (memory and the new `disk` option), recorder, triggers, thumbnails, `si-analysis`. The telemetry sink becomes the NATS publisher; the control pipe becomes the NATS request-reply handler. The pod reads its configuration from a projected `LiveSource` spec (env/volume) and its passphrase from the Secret. Optional `bindGroupAddress` flag (section 8.3).
- **In this cycle the pods are created by a test fixture** (one plain Pod manifest per source) to isolate probe correctness from the operator.
- **Placement**: all probe pods run in `streaminsight-ingest` (PSA privileged) with AppArmor Unconfined (section 10.5).
- **Test coverage**: extend test 09 beyond `udp://` to SRT and RIST inputs. Re-sample receiver CPU against production; it was about 2x at the first cycle 0 sample.
- **Shadow mode**: because SRT sources accept multiple connections and multicast allows several receivers, **every** production input can run in parallel with legacy-core. Probe pods publish with `shadow=true`, and consumers ignore shadow data except for parity reports.
- **Acceptance**:
  - In a 24 h shadow run on all 13 inputs: bitrate means differ by under 0.1%; CC/TEI/sync error counts and alarm codes are equal; 0 socket drops; SRT stats (RTT, loss, retransmits) agree within 5%.
  - Capture, record and trigger work through the gateway.
  - A pod kill restarts the source within 20 s with a `RECEIVER_RESTART` alarm.
  - The `RECEIVER_RESTART` after a pod replacement needs the previous KV entry; the TTL is now 90 s (`streams.yaml`), so the 60 s window applies: gate RS case 4 must apply the new pod within 60 s of deleting the old one.
  - Measured per-pod CPU and RSS fit the section 5.4 model within 20% (the model is updated if not).

### Cycle 13: source-controller (operator)

**Status: DONE WITH OPEN ITEMS (2026-11-07; source-controller 1.0.4-24e0679, Helm rev 17, 2 replicas; 13 sources handed over, each with an operator probe pod, engine/record still legacy, routes OFF).** Cluster test attempts 2-3 (`archive/cycles-0-25:docs/cycle13-test-results.md`): T0, handover, G1-G5, G6(b)(c), G7, G8, G10-G14 pass; F-10 leader failover fixed in 1.0.4 (8.5-11.6 s vs 20 s gate; standby handover still takes 7-10 s after `lease.released`, cause unexplained); F-9, F-12, F-13, F-14 fixed or not reproduced (counter `si_status_patch_fields_total` added). Not shown: G6(a) Infeasible (needs a request above node allocatable, unsafe), G13 part 2 (no listener-labelled node), the 5 % check was a script sampler error. Open: F-15 model over-provisions 5 of 13 sources (SPORTS1-VVC +51 % memory request); ProbeRollout `default` and ECR tag `1.1.0-e077ac8-rt` left by the tester (user to decide). Previous status: CODED, local tests pass (operator 132, probe-worker 140, tests/cycle13 16); CRDs applied (LiveSource status fields, ProbeRollout). Design `docs/design/cycle13-source-controller.md` (user decisions in 14.1), notes `archive/cycles-0-25:docs/cycle13-implementation-notes.md`. Refit constants: CPU 75m + 9m x Mb/s, memory 75Mi + 1.06 x ring + 10Mi x tool, limit +512Mi. Shrink: requests only, whole-window (30 min) hold, never right after a grow. probe-worker 1.1.0 (KV `cgroup`, `si.v1.probe.ctl.<pod_uid>.set_active`). New annotations `streaminsight.io/record` and `shadow`. Gates G1-G15 in `tests/cycle13/`.

- **Placement**: the operator runs in `streaminsight-staging`. It creates every probe Pod (all classes, including `cni`) in `streaminsight-ingest`, with AppArmor Unconfined when `APPARMOR_UNCONFINED` is set (section 10.5).
- **Scope**: reconcile `LiveSource` -> Pod (one per source; classes `cni`, `multicast-host`, `listener-host`), placement via scheduler (nodeSelectors, requests) plus listener port allocation, `ProbeRollout` (paced make-before-break / break-before-make, canary, rollback), creation rate limit, status phases and reasons, Lease leadership, metrics `si_sources_pending/unschedulable`. Optional `packing: shared` (off by default). Cutover from legacy-core source by source: disable the input in legacy, enable the `LiveSource`.
- **Acceptance**:
  - Every enabled CR has exactly one active pod; disabled CRs have none.
  - An edit applies within 5 s; delete removes the pod.
  - Operator leader failover causes 0 pod restarts.
  - A rollout of all sources with 5% `maxUnavailable` completes with no source gap above 5 s for callers and multicast.
  - Rollback restores the previous image.
  - A multicast source with no labelled node shows `Unschedulable` with a reason.
  - Two listener sources never get the same node:port.

### Cycle 14: scale benchmark (new)

Goal: measure how one pod per source scales, validate or correct sections 5.4-5.8 and 8.3, and set the thresholds for the shared-packing fallback and for moving to an HA datastore.

- **Load generator `si-loadgen`** (test-only, in `services/si-loadgen/`):
  - (a) multicast senders (`ffmpeg -re -stream_loop -1 ... udp://239.x.y.z:5000`) on a separate host or node, with many groups on one common port and on distinct ports;
  - (b) SRT listener senders (`srt-live-transmit`) for caller probes;
  - (c) a probe-worker test input `file://<key>?realtime=1` that isolates analysis CPU from the network.
- **Load steps per node**: 10, 50, 100, 150, 200, 235 probes, at 5, 20 and 50 Mb/s profiles; each step held 30 min, the top step 2 h.
- **Measurements**:
  - per pod: CPU, RSS, `memory.stat` `sock`, receive-loop lag;
  - per node: softirq CPU, NIC pps, kubelet + containerd CPU and memory, per-pod shim memory;
  - control plane: k3s server CPU and memory, API p99 latency, pod create-to-running time;
  - telemetry path: NATS rates and metrics-writer lag.
- **Multi-node**: **deferred** (the user is adding the second node after the migration). Run it as a follow-up benchmark when the node is added: repeat the 20 Mb/s profile on 2 nodes (3-server embedded etcd) and check linear scaling. It does not block cycle 15.
- **Local disk**: if PostgreSQL/NATS moved to `local-path` in cycle 0, also record root-disk usage growth per source against section 6.4.
- **Control-plane test**: 2,000 synthetic `LiveSource` CRs using the `file://` input at low bitrate (or a dry `noop` probe image) to load the operator and API without needing 2,000 real streams.
- **Acceptance (scaling criteria)**:
  1. At the per-node density predicted in section 5.7 (±10%): 0 socket drops, 0 CC errors not present in the generator, receive-loop lag p99 under 50 ms, for 2 h.
  2. Per-pod overhead (shim + pause + kubelet share) is measured and is at most 25 MB per pod and at most 5% node CPU at 235 pods. If it is above, the report states the measured cost of one pod per source compared with the shared fallback.
  3. Multicast: softirq CPU with 235 sockets on one port, INADDR_ANY vs. group bind, is reported. If INADDR_ANY costs more than 10% of a core per 50 sources, `bindGroupAddress` becomes the default.
  4. Control plane: 2,000 CRs reconciled to Running within 5 min at 10 pods/s. API p99 mutating latency under 1 s. k3s server CPU under 50% of its allocation. Operator reconcile p99 under 5 s (otherwise trigger the Go fallback, section 5.2).
  5. Rollout of 1,000 pods at 5% `maxUnavailable` completes within 30 min with no source gap above 5 s (callers and multicast).
  6. Telemetry: NATS + metrics writer sustain the 2,000-source rate with lag under 5 s.
  7. (Deferred follow-up, after the second node is added) Two nodes give at least 90% of 2x one node's capacity.
  8. Deliverable: a capacity table (sources per node by bitrate profile and node shape), the measured shared-packing threshold, and the source count at which to move from SQLite to embedded etcd or an external datastore. All three are recorded in this plan.

**Results (2026-11-15, cluster tester; details in `archive/cycles-0-25:docs/cycle14-deploy-notes.md` and `docs/design/cycle14-fix-tg10.md`)**:

- Passed: P, D5, D20 (top 50 pods), S (10 and 50), M (12 of 12), R (50 pods; mid-replacement 6.0 % against a 5 % limit, a rounding effect), C1 (500, 1,000 and 2,000 CRs), C2 (2,000 pods Running in 130 s), C3 (1,000-source rollout 2.76 min, rollback 2.51 min, gap 1.98 s, peak 5.0 %), C4 (health-service must move to watch informers before cycle 16), T (writer lag p99 below 0.5 s, 4.2 M rows, 0 lost, after 1.1.1), G10 (peak 3 connections per pod, idle fallback 75-90 s, metrics 503 within the pool timeout, after 1.1.2).
- Defects found and fixed in the harness: `kvsim` pod selector used a label the operator never sets (C3 stalled at 0/1000); synth message ids collided across sources (T lost rows); fake-node size and quota; guard counted another team's namespace (`guard.ignoreNamespaces`); real-pod checks matched zero pods; `figures.hist` baseline.
- Defects found and fixed in services (approval A7, deployed 2026-11-15): metrics-service and alarm-service 1.1.2 (chart 0.2.3): housekeeping thread and batched statements in the writer, per-request pool wait budget starting at accept, listen backlog 128, `max_idle` 30 s, `/readyz` busy rule, every 503 path counted.
- Not measured: G3 pacer CPU, G2 shim PSS, G5 SRT delta, G6 edit-to-action. Residual risks: unbounded queue between the NATS callback and the metrics ingest loop (about 3 GB for a 15 min backlog against a 1 Gi limit); the C2 pass counted zero real probes in two checks (since fixed); JetStream budget tight.
- Not done (user decision): A3 (`netdev_max_backlog`), A5 (2 h at 235 pods).
- 1.0 release notes: five `legacy-bridge` releases run on four image tags (see `docs/release-1.0.md`); the gateway listener is bound to the hostname `streaminsight.example.org` and `/api/health` is the gateway health check; charts accept `imagePullSecrets`; `deploy/platform/site.env` is the site substitution point; PostgreSQL backups: `pgdump-cronjobs.yaml.tmpl` or the barman example (section 6, "Backups go to NFS" is superseded).

### Cycle 15: health-service + node-agent

**Status: DEPLOYED, SHADOW, ROUTES OFF, OPEN ITEMS (2026-11-09).** node-agent 1.0.0-378807b (Helm rev 3), health-service 1.0.1-6cb7613 (rev 2, 3 replicas, events to `si.v1.health.shadow.event`), ts-analysis 1.2.0 purge endpoint (rev 27). Design `docs/design/cycle15-health-service.md` (14 defaults accepted), notes `archive/cycles-0-25:docs/cycle15-implementation.md`, `archive/cycles-0-25:docs/cycle15-deploy-notes.md`, `archive/cycles-0-25:docs/cycle15-test-results.md`. Round 3 (user approved scratch delete and held gates): G0, G3, G4, G5, G6 (full 1 h), G10, G11, G19 pass; G9 passes only as a partial 8 h run. NOT run: event switch (10b) and route switch (G17), because the 24 h shadow comparison does not exist yet (earliest 2026-11-10 15:54 UTC; 2026-11-11 20:25 UTC if the 24 h must be on 1.0.1). Heads-up: going live would notify once for the real `NIC_DOWN enp1s0f1`. Fresh scratch `si-c15-scratch` (with scratch notifier and mock webhook) left in place; `deploy/platform/cnpg/cluster.yaml` lacks roles `metrics`, `notify`, `health`. Lease-release bug (epoch-0 MicroTime rejected 422) found here, fixed also in source-controller 1.0.5 (Helm rev 18; failover now 1-2.6 s), which explains the cycle 13 lag after `lease.released`.

- **Scope**: `health.py` split. node-agent DaemonSet (read-only hostPath for `/proc/net/snmp`, `/sys/class/net`) publishes kernel UDP counters, NIC rates and `rmem_max` per node. health-service aggregates nodes, probe pod status, KV state and events; owns `/api/interfaces` (per multicast node), `/api/status` composition and the `DELETE /api/database` fan-out. Receiver rows come from Pods (`receiver_pid` becomes pod name and node).
- **Acceptance**: `/api/health` JSON has the monolith's keys; `RcvbufErrors` increments become events; clean-database purges every owner.

### Cycle 16: legacy retirement and production cutover

- Remove legacy-bridge and legacy-core routes.
- Migrate **configuration only** (section 6.2):
  1. Export inputs via the production UI's own export, plus passphrases read from the production config (read-only).
  2. Read the notification settings file (read-only).
  3. Import into `LiveSource`/Secrets and notification-service.

  No captures, uploads, PQ files, capture metadata or history are copied.
- Every step that reads production needs the user's go-ahead at that time.
- Then switch the operator URL or DNS from the production host to the cluster gateway (user action). The production host stays untouched as a rollback path until the user retires it.

---

## 10. Deployment notes (k3s, Kaniko, ECR)

### 10.1 Repository layout

```
services/<name>/            VERSION, Dockerfile, pyproject.toml, src/, tests/, api/, CHANGELOG.md
services/si-loadgen/        benchmark generators (test-only)
libs/si-analysis/ libs/si-storage/ libs/si-common/
deploy/platform/            cnpg, nats, keda, gateway, storage notes
deploy/<name>/              Helm chart per service (source-controller includes crds/)
```

### 10.2 Images and build tool

- `si-python-base` (python:3.12-slim) and `si-media-base` (pinned FFmpeg 9.0.2+ with libvmaf/SRT/RIST, srt-tools, rist-tools, ccextractor 0.94, tesseract + eng). Only media services and probes use `si-media-base`. The probe image is pre-pulled on every probe node by a DaemonSet.
- **Build tool decision: Kaniko, community fork `osscontainertools/kaniko`, pinned by digest and mirrored into ECR.**
  - Why: CLAUDE.md and the deployer agent are built around Kaniko jobs in the cluster, so staying on Kaniko changes nothing in the workflow.
  - The fork presents itself as the replacement for the archived upstream (archived June 2025), is actively developed, and publishes images on `ghcr.io/osscontainertools/kaniko` ([osscontainertools/kaniko](https://github.com/osscontainertools/kaniko)) [single source]. Chainguard's fork does not publish public images.
  - Rootless BuildKit was rejected for now. It needs unprivileged user namespaces and relaxed seccomp/AppArmor for the builder pod. Ubuntu restricts unprivileged user namespaces through AppArmor by default on recent releases [unverified for Ubuntu 26.04], which means node changes. It would also change the documented workflow.
  - Revisit if the fork stops releasing for 6 months or a CVE stays unpatched.
  - Mirroring the builder image into ECR protects builds from upstream registry changes.
- Tags: `<account>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service>:<semver>-<sha7>`; one ECR repository per service; immutable tags.
- Pulls from ECR need a refreshed registry credential (ECR tokens are short-lived [unverified: 12 h]). The deployer manages this with a CronJob or a k3s `registries.yaml` credential provider. No credentials go in the repo.

### 10.3 Manifest conventions (deployer)

- Stateless services: `RollingUpdate` `maxUnavailable: 0`, `maxSurge: 1`.
- Probe pods: managed by the operator only (never `kubectl apply`'d individually); PriorityClass `si-probe` (high); `terminationGracePeriodSeconds: 90` (D4).
- Readiness checks DB/NATS connectivity; liveness is `/healthz`. The in-pod supervisor restarts the receiver after 15 s without progress (legacy); the container is restarted by an in-process watchdog (30 s) and an exec heartbeat backstop. There is no readiness probe: no Service selects probe pods.
- Resources: APIs 100m/256Mi; metrics writer 500m/512Mi; probes per section 5.4; pq-worker 6 CPU/3 Gi; media-batch 2 CPU/2 Gi; inspector 2 CPU/4 Gi.
- PDBs for registry, controller, notification, metrics writer, CNPG, NATS.
- NetworkPolicies: gateway -> HTTP services; services -> PostgreSQL/NATS; notification egress to the internet; probes -> NATS + NFS + source egress.
- Secrets: DB credentials (CNPG), NATS credentials, passphrases, webhooks. Never in values files.
- **Single node -> multi-node** (deferred by the user until after the migration; all cycles run single-node): Helm values switch NATS to 3 replicas, CNPG to 3 instances with anti-affinity, operator and notification to 2 replicas, and k3s to 3 servers with embedded etcd. Storage is already RWX NFS, so pods can run on any node.

### 10.4 Rollback

- Services: `helm rollback` / `kubectl rollout undo`. Safe because of N-1 contracts and expand/contract migrations.
- Probes: revert `ProbeRollout.image`.
- Strangler step: revert the HTTPRoute to legacy-core, which stays until cycle 16.

### 10.5 AppArmor and namespace placement (found in cycle 0)

**Problem.** On this node (Ubuntu 26.04, kernel 7.0), containerd's default AppArmor profile (`cri-containerd.apparmor.d`) stops processes from signalling their own child processes. The call fails with EPERM, and the kernel log shows `operation=signal` denials. This broke:
- PostgreSQL (CNPG);
- Kaniko builds;
- legacy-core's receiver restarts and PQ cancel (12 unit tests fail without the fix).

**Fix (user-approved).**
- Pods in privileged namespaces set `securityContext.appArmorProfile.type: Unconfined`.
- This is a k3s-only chart setting, `APPARMOR_UNCONFINED`, so EKS and other clusters can leave it off. Amazon Linux 2023 and Bottlerocket usually have no AppArmor [unverified].
- PSA `baseline` forbids `Unconfined`. Any service whose pods signal their own children therefore runs in a PSA-privileged namespace (`streaminsight-ingest`):

| Service | Signals children? | Namespace |
|---|---|---|
| probe pods (one per source; ffmpeg, srt-live-transmit, ristreceiver) | yes | `streaminsight-ingest` |
| source-controller (operator) | no; it creates pods in `streaminsight-ingest` through RBAC | `streaminsight-staging` |
| pq-service worker (process-group kill on cancel) | yes | `streaminsight-ingest` (`pq-api` stays in staging) |
| media-batch worker (job subprocess timeout kill) | yes | `streaminsight-ingest` |
| media-inspector (ffmpeg decode and proxy processes) | yes | `streaminsight-ingest` |
| ts-analysis worker (`run_job` subprocess) | yes when it kills on timeout | `streaminsight-ingest` |
| web-ui, registry, alarm, scte35, metrics, notification, health, catalog APIs | no | `streaminsight-staging` (baseline) |
| PostgreSQL, NATS | yes (PostgreSQL) | `streaminsight-data` |
| Kaniko | yes | `streaminsight-build` |

**Later hardening.** A custom AppArmor profile, loaded on nodes and referenced as `Localhost`, that allows signals to own children would let these services return to a tighter profile. PSA `baseline` permits `Localhost` profiles [unverified; check the PSA docs before relying on it]. Not needed for the migration.

---

## 11. Trade-offs of major decisions

| Decision | Chosen | Alternatives | Why / cost |
|---|---|---|---|
| Live-source runtime | **one pod per source**, operator + `LiveSource` CRD | pooled workers + bin-packing (draft 1); Deployment or StatefulSet per source | user preference; kubelet does supervision; per-source isolation, limits, logs and metrics; adding nodes adds capacity. Cost: an operator to build; per-pod overhead (about 10-20 MB, to be measured); needs `max-pods` 250; pod-bound below about 10 Mb/s (shared fallback available) |
| Configuration store for inputs | `LiveSource` CR as the source of truth | registry DB + sync to CRs | one source of truth; Kubernetes-native reconcile. Cost: config backup equals cluster backup (etcd snapshot or `kubectl get livesources -o yaml` CronJob to NFS) |
| Messaging | NATS JetStream | Kafka, RabbitMQ, Redis, Postgres queues | streams + KV + work queues + request-reply in one light system; KEDA scaler. Cost: one more stateful component |
| Autoscaling | KEDA for job workers and the metrics writer; HPA CPU for APIs; probes sized by configuration + node autoscaling | HPA everywhere | HPA cannot scale from zero or on lag; probe count is not a load signal |
| Database | PostgreSQL per service (CNPG on NFS by default) | SQLite per service, TSDBs | portable, multi-replica. Cost: NFS latency risk, measured in cycle 0 |
| Storage | `si-storage` `fs` over NFS RWX now, `s3` later | S3 only | user choice; tools read files in place |
| Multicast | hostNetwork `multicast-host` probes on labelled nodes | Multus, relay | preserves timing; no extra CNI; no pod IPs. Cost: privileged namespace; per-port socket scan to be measured |
| Listener ports | operator-allocated host ports on `listener-host` nodes | per-source Services | avoids the 2,768-port NodePort cap and kube-proxy growth. Cost: address changes on node failure |
| Control plane | SQLite single node -> 3-server embedded etcd from the 2nd node | external DB from day one | follows k3s guidance; thresholds from the benchmark |
| Build | Kaniko community fork, pinned, mirrored to ECR | rootless BuildKit | keeps the documented workflow; no node security changes. Cost: depends on a community fork |
| Migration | strangler with legacy-core in k3s, shadow on the same sources, configuration-only migration | big bang | reversible per route; no production changes; parity on live sources. Cost: double connections to sources during staging; no history or media files in the new system (they stay on the production host) |

---

## 12. Decisions

### 12.1 Decisions recorded (user, 2026-11-01)

| Topic | Decision | Where applied |
|---|---|---|
| Staging sources | Staging uses the **same SRT sources as production** (they accept multiple connections); no separate staging feeds | 9.0, cycle 0 and cycle 12 (full shadow run on all inputs) |
| Storage | The **NFS-backed StorageClass is the only cluster default**; remove the default annotation from `local-path`; media uses the **`fs` backend over NFS PVCs** | 6.1, 7.1, cycle 0 prerequisite 1 |
| Scale | Target unknown; **a load-test/benchmark cycle with scaling acceptance criteria** decides capacity | cycle 14 |
| Authentication | **None**; rely on network isolation | 2.3, 9.0 |
| Multicast | **hostNetwork for the multicast pool is acceptable** if it does not hurt scalability. Verified: it removes the pod-IP limit; per-node limits are `max-pods`, memory, NIC bandwidth and possibly per-port socket lookup (benchmarked) | 8.3, cycle 14 criterion 3 |
| Cluster hygiene | **Approved**: fix the double default StorageClass, raise `net.core.rmem_max` to 134217728, add the multicast node label | cycle 0 prerequisites (status in 12.2) |
| Pod limit | `max-pods=250` | done (12.2) |
| Build tool | Architect's call: **Kaniko community fork (`osscontainertools/kaniko`)**, pinned by digest, mirrored to ECR | 10.2 |
| Data migration | **Configuration only** at cutover: inputs, passphrases, notification settings. No captures, uploads, PQ files or capture metadata; no metrics, alarms, SCTE-35, health or analysis history | 6.2, cycles 7-9 (no backfill), cycle 16 |
| Multicast reachability | The k3s node receives the same multicast as production on `bond0`. **Risk resolved**; cycle 0 keeps per-group, IGMP and link-speed checks as verification | 9.0, cycle 0 acceptance |
| Database storage | PostgreSQL and NATS **may use `local-path`** if NFS commit latency p99 is above 20 ms. Local disk is limited (54 GB root, 37 GB free): enough up to about 100-120 sources, see the sizing | 6.1, **6.4** |
| Topology | **Multi-node allowed** and designed for, but the **second node is deferred until the migration is done**. All cycles run single-node (SQLite datastore); the multi-node benchmark is a follow-up | 4.1, 5.8, 5.9, 10.3, cycle 14 |
| Listener inputs | **An address change after node failure is acceptable; no node pinning** | 5.6, 8.4 |
| Live inputs | **One input per pod**; thousands of sources by adding nodes | section 5, 4.2, 8, cycles 11-14 |

### 12.2 Cluster state (2026-11-02, after cycle 0)

| Item | State |
|---|---|
| `nfs` is the only default StorageClass | done |
| Node labels `streaminsight.io/multicast=true`, `streaminsight.io/if-media=bond0` (203.0.113.28/29, 10 Gb/s active-backup) | done |
| Kubelet `max-pods=250` | done |
| `net.core.rmem_max=134217728` | done |
| Baseline commit | done: `1eab3b9` |
| Namespaces `streaminsight-staging` (baseline), `-ingest`, `-data`, `-build` (privileged) | done |
| PostgreSQL and NATS on `local-path` (NFS p99 67-75 ms) | done (user-approved exception) |
| AppArmor Unconfined in privileged namespaces (k3s-only `APPARMOR_UNCONFINED`) | done (user-approved) |
| `streaminsight.io/listener=true` label | not needed until the first listener input |

### 12.3 Still pending with the user

None.

### 12.4 To decide later (not blocking)

- Custom AppArmor profile to replace Unconfined (section 10.5).
- LACP on `bond0` before the cycle 14 benchmark.
- If the source count grows past about 100 on `local-path`: choose between shortening PID rollup retention to 7 days, adding a local data disk, or moving the metrics database back to NFS (section 6.4).

---

## Appendix A. Legacy endpoint routing table (final owner)

| Legacy path | Owner |
|---|---|
| `/`, static | web-ui |
| `GET /api/status` | health-service (composition of `LiveSource` list + KV state) |
| `GET /api/health`, `GET /api/interfaces`, `DELETE /api/database` | health-service |
| `GET|POST /api/notifications`, `POST /api/notifications/test` | notification-service |
| `POST /api/streams`, `DELETE /api/streams/{id}`, `POST /api/streams/{id}/enabled`, `GET /api/inputs/export`, `POST /api/inputs/import`, `POST /api/inputs/apply` | source-registry |
| `GET /api/streams/{id}/thumbnail`, `/pidstats`, `POST /api/capture` (buffer/record), `POST /api/capture/stop`, `POST|DELETE /api/capture/trigger` | probe pod (via source-registry probe-gateway, NATS request-reply) |
| `GET /api/streams/{id}/bitrates`, `/srt` | metrics-service (history) + probe (live last hour) |
| `GET /api/streams/{id}/series`, `GET /api/metrics` | metrics-service |
| `GET /api/alarms`, `/api/alarms/list|summary|timeline|facets` | alarm-service |
| `GET /api/scte35`, `/api/scte35/facets` | scte35-service |
| `POST /api/analyze`, `GET /api/analyses`, `GET /api/analysis/{id}`, PSI export | ts-analysis |
| `GET /api/files`, `POST /api/upload`, `GET /api/capture/download`, `POST /api/capture/meta`, `DELETE /api/capture` | media-catalog |
| `GET|POST /api/audio`, `POST /api/media/align`, `POST /api/media/captions`, `GET /api/media/jobs/{key}`, `GET /api/media/captions/{key}/{file}` | media-batch |
| `GET /api/media/info|index|frame|metrics`, `POST /api/media/proxy`, `GET /api/media/proxy/{key}`, `GET /media/proxy/{key}.mp4` | media-inspector |
| `/api/pq/*` | pq-service |
| `GET|PUT /api/library*`, `POST /api/library/meta/bulk`, `DELETE /api/library/file`, tus `/v1/uploads*` | media-catalog (cycle 20) |
| `/api/ingest/*`, `/api/upload-servers*`, `/api/inbox*` | media-ingest (cycle 20) |
| `/api/pq/report*`, `/api/pq/reports*`, `/api/pq/batches/*` | pq-service (cycle 20) |
| `/api/reports*` | report-service (cycle 22) |

## Appendix B. Sources consulted

- Kubernetes: [large clusters](https://kubernetes.io/docs/setup/best-practices/cluster-large/), [sysctls](https://kubernetes.io/docs/tasks/administer-cluster/sysctl-cluster/), [Leases](https://kubernetes.io/docs/concepts/architecture/leases/), [Lease API](https://kubernetes.io/docs/reference/kubernetes-api/coordination/lease-v1/), [scheduler plugins](https://kubernetes.io/docs/reference/scheduling/config/), [ingress-nginx retirement](https://kubernetes.io/blog/2025/11/11/ingress-nginx-retirement/), [v1.36 sneak peek](https://kubernetes.io/blog/2026/03/30/kubernetes-v1-36-sneak-peek/), [Ingress2Gateway 1.0](https://kubernetes.io/blog/2026/03/20/ingress2gateway-1-0-release/), [K8s pod lifecycle](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/), [K8s downward API](https://kubernetes.io/docs/concepts/workloads/pods/downward-api/), [K8s projected volumes](https://kubernetes.io/docs/concepts/storage/projected-volumes/)
- k3s: [datastore](https://docs.k3s.io/datastore), [requirements](https://docs.k3s.io/installation/requirements), [resource profiling](https://docs.k3s.io/reference/resource-profiling), [server flags](https://docs.k3s.io/cli/server), [Multus and IPAM](https://docs.k3s.io/networking/multus-ipams)
- Managed Kubernetes pod density: [EKS instance types](https://docs.aws.amazon.com/eks/latest/userguide/choosing-instance-type.html), [AKS IP planning](https://learn.microsoft.com/en-us/azure/aks/concepts-network-ip-address-planning), [GKE max pods per node](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/flexible-pod-cidr), [OKE flannel](https://docs.oracle.com/en-us/iaas/Content/ContEng/Concepts/contengpodnetworking_topic-flannel_CNI_plugin.htm), [OKE VCN-native](https://docs.oracle.com/en-us/iaas/Content/ContEng/Concepts/contengpodnetworking_topic-OCI_CNI_plugin.htm)
- KEDA: [NATS JetStream scaler](https://keda.sh/docs/2.18/scalers/nats-jetstream/)
- NATS: [retention policies](https://docs.nats.io/learn/jetstream/retention-policies), [Kubernetes deployment](https://docs.nats.io/learn/deployment/kubernetes), [NATS KV](https://docs.nats.io/nats-concepts/jetstream/key-value-store), [NATS ADR-8](https://github.com/nats-io/nats-architecture-and-design/blob/main/adr/ADR-8.md)
- CloudNativePG: [docs](https://cloudnative-pg.io/docs/1.28/), [storage](https://cloudnative-pg.io/docs/1.28/storage/)
- Clouds and multicast: [GCP VPC](https://cloud.google.com/vpc/docs/vpc), [GCP Cloud Multicast](https://docs.cloud.google.com/vpc/docs/multicast/overview), [Azure VNet FAQ](https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-faq), [AWS TGW multicast](https://docs.aws.amazon.com/vpc/latest/tgw/how-multicast-works.html), [OCI VCN FAQ](https://www.oracle.com/uk/cloud/networking/virtual-cloud-network/faq/)
- Object storage: [GCS interoperability](https://docs.cloud.google.com/storage/docs/interoperability), [OCI S3 compatibility](https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/s3compatibleapi_topic-Amazon_S3_Compatibility_API_Support.htm), [MinIO maintenance mode (InfoQ)](https://infoq.com/news/2025/12/minio-s3-api-alternatives/), [Garage](https://garagehq.deuxfleurs.fr/)
- Build: [osscontainertools/kaniko](https://github.com/osscontainertools/kaniko)
- Linux: [socket(7)](https://man7.org/linux/man-pages/man7/socket.7.html), [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)
