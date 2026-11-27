# Cycle 3: media-batch, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (working tree identical). Parent plan: `docs/migration-plan.md`, cycle 3. Pattern reused: `docs/design/cycle2-pq-service.md` (read it first; this document only states what differs).

## 0. Decisions at a glance

| Topic | Decision | Why (code evidence) |
|---|---|---|
| Code reuse | Install the **unmodified baseline `streamscope` package** (git archive `1eab3b9`) and add package `media_batch` with thin adapters. Reused unbound or as-is: `MediaJobs.status`, `MediaJobs.artifact`, `MonitorManager.resolve_media`, `worker.run_job`, `alignment.align`, `captions.analyze`, `audio.analyze_audio`, and the `ApiHandler` helpers `_send`, `_json`, `_request_json`, `_query`, `_serve_file` | The only functions that cannot be reused unbound are `MediaJobs.request` and `MonitorManager.audio_levels`, because each starts an in-process thread. Their key derivation and branching are copied verbatim (about 30 lines in total). A unit test pins the copies to the originals (section 2.3) |
| Job-key identity | Copied from `MediaJobs.request` unchanged, except **`"version": 2`** (legacy `1`). The audio key (`sha1("<path>|<size>|<mtime_ns>|audio-v1")`) is **not** changed | The plan asks for the bump (tool paths and mtimes differ per image). The keys already differ from legacy, because `cache_dir` is part of `params` and so of the identity. The bump also guarantees that a later shared cache never mixes the two. The audio key is opaque to the UI, which polls by `path`. Keeping it lets the parity test compare `key` directly |
| Sync vs. queued | **Synchronous** (API only): `GET /api/media/jobs/{key}`, `GET /api/media/captions/{key}/{file}`, `GET /api/audio`, and the cache-hit or in-flight answers of the POSTs. **Queued** (worker): the work behind `POST /api/media/align`, `POST /api/media/captions`, `POST /api/audio` (`start=True`) | Legacy already returns 202 and polls (`app.js:29-39`, `3525-3545`). A queue keeps API pods light and survives pod loss |
| Queue + state | PostgreSQL database **`mediabatch`** (role `mediabatch`) on `si-pg`, one table `jobs`; claim with `FOR UPDATE SKIP LOCKED`; KEDA `postgresql` trigger. Not NATS `JOBS_MEDIA` | Same reasoning as cycle 2: low rate, and state must be queryable. The name has no `_` because the role name is reused in the Secret name `<role>-db-credentials`, which must be DNS-1123 |
| Workers | **Two KEDA ScaledJobs from one template and one image**: `media-batch-worker` (tasks `align` and `captions`, `maxReplicaCount: 1`, mirroring `Semaphore(1)` in `media_jobs.py:21`) and `media-batch-audio` (task `audio`, `maxReplicaCount: 2`; legacy is unbounded) | In legacy, audio runs outside the media slot (`monitor.py:2300-2345`). One shared worker would put a 1-minute audio job behind a 30-minute captions job |
| `/api/audio` and live monitors | **No dependency on live monitors.** `audio_levels` uses only `resolve_media` (`media_roots`), `cache_dir`, `self.lock` and `self.audio_jobs`, never `self.workers`. **No call to legacy-core is needed, and nothing is deferred.** Live recordings reach the service only as files in `captures/`, through the shared read-only mount | `monitor.py:2215-2221`, `2300-2345` |
| Media inputs | Mount `legacy-core-data` **read-only at `/var/lib/streamscope`** (as pq-service). Media roots `/var/lib/streamscope/captures` and `/var/lib/streamscope/uploads`, plus the staging config's `media_dirs` (expected `[]`; the tester verifies it) | `resolve_media` uses `capture_dir`, `upload_dir` and `media_dirs` (`monitor.py:1701-1708`); `legacy-core/templates/deployment.yaml:41-42` forces these paths. Identical paths give identical `path` fields in the results |
| Results and caches | One **NFS RWX PVC `media-batch-data`** (20Gi) at `/var/lib/media-batch`. `cache_dir = /var/lib/media-batch/cache` has the legacy layout: `media-jobs/<key>.json`, `media-jobs/artifacts/<key>/`, `index/`, `alignment/`, `audio/<key>.json` | Keeping the layout lets `MediaJobs.status` and `MediaJobs.artifact` run unbound. Writes are write-once JSON, `.npy` and exports, not fsync-heavy, so NFS is allowed (plan 6.1). The 256 MiB cap per captions job (`captions.py:301`) and caption exports exceed the local-path budget |
| Scratch | Worker `emptyDir` `/work` (captions `output_dir`) and `/tmp` (`run_job` result files) | A fresh directory per attempt. On a retry, legacy would zip leftovers of a crashed attempt into `captions.zip` (`captions.py:299-303` zips every file in `output_dir`) |
| Namespace | `streaminsight-ingest` for the API, both workers and the HTTPRoute (as pq-service). **Deviation from the plan**, which places the API in staging: the API needs the namespace-scoped PVC `legacy-core-data` | AppArmor `Unconfined` is set on the **workers only** (`run_job(isolate=True)` uses `os.killpg`, and `subprocess.run(timeout=...)` kills children). The API starts no subprocesses (identity uses only `shutil.which` and `stat`), so it keeps the default profile |

## 1. Scope: endpoints that move

Behaviour must be identical to `app.py`:
- JSON is compact, with `Cache-Control: no-store`.
- `KeyError/TypeError/ValueError/OSError/JSONDecodeError` returns 400 `{"error": str(exc)}`; GET also catches `StopIteration`.
- A request body over 1 MiB returns 400 `request body too large`.
- POST to an unknown path returns 404 `{"error":"not found"}`. GET to an unknown path inside the routed prefixes returns `send_error(404)`, as legacy's `_static` miss does.
- `HEAD` = `GET`.
- The service adds the header `X-Served-By: media-batch` by overriding `end_headers`.

| Method + path | Legacy code | Response | Errors (verbatim) |
|---|---|---|---|
| `POST /api/media/align` `{a, b, as?, bs?, search_s?}` | `app.py:336-343`, then `MediaJobs.request("align", {a, b, as, bs, search_s, cache_dir})` | **202**, one of: `{"key","status":"complete","progress":1,"result":{...}}` (cache hit); the in-flight doc `{"key","task","status":"queued"\|"running","progress"}`; or the new queued doc | `Alignment search must be between 1 and 120 seconds`; `path is required`; `path is outside the configured media directories`; `file does not exist`; `could not convert string to float: ...`; **`Media analysis queue is full; wait for an existing job`** |
| `POST /api/media/captions` `{path}` | `app.py:344-347` | 202, as above | as above, without the search error |
| `GET /api/media/jobs/{key}` (key = last path segment) | `MediaJobs.status` | the job doc; when complete, it also carries `"result"` (in-memory form with `task`), or for a cache-file-only hit `{"key","status":"complete","progress":1,"result"}`. A failed job adds `"error"` | `invalid media job` (not `[a-f0-9]{64}`); `media job not found` |
| `GET /api/media/captions/{key}/{file}` | `app.py:291-295`: `len(parts) != 6`, then `MediaJobs.artifact`, then `_serve_file(..., "application/octet-stream", download=True)` | file bytes, with Range/206, `Content-Disposition: attachment; filename*=UTF-8''<name>`, `Cache-Control: private, max-age=3600`; 404 `{"error":"not ready"}` if the file is missing | `invalid caption export path`; `caption export not found`; plus the status errors |
| `GET /api/audio?path=` | `audio_levels(path)` | `{"status":"running","progress","key"}`, or `{"status":"complete","key","result"}`, or the failed doc `{"status":"failed","progress","key","error"}`, or `{"status":"missing","key"}` | `path is outside ...`; `file does not exist` |
| `POST /api/audio` `{path, force?}` | `audio_levels(path, start=True, force=bool(force))` | **202**: a running doc returns as-is (even with `force`); `force` deletes the cache; a cache hit returns complete; otherwise it enqueues and returns `{"status":"running","progress":0.0,"key"}` | same |

**Audio doc status:** an audio job keeps `doc.status = "running"` while the DB column says `queued`. The UI shows progress only for `running` and treats any other status as "not started" (`app.js:3540-3549`). Legacy never exposes `queued` for audio, so the service must not either.

**No legacy data is imported.** Legacy media jobs live only in memory and in `cache/media-jobs/*.json`, and are rebuildable. After a route rollback, legacy still has its own cache.

## 2. Service structure

```
services/media-batch/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh (as pq-service), pyproject.toml (psycopg[binary]>=3.2,<4)
  constraints.txt             pip freeze of the legacy-core image (section 2.1)
  src/media_batch/
    __main__.py               python -m media_batch api | worker --class media|audio | migrate
    config.py  store.py  adapters.py  api.py  worker.py  log.py
  tests/                      unit tests; fixtures reuse tests/test_accessibility.py generators
deploy/media-batch/           Helm chart + db-init.sh
tests/cycle3/                 tester scripts (section 6)
```

### 2.1 Image

- `FROM si-media-base@sha256:653a128d...` (the same digest as pq-service; it has ccextractor 0.94 and tesseract + eng).
- The baseline is installed with `pip install -c constraints.txt ./baseline`.
- **`constraints.txt` pins numpy, srt, defusedxml and psutil to the versions in the running legacy-core image.** Get them read-only with `kubectl -n streaminsight-ingest exec deploy/legacy-core -- pip freeze` (deployer or tester). The `srt` version controls SRT and WebVTT text, and numpy controls alignment similarity. Without the pins, "identical artifacts" can fail for reasons that have nothing to do with the service. Apply the same pin to pq-service at its next release.
- User 10001, `readOnlyRootFilesystem`. Tag `1.0.0-<sha7>`.

### 2.2 Configuration (env; one image)

| Var | Default | Notes |
|---|---|---|
| `MB_DB_URL` | Secret `media-batch-db`/`uri` | |
| `MB_MEDIA_ROOTS` | `["/var/lib/streamscope/captures","/var/lib/streamscope/uploads"]` | append the staging `media_dirs` if it is not empty |
| `MB_CACHE_DIR` | `/var/lib/media-batch/cache` | becomes `params["cache_dir"]` and is part of the key |
| `MB_WORK_DIR` | `/work` | worker only |
| `MB_CLASS` | `media` or `audio` | worker only |
| `MB_HEARTBEAT_S` / `MB_STALE_S` / `MB_MAX_ATTEMPTS` | `2` / `90` / `3` | as in cycle 2 |
| `MB_QUEUE_LIMIT` | `4` | legacy constant; changing it breaks parity |

`/healthz` and `/readyz` (`SELECT 1` plus `MB_CACHE_DIR` writable) work as in cycle 2.

### 2.3 Adapters (load-bearing)

```python
from streamscope.media_jobs import MediaJobs           # unmodified
from streamscope.monitor import MonitorManager
from streamscope import media

class Files:                     # duck-typed MonitorManager for resolve_media
    resolve_media = MonitorManager.resolve_media
    def __init__(self, roots): self.media_roots = [Path(r).resolve() for r in roots]

class DbJobs(Mapping):           # stands in for MediaJobs.jobs (key -> doc); a complete row adds result from <key>.json
    ...

class Jobs:                      # duck-typed MediaJobs for status/artifact
    status = MediaJobs.status; artifact = MediaJobs.artifact
    def __init__(self, cache_dir, store): self.root = Path(cache_dir) / "media-jobs"; self.jobs = DbJobs(store)

def media_key(task, params):     # VERBATIM copy of MediaJobs.request lines 26-38, "version": 2
def audio_key(file_path):        # VERBATIM copy of monitor.py:2306-2308
```

`test_identity_matches_legacy` checks the copies:
- Patch `streamscope.media_jobs.run_job` with a stub.
- Call the real `MediaJobs(tmp).request(task, params)` for align and for captions.
- Check that `media_key` with the version patched to 1 returns the same key.
- Do the same for `audio_key` against `MonitorManager.audio_levels`, with a duck-typed manager and `start=False`.

**Request flow, media** (`api.py`; one transaction under `pg_advisory_xact_lock(hashtext('media-batch:media'))`):
1. Validate exactly as `app.py:336-347`, using `Files.resolve_media`.
2. Compute `key = media_key(task, params)`. `params` includes `cache_dir`, and `stat` errors become 400.
3. If `root/<key>.json` exists, return the complete doc (no DB access).
4. If a row exists with status `queued` or `running`, return its doc.
5. If `count(*) WHERE task IN ('align','captions') AND status IN ('queued','running') >= 4`, raise `ValueError("Media analysis queue is full; wait for an existing job")`.
6. Upsert: `INSERT ... ON CONFLICT (key) DO UPDATE ... WHERE jobs.status IN ('failed','complete')`. A complete row whose file is gone is re-run. Write doc `{"key","task","status":"queued","progress":0}` and `params`.
7. Return `Jobs.status(key)` with 202.

**Request flow, audio** (lock `media-batch:audio:<key>`). Mirror `monitor.py:2310-2338` step by step:
1. A queued or running row returns its doc.
2. `force` unlinks `audio/<key>.json` (the API mounts the PVC read-write).
3. A cache hit returns `{"status":"complete","key","result"}`.
4. If `start` is false, return the row doc, or `{"status":"missing","key"}` if there is no row.
5. Otherwise, upsert as queued with doc `{"status":"running","progress":0.0,"key"}`.

There is no queue limit (legacy has none).

### 2.4 Worker (`python -m media_batch worker`, one Kubernetes Job per claimed row)

1. **Claim**, as cycle 2, filtered by class: `task IN ('align','captions')` or `task = 'audio'`. Set `status='running'`, `worker`, `heartbeat_at`. For media jobs, also set `doc.status='running'`. If no row is claimed, `exit 0`.
2. **Heartbeat thread**, every 2 s: write `doc.progress` from the `run_job` progress callback. If 0 rows are updated (the job was reaped), kill the descendants and exit.
3. **Run** (unchanged legacy calls):
   - media: `run_job(task, {**params, "output_dir": "/work/artifacts/<key>"}, progress, timeout=1800, isolate=True)` (`media_jobs.py:47-48`);
   - audio: `run_job("audio_levels", {"path": p}, progress, timeout=3600)` (`monitor.py:2341-2346`, not isolated, as legacy).
4. **Publish** (complete), in this order:
   1. Copy only the files named in `result["artifacts"]` to `cache/media-jobs/artifacts/.<key>.tmp/`, then `rename` to `artifacts/<key>/`. If a previous copy exists, replace it.
   2. Write `<key>.json` through tmp + `replace`, as `media_jobs.py:49-51`. Audio writes `audio/<key>.json` the same way; legacy writes it in place, and the difference is invisible.
   3. `UPDATE ... status='complete', doc = doc || {"status":"complete","progress":1} WHERE key AND worker=me`.

   The file comes before the DB row, so a reader never sees `complete` without a result.
5. **Failure:** `doc || {"status":"failed","error": str(exc)}`, which is the legacy `job.update(status="failed", error=str(exc))`.
6. **SIGTERM** (drain or pod delete):
   1. Re-queue the row (`status='queued'`, progress 0; media doc `queued`, audio doc stays `running`).
   2. SIGKILL all descendants with `psutil.Process().children(recursive=True)`. `run_job` does not expose the process; `psutil` is a baseline dependency, and signalling them needs the AppArmor fix.
   3. Exit 0.

   `terminationGracePeriodSeconds: 30`.
7. **Reaper**: in the API, every 30 s, the cycle 2 SQL. Stale for more than 90 s means re-queue; on the third attempt the job becomes `failed` with `the media worker stopped unexpectedly <n> times`. This is a new text (legacy loses in-memory jobs on restart, and the UI then shows `media job not found`).

`streamscope.worker` keeps `os.nice(15)`, and `media._low` keeps `ionice -c2 -n7 nice -n 10`.

## 3. Data (database `mediabatch`)

```sql
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs (
  key          text PRIMARY KEY CHECK (key ~ '^([a-f0-9]{64}|[a-f0-9]{40})$'),   -- sha256 media, sha1 audio
  task         text NOT NULL CHECK (task IN ('align','captions','audio')),
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  params       jsonb NOT NULL,          -- run_job params without output_dir
  doc          jsonb NOT NULL,          -- exactly the legacy job dict returned by the API
  created      timestamptz NOT NULL DEFAULT now(),
  worker       text, heartbeat_at timestamptz, attempts int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_task_status_created ON jobs (task, status, created);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
```

- **Results are files, not rows**, exactly as legacy. **Retention:** none, as legacy (rows are about 1 KB; the PVC is 20Gi with an alert at 80%).
- **Ownership:** media-batch alone owns database `mediabatch` and `/var/lib/media-batch`. It reads `legacy-core-data` read-only until cycle 5.

**DB provisioning (deployer):**
1. Copy `deploy/pq-service/db-init.sh` to `deploy/media-batch/db-init.sh` with `DB=mediabatch ROLE=mediabatch APP_SECRET=media-batch-db`. Make `APP_SECRET` an env variable instead of the hard-coded `pq-db`.
2. Add to `deploy/platform/cnpg/cluster.yaml` `spec.managed.roles`:
   ```yaml
   - name: mediabatch          # cycle 3; password Secret created by deploy/media-batch/db-init.sh
     ensure: present
     login: true
     passwordSecret:
       name: mediabatch-db-credentials
   ```
3. The script then creates the `Database` CR `mediabatch` and the Secret `media-batch-db` (key `uri`) in `streaminsight-ingest`.

## 4. Placement and resources (Helm chart `deploy/media-batch`, namespace `streaminsight-ingest`)

| Object | Spec |
|---|---|
| Deployment `media-batch-api` | 2 replicas, `maxUnavailable: 0, maxSurge: 1`, preStop sleep 5 s; requests `100m / 256Mi`, limit memory `1Gi`; PDB `minAvailable: 1`; **default AppArmor** (value `api.appArmorUnconfined: false`) |
| Service `media-batch-api` | ClusterIP 80 -> 8080 |
| ScaledJob `media-batch-worker` (`MB_CLASS=media`) | requests `cpu: "2"` (quoted, cycle 2 finding), `memory: 1Gi`; limit memory `4Gi`; **no CPU limit**; `activeDeadlineSeconds: 2400` (1800 s job timeout plus publish); `maxReplicaCount: 1` |
| ScaledJob `media-batch-audio` (`MB_CLASS=audio`) | requests `cpu: "1"`, `memory: 512Mi`; limit memory `2Gi`; `activeDeadlineSeconds: 3900`; `maxReplicaCount: 2` |
| Common ScaledJob settings | `backoffLimit: 0`, `podReplacementPolicy: Failed`, `restartPolicy: Never`, `ttlSecondsAfterFinished: 600`, `rollout.strategy: gradual`, `pollingInterval: 5`, `worker.appArmorUnconfined: true`. Trigger `postgresql`, query `SELECT count(*) FROM jobs WHERE status='queued' AND task IN (...)`, `targetQueryValue: "1"`, TriggerAuthentication `media-batch-db`. **`scalingStrategy.strategy: accurate`** (see below) |
| PVC `media-batch-data` | `nfs`, RWX, 20Gi, `/var/lib/media-batch` (API read-write, workers read-write) |
| Volume `legacy` | `legacy-core-data`, `readOnly: true`, `/var/lib/streamscope` (API and workers) |
| `emptyDir` | `/work` with `sizeLimit: 2Gi` (captions exports are capped at 256 MiB, plus bitmap PNG folders); `/tmp` with `sizeLimit: 1Gi` |
| securityContext | as cycle 2: uid 10001, drop ALL, no privilege escalation, read-only root filesystem |

**Why `accurate` and not cycle 2's `default`.** The query counts only `queued` rows, and running jobs are claimed rows, so the scaler's queue length excludes locked items:
- KEDA `default` creates `min(max, queue) - runningJobCount` Jobs. With `max: 2`, one running and one queued, that is `1 - 1 = 0`: the second audio job would wait for the first to finish.
- `accurate` subtracts pending, not running, Jobs and caps at `max - running`. KEDA recommends it for exactly the case where the queue length excludes locked messages ([KEDA ScaledJob spec](https://keda.sh/docs/2.18/reference/scaledjob-spec/)) [single source].
- With `max: 1`, both strategies behave the same.

**Resource sizing and coexistence with pq-worker:**
- The node has **88 allocatable CPUs and 64 GB**. On 2026-11-02, requests were 3.58 CPU / 6.2 GiB and actual use was 1.7 CPU / 4.7 GiB (`kubectl describe node`, `kubectl top node`).
- With everything active at once (pq-worker 6 + media worker 2 + 2 audio x 1 + 2 API x 0.1), requests come to **about 13.8 CPU (16%) and about 12 GiB**. All of these fit together. They also fit with the plan's single-node probe ceiling (235 x about 170 m, about 40 CPU): about 54 CPU in total.
- Bursts: align decodes with `DECODE_THREADS = 8` (`media.py:21-23`, from the node's 88 CPUs). Captions is mostly one Python core plus ccextractor. Audio runs one ffmpeg filter graph.
- There is no CPU limit. `nice 15` / `nice 10` / `ionice` keep the workers behind probes and legacy-core.
- Memory limits are estimates. Align runs `ffprobe -show_frames` JSON for a whole file through `capture_output`, and 2 x 18000 x 1296-byte fingerprints in float32. Captions keeps up to 8 MiB of PES per PID. **The tester records peak RSS per task (section 6.6)**, and the limits are adjusted before the cycle closes.

## 5. Gateway routing

One HTTPRoute `media-batch` in `streaminsight-ingest`, attached to Gateway `streaminsight` in `streaminsight-staging` (as cycle 2, no ReferenceGrant needed):

```yaml
rules:
  - matches:
      - path: { type: Exact,      value: /api/media/align }
      - path: { type: PathPrefix, value: /api/media/captions }   # POST .../captions and GET .../captions/{key}/{file}
      - path: { type: PathPrefix, value: /api/media/jobs }       # GET .../jobs/{key}
      - path: { type: Exact,      value: /api/audio }            # GET ?path= and POST; query strings do not affect path matching
    backendRefs: [{ name: media-batch-api, port: 80 }]
```

**Precedence.** Gateway API orders matches as follows: Exact before PathPrefix, then the longest prefix ([Gateway API HTTPRouteRule](https://gateway-api.sigs.k8s.io/reference/spec/#httprouterule)) [single source; behaviour already confirmed on Traefik in cycle 2]. So:
- these rules beat legacy-core's `PathPrefix /`;
- they do not overlap pq-service's `PathPrefix /api/pq` or web-ui's Exact static paths;
- PathPrefix matches whole path elements, so `/api/media/captionsX` stays with legacy.

**Rule for cycle 4:** nobody may claim `PathPrefix /api/media`. media-inspector routes `/api/media/{info,index,frame,metrics}` (Exact), `/api/media/proxy` (PathPrefix) and `/media/proxy` (PathPrefix), which are disjoint from these.

**Rollback** (as cycle 2): `--set route.enabled=false` (or delete the HTTPRoute). legacy-core's own `MediaJobs` never stopped. Jobs and caches are not shared, so a key obtained from one side returns `media job not found` on the other, which is accepted for staging.

## 6. Tester acceptance (`tests/cycle3/`, harness as `tests/cycle2/common.sh`)

Port-forward `svc/legacy-core` (L) and `svc/media-batch-api` (P). Compare responses with `jq -S` after deleting the volatile fields (`progress`, `result.generated`).

**6.0 Preconditions**
1. `sha256sum` of `ffmpeg`, `ffprobe`, `ccextractor` and `tesseract` is equal in the legacy-core and media-batch images.
2. `pip freeze` matches for numpy, srt and defusedxml.
3. The staging config's `media_dirs` (read with `python -c` and `json`, printing only that key) matches `MB_MEDIA_ROOTS`.
4. uid 10001 can read every file in `captures/` and `uploads/`.

**6.1 Test media** (written into `uploads/` through `kubectl exec deploy/legacy-core`, as in cycle 2):
- `si-cc.ts`: a CEA-608 + 708 transport built by the generator from `tests/test_accessibility.py:36-67` (copy it into `tests/cycle3/make_captions_ts.py`).
- `si-align-a.ts`: 20 s `testsrc2`/`mandelbrot` blend at 25 fps, libx264, with a stereo `sine` audio track.
- `si-align-b.ts`: `-ss 1` of A, re-encoded at the same rate. The expected offset is ±25 frames, `reliable: true`.
- Real content: two 60 s buffer captures of the same live staging input taken about 20 s apart (`POST $L/api/capture`). These give an overlapping align pair and a real audio file. Use a DVB-subtitled input if one exists, for the OCR path.

**6.2 Unit tests in the image** (one-shot test pod, not the API pod; cycle 2 finding):
- the baseline `test_accessibility.py` and the `test_features.py` audio tests pass unchanged;
- the service tests pass, including `test_identity_matches_legacy`.

**6.3 Endpoint and validation parity** (same status and same body on L and P):
- `POST align` with:
  - `{}`
  - `{"a":"/etc/passwd"}` (the gateway drops `etc/passwd` URLs, so use port-forward)
  - a missing file
  - `search_s` 0, 121, `"x"`
  - `as: "x"`
  - a body over 1 MiB
- `POST captions {}`
- `GET /api/media/jobs/xyz`
- `GET /api/media/jobs/<64 zeros>`
- `GET /api/media/captions/a/b/c`
- `GET /api/media/captions/<64 zeros>/x`
- `GET /api/audio`, and `GET /api/audio?path=<valid never-measured file>` (`{"status":"missing","key"}`; **the keys are equal**)
- `POST /api/nope-under-prefix` -> 404

**6.4 Results parity** (submit the same request to L and P, and poll until complete):
- **Alignment** (synthetic and real pair): `offset_frames`, `offset_seconds`, `reliable`, `reason`, `fps`, `a_frames`, `b_frames`, `similarity`, `separation`, `confirmations` and `overlap_frames` are **exactly equal**. The `a/b/as/bs` paths are equal.
- **Captions** (`si-cc.ts` and the real capture):
  - `result` is equal after removing `artifacts[].bytes` for `decoder-*.log` and `captions.zip`.
  - The artifact name sets are equal.
  - Every artifact downloaded through `GET /api/media/captions/{key}/{file}` is **byte-identical**, except `decoder-*.log` (ccextractor prints output paths and timings) and `captions.zip`. For the zip, compare member names and CRC-32 values, excluding the logs.
  - `report.json` is byte-identical.
  - `warnings == []` for `si-cc.ts`.
  - Range: `curl -r 0-9` returns 206 with 10 bytes on both sides.
- **Audio**: `result` is equal after removing `generated`. `key` is equal.

**6.5 Queue-full parity.** Workers stay running on both sides.
1. Send 5 align requests in one burst on the real pair, with `search_s` 30.1, 30.2, 30.3, 30.4, 30.5. Each `search_s` value gives a distinct key; use fresh values per run so there is no cache hit.
2. Requests 1-4 return 202. Request 5 returns 400 `{"error":"Media analysis queue is full; wait for an existing job"}` **on both L and P**.
3. Re-posting request 1 while it is active returns its doc, not the error.
4. Run the same check with the media ScaledJob paused (`autoscaling.keda.sh/paused: "true"`). This verifies the limit counts queued rows.

**6.6 Scaling 0 -> 1 -> 0:**
- While idle, both ScaledJobs show 0 Jobs.
- One align job: one `media-batch-worker` Job within 30 s, and 0 again within 60 s after it completes.
- Three captions jobs: never more than 1 Job at a time.
- Three audio POSTs on different files: 2 Jobs run concurrently (`accurate` strategy), and the third starts when one ends.
- An audio job running together with a captions job: both progress.
- Record peak CPU and memory per task with `kubectl top pod` every 2 s.

**6.7 Restart and failure** (as cycle 2 6.7):
- A SIGTERM'd worker re-queues the job, and the job then completes.
- A forced kill (relabel the worker first) is reaped within 120 s.
- Three crashes give `failed` with the reaper text.
- `rollout restart deploy/media-batch-api` during a job leaves the job intact.
- No new `apparmor="DENIED" operation="signal"` lines appear in the node's kernel log.
- An align job given a 1-second timeout through a unit test with a patched timeout must kill the whole process group.

**6.8 Gateway and UI:**
- `X-Served-By: media-batch` is present on all five paths.
- `/api/media/info` and `/api/pq/files` keep their current owners.
- In the browser Inspector:
  - alignment of two files shows the offset;
  - the Captions tab lists tracks and downloads `captions.zip`;
  - the Audio tab shows progress, then levels;
  - "Try again" (force) works.

**6.9 Rollback:** `route.enabled=false`, then the UI works against legacy; re-enable the route. `helm rollback` gives no 5xx at 5 rps on `GET /api/media/jobs/<key>`.

## 7. Risks

1. **Shared RWO `legacy-core-data`** pins the API and workers to the legacy-core node, as in cycle 2. This ends in cycle 5.
2. **Key depends on node CPU count.** `DECODE_THREADS` (`os.cpu_count()`) is part of the align identity. On a future node with a different core count, two API replicas would compute different keys for the same request: a cache miss, never a wrong result. This is single-node now, and fixing it needs a code change to `media.py`, so it is deferred.
3. **Two media runners.** legacy-core's `MediaJobs` still runs jobs posted to it directly (only the tester does this). That is at most 1 + 1 media jobs plus audio jobs, which is acceptable on 88 CPUs.
4. **Start latency** is 5-15 s (KEDA poll and pod start). The UI polls every 1 s and 1.5 s and shows `queued` or progress 0.
5. **Unbounded audio queue** (legacy parity). Many POSTs only queue: 2 run at a time.
6. **Memory limits are estimated**, and the tester measures them (6.6). An OOM kill shows up as reaper retries and then `failed`.

## 8. Not done in cycle 3

- `/v1/jobs` and NATS `si.v1.job.done`.
- Logical file IDs (cycle 5).
- Sharing the `index/` and `alignment/` caches with media-inspector (cycle 4 may mount `media-batch-data` read-only, or own the cache).
- Cache retention.
- NetworkPolicies.
- Multi-node.

## 9. Open questions

None blocking. Defaults chosen:
- 2 concurrent audio jobs (legacy is unbounded).
- Retry cap of 3.
- API on the default AppArmor profile.
- Dependency pins taken from the legacy-core image.
