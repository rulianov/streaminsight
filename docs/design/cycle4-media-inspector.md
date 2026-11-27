# Cycle 4: media-inspector, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (unmodified `streamscope` package). Parent plan: `docs/migration-plan.md`, cycle 4. Pattern reused: `docs/design/cycle3-media-batch.md` (same image recipe, constraints, PostgreSQL + KEDA queue, chart layout, tester harness). This document states only what differs.

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| Code reuse | Install the unmodified baseline and add package `media_inspector`. Handler **subclasses `streamscope.app.ApiHandler`** and reuses, unbound and unchanged: `_frame`, `_metrics`, `_index`, `_media`, `_serve_file`, `_send`, `_json`, `_request_json`, `_query`, class `IndexCache`, `media.probe`, `ProxyManager.status`, `ProxyManager.path_for`, `ProxyManager._build` | `_frame`/`_metrics` only need `self.manager.cache_dir`, `self.manager.resolve_media` and the module-level `DECODE_SLOTS` (`app.py:25,111-117,603-645`). Only `ProxyManager.request` must be copied (it starts a thread, `media.py:1387-1402`): 4 lines of key derivation, pinned by a unit test |
| Workload kind | **Deployment** (2 replicas, HPA 2..4), **not** the plan's StatefulSet with a PVC per replica | With one shared RWX cache, every endpoint except the frame cache is replica-agnostic. Per-replica PVCs would duplicate the proxy cache (9.3 GB in production) and the index files per replica, and would need gateway stickiness for proxy status and MP4 serving too |
| Cache layout | One NFS RWX PVC **`media-inspector-cache`** at `/var/lib/media-inspector`, `cache_dir = /var/lib/media-inspector/cache` with the **legacy layout** (`index/`, `hdr/`, `proxy/`). A per-pod **`emptyDir` is mounted over `cache/frames`** (nested mount) | Index/HDR/proxy files are written once and read many times: fine on NFS. Frame-cache files are small, written 24 at a time per miss (`_cache_put`, `media.py:978-995`), every hit calls `os.utime` (a synchronous SETATTR on NFS) and every put scans the whole tree (`_cache_prune`). NFS write+fsync p50 is 42-50 ms (cycle 0). The nested mount puts frames on local disk **without changing `_frame`** |
| Sticky routing | **Not at the gateway.** In-service **frame affinity**: for `GET /api/media/frame` and `/api/media/index`, a replica computes the owner of `(resolved path, stream)` by rendezvous hashing over ready peer IPs (headless Service) and forwards one hop; the owner serves locally. Flag `affinity.enabled` (default true) | Gateway API session persistence is still Experimental ([GEP-1619](https://gateway-api.sigs.k8s.io/geps/gep-1619/)); the cluster has the **standard** channel CRDs v1.6.1 (checked read-only, no `sessionPersistence`). Traefik 3.7's Gateway API docs mention no sticky option ([Traefik Gateway API](https://doc.traefik.io/traefik/reference/routing-configuration/kubernetes/gateway-api/)); the only route is a Traefik-specific `TraefikService` backendRef, which users report as not sticky on 3.6 ([Traefik forum](https://community.traefik.io/t/httproute-with-sticky-session/28275)) [single source]. In-service affinity is portable to any gateway |
| Proxy generation | **Queued**: PostgreSQL table + KEDA ScaledJob `media-inspector-proxy` (max 4, `accurate`). The worker calls the real `ProxyManager._build` | Legacy runs each proxy as an unbounded in-process thread (`media.py:1399-1401`) with in-memory status (`self.jobs`). With 2+ replicas, `GET /api/media/proxy/{key}` on another replica would answer `missing` and the UI stops polling (`app.js:4540` filters `running`). A DB row gives every replica the same status and survives pod loss. It also keeps libx264 transcodes (8 threads each) out of the API pods |
| Proxy key | **Unchanged from legacy** (no version bump) | Unlike cycle 3, the key contains no `cache_dir` (`media.py:1393`), and `_decoder_revision()` is identical in legacy-core and media-batch images today (checked read-only: `(8, /usr/local/bin/ffmpeg 24832584 …452027, ffprobe 24627656 …452294)`). Equal keys let the tester compare keys and MP4s directly |
| Cache ownership vs media-batch | media-inspector **owns** `index/`, `hdr/`, `proxy/`, `frames/` in its own PVC. media-batch **keeps** its own `index/` and `alignment/` in `media-batch-data`; no cross-mounts in cycle 4 | Both are content-addressed by the same `_index_key`, so files are identical where they overlap; the cost is one duplicate index build per file per service. No media-batch release is needed. Convergence option in section 3.3 |
| `DECODE_THREADS` key issue | **Out of scope** (single node, 88 CPUs; multi-node deferred by the user). Guard only: the service logs `_decoder_revision()` at start, and the tester asserts it is equal in legacy-core, both API pods and the proxy worker | `PYTHON_CPU_COUNT` would pin it without code, but the image runs **Python 3.12.16** (checked), where it does not exist. Patching `media.DECODE_THREADS` does not reach the `run_job` subprocess, which would then write the index under a different key. The real fix (drop `DECODE_THREADS` from `_decoder_revision`, bump `INDEX_VERSION`) is a `media.py` change for when the baseline becomes `libs/si-analysis` |
| Namespace, AppArmor | `streaminsight-ingest`; **API and proxy worker both `Unconfined`** | The API signals its own children: `subprocess.run(timeout=120)` kills ffmpeg on timeout, and `run_job` (`frame_index`, timeout 1800 s) calls `process.kill()` (`worker.py:27-32`). The worker kills descendants on SIGTERM. Plan 10.5 already lists media-inspector as `yes` |
| DB | Database and role **`mediainspector`**, Secret `media-inspector-db`, one table `proxy_jobs`. **Readiness does not depend on the DB** | Frames, index, info and metrics need no DB. A DB outage only affects the two proxy-status calls |

## 1. Scope: endpoints that move

Behaviour identical to `app.py`, as in cycle 3 section 1 (compact JSON with `Cache-Control: no-store`; GET catches `KeyError/ValueError/OSError/JSONDecodeError/StopIteration` → 400 `{"error": str(exc)}`; POST also catches `TypeError`; body > 1 MiB → `request body too large`; POST to another routed path → 404 `{"error":"not found"}`; a GET inside a routed prefix that legacy would send to `_static` → `send_error(404)`; `HEAD` = `GET`). Every response adds `X-Served-By: media-inspector` and `X-SI-Pod: <pod name>` (the latter is new and used by the tester).

| Method + path | Legacy code (reused) | Response | Errors (verbatim, examples) |
|---|---|---|---|
| `GET /api/media/info?path=` | `media.probe(path, cache_dir)` (`app.py:296-299`) | probe JSON; video streams carry `gop` only if the index is cached | `path is required`; `path is outside the configured media directories`; `file does not exist`; ffprobe stderr |
| `GET /api/media/index?path=&stream=` | `_index` → `IndexCache.get` → `media.frame_index` (run_job, 1800 s) | index without `seek` | `selected stream is not video`; `invalid literal for int() …` |
| `GET /api/media/frame?path=&stream=&n=&fmt=&index=&deint=&parity=` | `_frame` (`app.py:603-626`) | PNG or JPEG; `Cache-Control: private, max-age=3600`; `X-Frame-Info` JSON (`cached` true/false) | `'n'`; `frame number out of range`; `Frame index revision changed; reload this video source before decoding`; `deinterlacer must be one of: …`; `field order must be one of: …`; `frame <n> could not be decoded: …` |
| `GET /api/media/metrics?a=&as=&an=&b=&bs=&bn=&deint=&parity=` | `_metrics` (`app.py:628-645`) | `{"psnr":{…},"ssim":{…}}` | `'an'`; ffmpeg last stderr line |
| `POST /api/media/proxy` `{path, stream?, deint?/deinterlace?, parity?, width?}` | copy of `ProxyManager.request` key + queue (section 2.4) | **202** always: complete doc, running doc, or new `{"key","status":"running","progress":0.0}` | `Playback width must be 960, 1280 or 0 (original)`; deint/parity errors; path errors; `int()` errors |
| `GET /api/media/proxy/{key}` (last segment) | `ProxyManager.status` unbound, `jobs` backed by DB | complete `{"key","status":"complete","progress":1.0, source_first_frame, source_picture_count, proxy_video_start, copied, preview_width, created}`; running `{"key","status":"running","progress"}`; failed doc `+ "error"`; else `{"key","status":"missing"}` | `invalid proxy key` |
| `GET /media/proxy/{key}.mp4` (Range) | `_serve_file(path_for(key), "video/mp4")` | 200/206 with `Accept-Ranges`, `Content-Range`; 416 with `Content-Range: bytes */<size>`; 404 `{"error":"not ready"}` if absent | `invalid proxy key`. A path under `/media/proxy/` not ending in `.mp4` → `send_error(404)` |

Status vocabulary: legacy never shows `queued` for proxies (thread starts at once). The DB row is `queued` but the doc stays `running`, progress 0.0, exactly as cycle 3 did for audio.

**Not migrated:** legacy-core's `cache/` (rebuildable). After a route rollback, legacy rebuilds what it needs; because keys are equal, a key the UI holds is valid on both sides once built there.

## 2. Service structure

```
services/media-inspector/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh, pyproject.toml (psycopg[binary]>=3.2,<4)
  constraints.txt            copy of services/media-batch/constraints.txt (legacy-core freeze)
  src/media_inspector/
    __main__.py              python -m media_inspector api | worker | migrate
    config.py store.py adapters.py api.py affinity.py worker.py log.py
  tests/                     unit tests (fixtures generated with ffmpeg at test time)
deploy/media-inspector/      Helm chart + db-init.sh (copy of media-batch's, DB=mediainspector ROLE=mediainspector APP_SECRET=media-inspector-db)
tests/cycle4/                tester scripts (section 6)
```

### 2.1 Image

Identical recipe to media-batch 1.0.1: `FROM si-media-base@sha256:653a128d...`, `pip install -c constraints.txt ./baseline` (git archive `1eab3b9`), uid 10001, `readOnlyRootFilesystem`, tag `1.0.0-<sha7>`. No new tools.

### 2.2 Configuration (env; one image)

| Var | Default | Notes |
|---|---|---|
| `MI_DB_URL` | Secret `media-inspector-db`/`uri` | API and worker |
| `MI_MEDIA_ROOTS` | `["/var/lib/streamscope/captures","/var/lib/streamscope/uploads"]` | as cycle 3 (append staging `media_dirs` if non-empty) |
| `MI_CACHE_DIR` | `/var/lib/media-inspector/cache` | `frames/` under it is the emptyDir mount |
| `MI_AFFINITY` | `true` | frame/index affinity on/off |
| `MI_PEERS_DNS` | `media-inspector-peers.streaminsight-ingest.svc.cluster.local` | headless Service |
| `MI_PEERS_REFRESH_S` / `MI_HOP_CONNECT_S` / `MI_HOP_TIMEOUT_S` | `5` / `1` / `1900` | hop read timeout covers an index build (1800 s) |
| `POD_IP`, `POD_NAME` | downward API | |
| `MI_HEARTBEAT_S` / `MI_STALE_S` / `MI_MAX_ATTEMPTS` | `2` / `90` / `3` | worker and reaper, as cycle 3 |

`/healthz` (process alive) and `/readyz` (`MI_CACHE_DIR` and `MI_CACHE_DIR/frames` writable; media roots readable). Not the DB.

### 2.3 Adapters and handler (load-bearing)

```python
from streamscope.app import ApiHandler, IndexCache          # unmodified
from streamscope.monitor import MonitorManager
from streamscope import media

class Files:            # duck-typed MonitorManager: what _media/_index/_frame/_metrics/log_message touch
    resolve_media = MonitorManager.resolve_media
    def __init__(self, roots, cache_dir): self.media_roots = [...resolved]; self.cache_dir = Path(cache_dir); self.settings = {"access_log": False}

class DbProxyJobs(Mapping):   # stands in for ProxyManager.jobs: key -> doc of a queued/running/failed row (complete rows -> absent; the file is the truth)

class Proxies:          # duck-typed ProxyManager
    status = media.ProxyManager.status; path_for = media.ProxyManager.path_for
    def __init__(self, cache_dir, store): self.dir = Path(cache_dir) / "proxy"; self.jobs = DbProxyJobs(store)

def proxy_key(path, stream, deint, parity, width):   # VERBATIM copy of media.py:1390-1393 (validation + key)

class Handler(ApiHandler):  # manager = Files, proxies = Proxies, indexes = IndexCache() (per process, LRU 16 as legacy)
    do_GET / do_POST: verbatim dispatch of the 7 routed branches (app.py:296-311, 435-444); anything else
    inside the routed prefixes falls to the legacy behaviour (send_error(404) for GET, 404 JSON for POST)
```

`test_proxy_key_matches_legacy`: patch `threading.Thread` in `streamscope.media` with a no-op, call the real `ProxyManager(tmp).request(...)` for (width 1280, deint off), (0, `"1"`), (960, `bwdif`, `tff`), and assert `proxy_key` returns the same key; also assert the three width/deint/parity error texts are identical.

### 2.4 Request flows

**Frame affinity** (`affinity.py`, only `GET|HEAD /api/media/frame` and `/api/media/index`):
1. If `MI_AFFINITY` is off, the request has header `X-SI-Hop`, or fewer than 2 peers are known: serve locally.
2. Resolve `self._media(query["path"])` and `stream`. Any exception: serve locally (so validation errors come from the normal code path and stay verbatim).
3. `owner = max(peers, key=lambda ip: sha1(f"{ip}|{path}|{stream}"))` (rendezvous hashing; peers = sorted A records of `MI_PEERS_DNS`, refreshed every 5 s in a thread; only ready pods are published).
4. Owner is self: serve locally. Otherwise forward `self.path` unchanged to `http://<owner>:8080` with `X-SI-Hop: 1` (per-peer keep-alive `http.client` connections, connect timeout 1 s, read timeout 1900 s). Relay status, `Content-Type`, `Content-Length`, `Cache-Control`, `X-Frame-Info`, `X-Served-By`, `X-SI-Pod` and the body (streamed in 1 MiB chunks).
5. Connect error or reset before the status line: serve locally and count `affinity_fallback`.

Effect: all frames and the index build of one file stream land on one replica, so `_FRAME_LOCKS`, `DECODE_SLOTS` and the frame cache behave as in the single legacy process. Per-file stickiness holds for every client, not just one browser. Scaling or a pod restart remaps about 1/N of the files (cold misses only, never wrong frames: folder keys include file size, mtime and decoder revision).

Counters (logged every 60 s as JSON): `frame_local_hit`, `frame_local_miss` (from `info["cached"]`), `forwarded`, `affinity_fallback`, `peers`.

**Proxy POST** (one transaction under `pg_advisory_xact_lock(hashtext('media-inspector:proxy:'||key))`):
1. Validate as legacy: `_media(path)`, `int(stream)`, `int(width)`, then `proxy_key(...)` (width check and `deint_settings` raise the legacy texts).
2. `Proxies.status(key)`: `complete` (file exists) or `running` → return it with 202.
3. Otherwise upsert: `INSERT … ON CONFLICT (key) DO UPDATE … WHERE proxy_jobs.status IN ('failed','complete')` with `status='queued'`, `attempts=0`, `params={path, stream, deint, parity, width}` (normalised), doc `{"key","status":"running","progress":0.0}`. Return the doc with 202.

**Proxy GET status**: `Proxies.status(key)` (file first, then the row doc, else `missing`).

### 2.5 Worker (`python -m media_inspector worker`, one Kubernetes Job per claimed row)

Copy media-batch `worker.py` structure (claim with `FOR UPDATE SKIP LOCKED`, heartbeat 2 s, SIGTERM re-queue, `kill_descendants` via psutil, reaper in the API every 30 s, retry cap 3). Differences:
- **Run**: `pm = media.ProxyManager(MI_CACHE_DIR)`; `pm.jobs[key] = dict(row.doc)`; `pm._build(key, Path(path), stream, deint, parity, width)` in the main thread. The heartbeat copies `pm.jobs[key]["progress"]` into the row doc.
- `_build` already publishes in the right order (meta `<key>.json`, then `replace` of `<key>.tmp.mp4` → `<key>.mp4`, `media.py:1520-1529`) and catches every exception into `status=failed, error`. After it returns: `UPDATE … SET status = pm.jobs[key]["status"], doc = pm.jobs[key] WHERE key AND worker = me`.
- `_build` calls `frame_index(path, stream, cache_dir)` (`run_job`): the index lands in the shared `index/`, where the API finds it.
- **No job timeout** (legacy has none); `activeDeadlineSeconds: 14400` is the backstop, and the reaper then retries. A leftover `<key>.tmp.mp4` is overwritten by the next attempt (`-y`).
- Reaper text after 3 attempts: `the proxy worker stopped unexpectedly <n> times` (new; legacy loses the job on restart and answers `missing`).
- `_low` keeps `ionice -c2 -n7 nice -n 10`.

## 3. Data

### 3.1 Database `mediainspector`

```sql
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS proxy_jobs (
  key          text PRIMARY KEY CHECK (key ~ '^[0-9a-f]{40}$'),
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  params       jsonb NOT NULL,        -- {path, stream, deint, parity, width}, normalised
  doc          jsonb NOT NULL,        -- exactly the legacy job dict
  created      timestamptz NOT NULL DEFAULT now(),
  worker       text, heartbeat_at timestamptz, attempts int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS proxy_jobs_status_created ON proxy_jobs (status, created);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
```

Provisioning as cycle 3: add to `deploy/platform/cnpg/cluster.yaml` `spec.managed.roles`:

```yaml
      - name: mediainspector     # cycle 4; password Secret created by deploy/media-inspector/db-init.sh
        ensure: present
        login: true
        passwordSecret:
          name: mediainspector-db-credentials
```

then `db-init.sh` creates the `Database` CR `mediainspector` and Secret `media-inspector-db` (key `uri`) in `streaminsight-ingest`.

### 3.2 Volumes and ownership

| Data | Location | Owner | Readers / writers |
|---|---|---|---|
| captures, uploads | `legacy-core-data` (RWO local-path) mounted **read-only** at `/var/lib/streamscope` | legacy-core (media-catalog from cycle 5) | API and proxy worker read |
| `cache/index/`, `cache/hdr/` | `media-inspector-cache` (NFS RWX, 40Gi) | media-inspector | API (rw), proxy worker (rw) |
| `cache/proxy/` (`<key>.mp4`, `<key>.json`, `<key>.tmp.mp4`) | same PVC | media-inspector | worker writes; API reads and serves Range |
| `cache/frames/` | **per-pod `emptyDir`** (`sizeLimit: 3Gi`) mounted at `/var/lib/media-inspector/cache/frames` | media-inspector (each replica) | API only; legacy prune keeps it at 2 GiB (`FRAME_CACHE_BYTES`) |
| `/tmp` | `emptyDir` 2Gi | | decode slices, `run_job` result files (an index JSON can be tens of MB) |
| proxy job state | DB `mediainspector` | media-inspector | API and worker |

The nested mount (emptyDir inside the NFS mount) needs the kubelet to create `cache/frames` on the NFS share at first start. The share is `0777` (cycle 0), so this works under root squash. The tester verifies it with `mount` inside the pod.

Retention: legacy never deletes proxies (9.3 GB in production). 40Gi with an 80% alert; a proxy retention CronJob is listed under "not done".

### 3.3 Relation to media-batch caches (cycle 3 open item)

- `alignment/` (fingerprints `.npy`) is used only by `alignment.align`: **media-batch owns it**, unchanged.
- `index/` is written by both services into their own volumes. Files share keys and content (`_index_key` uses the same decoder revision in both images), so they never conflict; they are just built twice.
- `media-batch-data` and `legacy-core-data` are not touched by media-inspector (apart from the read-only media mount).
- **Convergence (optional, later, config-only)**: media-batch mounts `media-inspector-cache` with `subPath: cache/index` at `/var/lib/media-batch/cache/index`, using the same nested-mount trick. align then reuses the Inspector's index. Precondition: accept that `build_frame_index` writes non-atomically (`media.py:844`), so a concurrent reader in the other service can get a `JSONDecodeError` (a 400 or a failed align, which a retry fixes). Decide this after cycle 5, not now.

## 4. Placement and resources (Helm chart `deploy/media-inspector`, namespace `streaminsight-ingest`)

Node now (read-only, 2026-11-02): 88 CPU / 64 GB allocatable; requests **3.78 CPU / 6.7 GiB**; actual use **2.9 CPU / 4.8 GiB**. Largest requests: legacy-core 2 CPU / 4Gi, si-pg 0.5 / 1Gi, pq-api 2 x 0.2, media-batch-api 2 x 0.1, KEDA 3 x 0.1.

| Object | Spec |
|---|---|
| Deployment `media-inspector-api` | 2 replicas, `maxUnavailable: 0, maxSurge: 1`, preStop sleep 5 s, `terminationGracePeriodSeconds: 130` (lets a decode finish); requests `cpu: "2"`, `memory: 2Gi`; limit memory `6Gi`; **no CPU limit** (6 decode slots x 8 threads burst; `nice 10`/`ionice` keep them behind probes); `appArmorUnconfined: true`; PDB `minAvailable: 1` |
| HPA `media-inspector-api` | min 2, max 4, CPU `averageUtilization: 150` (of the 2-CPU request), scale-down stabilisation 600 s (each scale event remaps ~1/N of files to cold caches) |
| Service `media-inspector-api` | ClusterIP 80 → 8080 |
| Service `media-inspector-peers` | headless, same selector, port 8080, `publishNotReadyAddresses: false` |
| ScaledJob `media-inspector-proxy` | requests `cpu: "4"` (quoted), `memory: 1Gi`; limit memory `3Gi`; no CPU limit; `maxReplicaCount: 4` (A and B of one comparison build in parallel, as legacy); `scalingStrategy.strategy: accurate`; trigger `postgresql`, `SELECT count(*) FROM proxy_jobs WHERE status='queued'`, `targetQueryValue: "1"`, `pollingInterval: 5`; `activeDeadlineSeconds: 14400`; `backoffLimit: 0`, `podReplacementPolicy: Failed`, `ttlSecondsAfterFinished: 600`, `terminationGracePeriodSeconds: 30`; `appArmorUnconfined: true` |
| PVC `media-inspector-cache` | `nfs`, RWX, 40Gi |
| securityContext | uid 10001, drop ALL, no privilege escalation, read-only root filesystem |

Memory basis (estimates, the tester measures peaks): `IndexCache` holds up to 16 indexes per process (a 1 h 50 fps index is about 180k frames x 10 lists, tens of MB in Python); each decode keeps a window of 12 PNG frames in memory (`capture_output` plus `read_bytes`), up to 6 at a time; libx264 `veryfast` 1080p is a few hundred MB.

Worst case all active: inspector 2 x 2 (4 at HPA max: 8) + proxy 4 x 4 + media-batch 2 + 2 x 1 + pq-worker 6 + current 3.8 ≈ **36 CPU (41%)**, ≈ 22 GiB requests. Fits beside the plan's single-node probe ceiling (about 40 CPU) only if not all peak at once; requests reflect bursts, not steady use. Local disk: 2 x 3Gi frames + 2 x 2Gi `/tmp` = 10Gi worst case of the 37 GB free root disk (plan 6.4); the tester records actual use.

## 5. Gateway routing

HTTPRoute `media-inspector` in `streaminsight-ingest`, attached to Gateway `streaminsight` in `streaminsight-staging` (same as cycles 2-3):

```yaml
rules:
  - matches:
      - path: { type: Exact,      value: /api/media/info }
      - path: { type: Exact,      value: /api/media/index }
      - path: { type: Exact,      value: /api/media/frame }
      - path: { type: Exact,      value: /api/media/metrics }
      - path: { type: PathPrefix, value: /api/media/proxy }   # POST /api/media/proxy and GET /api/media/proxy/{key}
      - path: { type: PathPrefix, value: /media/proxy }       # GET /media/proxy/{key}.mp4
    backendRefs: [{ name: media-inspector-api, port: 80 }]
```

- No `PathPrefix /api/media` (cycle 3 rule). Disjoint from media-batch (`/api/media/align` Exact, `/api/media/captions`, `/api/media/jobs` PathPrefix), pq-service (`/api/pq`) and web-ui (Exact static paths). PathPrefix matches whole segments, so `/api/media/proxyX` stays with legacy.
- Paths inside the prefixes that legacy treats as static misses (`GET /api/media/proxy`, `GET /media/proxy/x`) answer `send_error(404)` here too.
- Rollback: `--set route.enabled=false`. legacy-core's own ProxyManager and caches never stopped.

## 6. Tester acceptance (`tests/cycle4/`, harness copied from `tests/cycle3/common.sh`)

L = legacy-core, P = media-inspector. Latency and hit-rate tests run from a **one-shot in-cluster pod** against both Services directly (no port-forward noise), and again through the gateway for P.

**6.0 Preconditions**
1. `_decoder_revision()` is equal in legacy-core, both API pods and a proxy worker (also logged at start). ffmpeg/ffprobe sha256 equal.
2. `pip freeze` pins equal (as cycle 3).
3. `mount` in an API pod shows the emptyDir at `…/cache/frames` over the NFS mount; `frames/` on the share stays empty after tests.
4. uid 10001 can read `captures/` and `uploads/`.

**6.1 Test media** (generated with ffmpeg in legacy-core into `uploads/` with unique run names, as cycle 3):
- `prog`: 1080p25 H.264 yuv420p, 20 s, AAC stereo (covers the proxy `-c:v copy` path with `width 0`).
- `int`: 1080i25 H.264 TFF (`-flags +ildct+ilme`), 20 s, MP2 audio (deinterlaced proxy, `deint auto/bwdif/yadif/w3fdif`, parity `tff/bff`).
- `disc`: two segments concatenated with a PTS reset (`segments > 1`, `segment_starts`).
- `hdr`: HEVC Main10 with PQ/BT.2020 signalling if the static ffmpeg has libx265 (HDR verdict in `/api/media/info`); skip with a note if not.
- Real: one 60 s buffer capture of a live staging input (`POST /api/capture` on L).

**6.2 Unit tests in the image** (one-shot test pod): baseline `test_features.py` media tests pass unchanged; service tests incl. `test_proxy_key_matches_legacy`, affinity owner stability (same owner for a fixed peer set; ~1/N remap when a peer is added), hop loop guard.

**6.3 Endpoint and error parity** (same status and body on L and P): missing/outside/nonexistent `path` on all four GETs; `stream=x`; `stream=1` on an audio stream (`selected stream is not video`); frame without `n`, `n=-1`, `n=count`, `index=999`, `deint=foo`, `parity=foo`; metrics without `an`; `POST /api/media/proxy` with `{}`, `width 720`, `width "x"`, `width null` (TypeError → 400), `deint "foo"`; `GET /api/media/proxy/xyz` (`invalid proxy key`); `GET /api/media/proxy/<40 zeros>` (`missing`); `GET /media/proxy/<40 zeros>.mp4` (404 `not ready`); `GET /media/proxy/abc` and `GET /api/media/proxy` (404, status only); `POST /api/media/info` (404 JSON); body > 1 MiB.

**6.4 Results parity** (per test file):
- `/api/media/index`: JSON **exactly equal** (stream 0 and the video stream index).
- `/api/media/info`: equal, once before and once after the index exists on both sides (the `gop` field).
- `/api/media/frame`: for n in {0, 1, key-1, key, mid, count-1} x fmt {png, jpg} x deint {off, auto, bwdif tff, yadif bff}: **PNG decoded pixels identical** (`ffmpeg -i f.png -f rawvideo -pix_fmt rgb24 - | sha256sum`), JPEG bytes identical, `X-Frame-Info` equal except `cached`.
- `/api/media/metrics`: equal JSON for (prog n, int n) and (prog n, prog n+3).
- Proxies (prog `width 0` copy, prog 1280, int auto 960, real capture 1280): **keys equal**; complete docs equal except `created`; MP4 **video `framemd5` equal** to legacy's (audio AAC compared by duration and stream layout). Then "matched A/B frames": for 5 sample n, the proxy frame at `t[n] - source_first_frame + proxy_video_start` (decoded with ffmpeg, scaled to the proxy size) equals the Inspector frame n scaled the same way (PSNR > 45 dB for transcoded, identical for copy).
- **Range** on a complete proxy, L vs P equal status and headers: `-r 0-99` (206, 100 bytes, `Content-Range: bytes 0-99/<size>`), `-r 100-`, `-r -100`, `-r <size>-` (416, `bytes */<size>`), no Range (200, `Accept-Ranges: bytes`), `HEAD`. Bytes of each range equal the same slice of the full file.

**6.5 Frame cache and latency**
1. Hit rate (2 replicas, affinity on): fresh file, step n = 0..239 sequentially (PNG), then (JPG); hit = `X-Frame-Info.cached`. **P ≥ 90%** for PNG and JPG; record L for reference (expected 11/12 and 23/24). Repeat with 4 files in parallel: both pods serve (`X-SI-Pod`), `forwarded > 0`, hit rate still ≥ 90%.
2. Same with `affinity.enabled=false` (record only; expected well below 90%). This documents why affinity exists.
3. Warm p95: after pass 1, 3 passes of the same 240 frames in shuffled order, 1 client and 4 parallel clients. **p95(P) ≤ 1.5 x p95(L)**, both in-cluster; record the gateway figure for P.
4. Cold step latency (first frame of each window): record p50/p95 for L and P (not gating).
5. emptyDir usage stays ≤ 2.1 GiB after a stepping run across many files (legacy prune).

**6.6 Proxy queue and scaling**
- Idle: 0 proxy Jobs. A/B POST (two files): 2 Jobs within 30 s, both progress concurrently; status polled on **both** API pods (via pod IPs) is identical while running; 0 Jobs within 60 s after completion.
- 6 distinct proxies: never more than 4 Jobs; the rest stay `running`/0.0 in the doc and start as slots free.
- Re-POST of a running key returns the running doc; of a complete key, the complete doc (no new Job).
- Record peak CPU/memory per proxy worker and per API pod (`kubectl top pod` every 2 s) and adjust limits before closing.
- HPA: CPU load from 4 parallel cold-stepping clients scales the API to 3+ and back to 2 after the stabilisation window (record only).

**6.7 Restart and failure**
- SIGTERM'd proxy worker re-queues; the job completes; no `.tmp.mp4` left. Forced kill (relabel row worker first, cycle 2 method) reaped within 120 s; 3 crashes → `failed` with the reaper text.
- Delete one API pod during a stepping loop: no 5xx except requests in flight to the deleted pod (preStop drains them); `affinity_fallback` or a peer-set change in logs; stepping continues.
- DB outage emulation (scale the Secret URI to a wrong host in a scratch release, or `NetworkPolicy` deny to si-pg): frame/index/info still 200, `/readyz` stays ready, proxy POST fails with 5xx (documented).
- No new `apparmor="DENIED" operation="signal"` in the node kernel log; an ffmpeg decode forced to time out (unit test with patched timeout) is killed.

**6.8 Gateway and UI**: `X-Served-By: media-inspector` on all 7 paths; `/api/media/align`, `/api/media/jobs/x`, `/api/media/captions/a/b/c` still media-batch; `/api/files` still legacy. Browser Inspector pass: open a file, step frames forward/backward, deinterlace modes, A/B compare with metrics, Play builds proxies (frame-by-frame meanwhile, then video), seek in the video.

**6.9 Rollback** (copy `tests/cycle3/11-rollback.sh`):
- `route.enabled=false` with a **trap** that re-enables the route on any exit; then all 7 paths have no `X-Served-By`, and a frame request and a proxy build complete against legacy through the gateway; re-enable.
- Rolling update (pod annotation) and `helm rollback` under a 5 rps loop of warm `/api/media/frame` plus `/media/proxy/<key>.mp4` Range requests: no non-2xx, no dropped request.

## 7. Risks

1. **Warm p95 with one hop.** About half the frame requests take an extra in-cluster hop carrying a PNG of a few MB. If 6.5.3 misses 1.5x, first try a JPG-only comparison to see whether the cost is body size; the fallback is a Traefik `TraefikService` sticky-cookie spike (Traefik-specific, see section 0), recorded as a deviation.
2. **Index build races.** `build_frame_index` writes non-atomically; the proxy worker and an API replica can build the same index at once (affinity covers API replicas only). A reader can get `JSONDecodeError` → 400 once; a retry succeeds. Same race as legacy, wider on NFS.
3. **RWO `legacy-core-data`** pins API and worker to the legacy-core node (ends in cycle 5).
4. **`DECODE_THREADS` in keys** (section 0): only cache misses on mixed-CPU nodes, never wrong output; fix later in `media.py`.
5. **Proxy start latency** 5-15 s (KEDA + pod start) vs immediate in legacy; the UI already shows frame-by-frame playback and polls.
6. **Unbounded proxy cache** (legacy parity) on a 40Gi NFS PVC; alert at 80%.
7. **Index memory**: `IndexCache` per replica instead of one process; affinity keeps each file's index on one replica, so total memory stays close to legacy.

## 8. Not done in cycle 4

- `/v1/media/*` contract with `file_id` (cycle 5 adds logical IDs).
- Proxy retention CronJob; frame-cache size as a setting (`FRAME_CACHE_BYTES` is bound at import).
- Shared `index/` with media-batch (section 3.3).
- `DECODE_THREADS` key fix.
- NetworkPolicies; multi-node.

## 9. Open questions

None blocking. Defaults chosen: Deployment + in-service affinity instead of StatefulSet + gateway stickiness; queued proxies with at most 4 concurrent builds (legacy is unbounded); 40Gi cache PVC; API and proxy worker AppArmor `Unconfined`; separate index caches per service.
