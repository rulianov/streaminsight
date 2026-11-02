# Cycle 2: pq-service, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (working tree identical). Parent plan: `docs/migration-plan.md`, cycle 2.

## 0. Decisions at a glance

| Topic | Decision | Why (code evidence) |
|---|---|---|
| Code reuse | Install the **unmodified baseline `streamscope` package** (git archive `1eab3b9`) in the image, and add a new package `pq_service` with thin adapters that call `PqJobs` methods unbound | `PqJobs` methods only use plain attributes (`roots`, `cache_dir`, `probes`, `jobs`, `lock`, `_save`, `root`, `process`, `stopping`, `threads`), so duck-typed adapters reuse validation, errors, the run loop and kill logic verbatim |
| Workers | `pq-api` Deployment (2 replicas) + `pq-worker` **KEDA ScaledJob**: one Kubernetes Job per comparison, max 1 concurrent (legacy runs one at a time, `pq_jobs._loop`) | a 6-core job only reserves CPU while running; a ScaledJob never scales in a busy pod (a ScaledObject/HPA could) |
| Queue + state | **PostgreSQL** database `pq` on `si-pg`; the queue is the table (`FOR UPDATE SKIP LOCKED`); KEDA `postgresql` trigger | **deviation from plan 4.3** (NATS `JOBS_PQ`). Job rate is tiny (≤40 queued, minutes to hours each), and status, progress and cancel must live in the DB anyway. Dual-writing NATS + DB adds failure modes for no gain. NATS events for jobs come in a later cycle |
| Result files | `<id>.result.json` on an **NFS RWX PVC** `pq-service-results` | written once, read by the API; can be ~20 MB per 1 h job, too big for the 22 GB local-path budget (plan 6.4) |
| Media inputs | Mount legacy-core's PVC **`legacy-core-data` read-only at the same path** `/var/lib/streamscope` | the UI and API pass absolute paths (`/api/pq/probe?path=...`, job `reference.path`); identical mount paths give byte-identical `/api/pq/files` and keep legacy-core unmodified. RWO local-path allows several pods **on the same node** |
| Scratch | `emptyDir` `/work` in the worker | `pq.measure` creates FIFOs (`os.mkfifo`) and logs; never NFS |
| Namespace | `streaminsight-ingest` (PSA privileged) for API, worker and HTTPRoute | AppArmor Unconfined is needed (worker `os.killpg`; the API's `ffprobe` `subprocess.run(timeout=120)` kills on timeout), and the PVC `legacy-core-data` is namespace-scoped |

## 1. Scope: endpoints that move

All PQ routes in `app.py` (`do_GET` 278-290, `do_POST` 348-349, `do_DELETE` 452-453) move. Behaviour must be identical. JSON is compact (`separators=(",",":")`) with `Cache-Control: no-store`. Errors: any `KeyError/TypeError/ValueError/OSError/JSONDecodeError` returns **400** `{"error": "<str(exc)>"}`; unknown path returns **404** `{"error":"not found"}`; request bodies over 1 MiB return 400 `"request body too large"`. pq-service adds the response header `X-Served-By: pq-service` (used by the rollback test; ignored by the UI).

| Method + path | Legacy call | 200/202 response | Notable errors (400 text, verbatim from `pq_jobs.py`) |
|---|---|---|---|
| `GET /api/pq/files` | `PqJobs.files()` | `{"roots":[{"label","path"}...], "files":[{"path","name","size","mtime","root","relative"}...] (mtime desc, ≤3000), "models":{key:label}, "max_seconds":3600, "max_outputs":12}` | none |
| `GET /api/pq/probe?path=<abs>` | `PqJobs.probe()` (cached per path, size, mtime_ns) | `{"path","name","format","duration","streams":[{"index","codec","profile","width","height","sar","dar","pix_fmt","bit_depth","field_order","fps","color_*"}]}` | `choose a file`; `the file is outside the picture-quality, capture and upload folders`; `<name> is not a supported video file`; `cannot read <name>: ...` |
| `GET /api/pq/jobs` | `PqJobs.list()` | array of job docs, `created` desc (shape in section 3) | none |
| `GET /api/pq/jobs/{id}` | `PqJobs.get()` | job doc, plus `"result": {...}` when complete | `comparison not found` (id must match `[0-9]{10}-[0-9a-f]{8}`) |
| `GET /api/pq/jobs/{id}/csv` | `PqJobs.csv()` | `text/csv; charset=utf-8`, `Content-Disposition: attachment; filename*=UTF-8''vmaf-<out>-vs-<ref>.csv`; header from `CSV_COLUMNS` | `the comparison has no results yet` |
| `POST /api/pq/jobs` | `PqJobs.submit()` | **202**, array of created job docs (one per output) | `choose the reference`; `choose 1 to 12 outputs`; `unknown VMAF model`; `maximum duration must be 5 to 3600 seconds`; `manual offset must be a number of seconds`; `extended must be true or false`; `scan type must be one of: ...`; `<name> has no video stream[ #n]`; `too many comparisons are waiting; wait for some to finish` (more than 40 queued+running) |
| `DELETE /api/pq/jobs/{id}` | `PqJobs.delete()` (cancels and kills if running) | `{"deleted": id}` | `comparison not found` |

**Data read from legacy:** files only, under the four roots that `app.py:762-768` builds:
- `PQ references` = `/var/lib/streamscope/pq/references`
- `PQ outputs` = `/var/lib/streamscope/pq/outputs`
- `Captures` = `/var/lib/streamscope/captures`
- `Uploads` = `/var/lib/streamscope/uploads`

The order matters: it sets the `roots` order and de-duplication. The cache exclusion is `/var/lib/streamscope/cache`.

No SQLite table is touched: PQ never used `store.py`. Legacy PQ state lives in `cache/pq-jobs/*.meta.json` and `*.result.json`. It is **not imported** (staging-only test jobs; it stays visible again after a route rollback).

**Coupling and transport in cycle 2:** a shared read-only mount of `legacy-core-data`. There is no HTTP or NATS call to legacy-core. Users still drop files into `pq/references` and `pq/outputs` through legacy-core (in staging: `kubectl cp` or `kubectl exec deploy/legacy-core`). Cycle 5 (media-catalog on the NFS `si-media` volume) replaces this mount.

## 2. Service structure

```
services/pq-service/
  VERSION                     1.0.0
  CHANGELOG.md
  Dockerfile
  prepare-context.sh          git archive 1eab3b9 pyproject.toml src tests -> ctx/baseline/ ; copies pq_service + tests
  pyproject.toml              name=pq-service, deps: psycopg[binary]>=3.2,<4 (streamscope comes from ctx/baseline)
  src/pq_service/
    __main__.py               `python -m pq_service api|worker|migrate`
    config.py                 env parsing (section 2.2)
    store.py                  psycopg 3 pool; schema; all SQL (section 3)
    adapters.py               Catalog (API side) and RunAdapter (worker side) over PqJobs
    api.py                    ThreadingHTTPServer handler (mirrors app.py PQ branches); reaper thread
    worker.py                 claim -> heartbeat thread -> PqJobs._run(adapter, job) -> exit
  tests/                      unit tests (adapters, store against a temp schema), parity.sh, e2e.sh
deploy/pq-service/            Helm chart (section 4)
```

### 2.1 Image

```dockerfile
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/pq-service
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir ./baseline          # unmodified streamscope 0.14.0 (provides streamscope.worker, pq, pq_jobs, media)
COPY pyproject.toml ./ 
COPY src ./src
RUN pip install --no-cache-dir . && python -c "import streamscope.pq, pq_service"
RUN useradd -u 10001 -M -s /usr/sbin/nologin pq
USER 10001
EXPOSE 8080
ENTRYPOINT ["python", "-m", "pq_service"]
CMD ["api"]
```

Tag: `1.0.0-<gitsha7>`, built with `deploy/kaniko/build.sh pq-service build-context/pq-service <tag>`.

### 2.2 Configuration (env; the same image for both roles)

| Var | Value / default | Notes |
|---|---|---|
| `PQ_DB_URL` | from Secret `pq-db` key `uri` | `postgresql://pq:***@si-pg-rw.streaminsight-data.svc:5432/pq?sslmode=require` |
| `PQ_DB_SCHEMA` | `public` | tests use a throwaway schema |
| `PQ_ROOTS` | `[["PQ references","/var/lib/streamscope/pq/references"],["PQ outputs","/var/lib/streamscope/pq/outputs"],["Captures","/var/lib/streamscope/captures"],["Uploads","/var/lib/streamscope/uploads"]]` | ordered list, as legacy |
| `PQ_CACHE_EXCLUDE` | `/var/lib/streamscope/cache` | becomes `cache_dir` in the adapter |
| `PQ_RESULTS_DIR` | `/var/lib/pq-service/results` | NFS PVC |
| `PQ_WORK_DIR` | `/work` | worker emptyDir |
| `PQ_THREADS` | `6` | libvmaf `n_threads`. Inside a container `os.cpu_count()` = 88 (node), so the default formula `max(2,min(8,cpu//3))` would give 8; production (20 cores) used 6. Decoders use `media.DECODE_THREADS` = 8 here (5 in production); this affects speed only, not scores |
| `PQ_HTTP_PORT` | `8080` | |
| `PQ_HEARTBEAT_S` / `PQ_STALE_S` / `PQ_MAX_ATTEMPTS` | `2` / `90` / `3` | section 2.4 |
| `POD_NAME` | downward API | worker identity |

Health: `GET /healthz` returns 200 when the process is alive. `GET /readyz` returns 200 when `SELECT 1` succeeds and `PQ_RESULTS_DIR` is writable, else 503.

### 2.3 Adapters (load-bearing)

```python
from streamscope.pq_jobs import PqJobs, JOB_TIMEOUT_S   # unmodified baseline

class Catalog:                      # API side; one per process
    resolve = PqJobs.resolve; files = PqJobs.files; probe = PqJobs.probe
    _side = PqJobs._side; submit = PqJobs.submit; csv = PqJobs.csv
    def __init__(self, roots, cache_exclude, store, results_dir):
        self.roots = {label: Path(p).resolve() for label, p in roots}
        self.cache_dir = Path(cache_exclude).resolve()
        self.probes, self.lock, self.wake = {}, threading.Lock(), threading.Event()
        self.jobs, self.created, self.store, self.results = {}, [], store, Path(results_dir)
    def _save(self, job): self.created.append(dict(job))       # submit() calls this per created job
    def get(self, job_id): ...   # regex check as PqJobs._job -> ValueError("comparison not found"); doc from DB;
                                 # if status == "complete" and results/<id>.result.json exists: doc["result"] = json
```

**Submit flow** (`api.py`):
1. `catalog.jobs = store.active_statuses()`: a `{id: {"status": s}}` snapshot of queued and running jobs.
2. `catalog.created = []`, then `PqJobs.submit(catalog, data)`. This runs all validation and ffprobe calls and returns the job docs.
3. `store.insert_jobs(catalog.created)`. This runs in one transaction with `LOCK TABLE jobs IN SHARE ROW EXCLUSIVE MODE`, re-checks `active + len(created) > 40`, and on failure raises the same `ValueError("too many comparisons are waiting; wait for some to finish")`.
4. Return 202 with `created`.

`catalog.lock` is a per-call `threading.Lock()` (not shared across requests).

**Delete flow:**
1. Regex check.
2. `DELETE FROM jobs WHERE id=%s RETURNING status`. No row raises `ValueError("comparison not found")`.
3. Unlink `results/<id>.result.json`.
4. Return `{"deleted": id}`.

A running worker sees its row vanish at the next heartbeat and kills the process group (section 2.4). Externally this behaves exactly like the legacy `delete()` (the row disappears immediately and the processes die).

**csv:** `PqJobs.csv(catalog, id)` unchanged; it calls `catalog.get`.

```python
class RunAdapter:                   # worker side; one per Job pod
    _run = PqJobs._run; _kill = PqJobs._kill
    def __init__(self, job, work_root, threads, store, results_dir, worker_id):
        self.root = Path(work_root)                  # _run writes root/<id>.result.json and root/work/ (FIFOs)
        self.threads, self.lock = threads, threading.Lock()
        self.stopping, self.process = threading.Event(), None
        self.jobs = {job["id"]: job}                 # _run saves only if the id is still present
        ...
    def _save(self, job):
        if job["status"] == "complete":              # publish the file BEFORE the DB says complete
            src = self.root / f"{job['id']}.result.json"
            tmp = self.results / f".{job['id']}.tmp"; shutil.copyfile(src, tmp); os.replace(tmp, self.results / src.name)
        self.store.save_from_worker(job, self.worker_id)   # UPDATE ... WHERE id=%s AND worker=%s
```

`PqJobs._run` (unchanged) builds the exact legacy params. It starts `python -m streamscope.worker pq <params> <out>` with `start_new_session=True`, parses `PROGRESS x` lines into `job["progress"]`, enforces `JOB_TIMEOUT_S` (12 h) through `_kill` (`os.killpg(SIGKILL)`), and maps errors as follows:
- a nonzero exit means `failed` with the last `ERROR:` line;
- `cancel` set means the run counts as cancelled;
- `stopping` set means the job is re-queued with progress 0.

`streamscope.worker` applies `os.nice(15)`. `media._low` adds `ionice -c2 -n7 nice -n 10`. Both are kept.

### 2.4 Worker lifecycle (`python -m pq_service worker`)

1. **Claim**:
   ```sql
   UPDATE jobs SET status='running', worker=%(pod)s, heartbeat_at=now(),
          doc = doc || jsonb_build_object('status','running','started',extract(epoch from now()),'progress',0.0)
   WHERE id = (SELECT id FROM jobs WHERE status='queued' ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED)
   RETURNING doc;
   ```
   No row means `exit 0`.
2. **Heartbeat thread**, every `PQ_HEARTBEAT_S`:
   ```sql
   UPDATE jobs SET heartbeat_at=now(), doc=jsonb_set(doc,'{progress}',to_jsonb(%(p)s::float))
   WHERE id=%(id)s AND worker=%(pod)s
   ```
   0 rows means the job was deleted (or reaped). The thread then sets `job["cancel"]=True`, `adapter.jobs.pop(id)` and `adapter._kill()`. Cancel latency is at most 2 s plus kill time.
3. **SIGTERM** (pod deletion, node drain): `adapter.stopping.set(); adapter._kill()`. `_run` then re-queues and saves. Exit 0. Set `terminationGracePeriodSeconds: 30`.
4. Run `adapter._run(job)`, stop the heartbeat, and `exit 0`. A failed comparison is a *successful* pod: the failure lives in the DB.
5. **Reaper** (API, both replicas, every 30 s; idempotent). It handles pod crashes and OOM kills, which legacy covers with "running -> queued on restart" (`pq_jobs.py:120-128`):
   ```sql
   UPDATE jobs SET status='queued', worker=NULL, heartbeat_at=NULL, attempts=attempts+1,
          doc = doc || '{"status":"queued","progress":0.0}'
   WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s) AND attempts+1 < %(max)s;
   UPDATE jobs SET status='failed', doc = doc || jsonb_build_object('status','failed','finished',extract(epoch from now()),
          'error','the comparison worker stopped unexpectedly ' || (attempts+1) || ' times')
   WHERE status='running' AND heartbeat_at < now() - make_interval(secs => %(stale)s);
   ```
   The retry cap of 3 is a deliberate deviation from legacy, which retries without limit. It stops a crash-looping file from blocking the queue.

## 3. Data (database `pq`)

```sql
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs (
  id           text PRIMARY KEY CHECK (id ~ '^[0-9]{10}-[0-9a-f]{8}$'),
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  created      double precision NOT NULL,
  doc          jsonb NOT NULL,        -- exactly the legacy job dict; returned as-is by the API
  worker       text,
  heartbeat_at timestamptz,
  attempts     int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs (status, created);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
```

`doc` keys (legacy shape):
- always: `id, status, progress, created, reference{path,name,stream,scan}, output{...}, model, max_duration_s, manual_offset_s, extended`;
- once set: `started, finished, summary{vmaf,vmaf_harmonic,vmaf_min,vmaf_p5,vmaf_neg,psnr_y,ssim,ms_ssim,frames,offset_s,events,warnings,output_format}, error`.

`status` is written to both the column and the doc in every statement. Migrations run via `python -m pq_service migrate` as a Helm pre-install/pre-upgrade hook Job, expand-only (plan 4.4).

**Retention:** as legacy, there is none; jobs and results remain until the user deletes them. Sizes: about 1 KB per row, and result JSON about 100 B per scored picture (a 1 h 59.94p output is about 20 MB). The results PVC is 10Gi on `nfs`.

**DB provisioning (deployer, in `deploy/platform/cnpg/`):**
1. Create Secret `pq-db-credentials` (type basic-auth, user `pq`, random password, never in git) in `streaminsight-data`.
2. Add to `cluster.yaml`: `spec.managed.roles: [{name: pq, login: true, passwordSecret: {name: pq-db-credentials}}]`.
3. Create a `Database` CR: `{name: pq, owner: pq, cluster: {name: si-pg}}`.
4. Create Secret `pq-db` in `streaminsight-ingest` with key `uri`.

## 4. Placement, security, resources (Helm chart `deploy/pq-service`, namespace `streaminsight-ingest`)

| Object | Spec |
|---|---|
| Deployment `pq-api` | 2 replicas, RollingUpdate `maxUnavailable: 0, maxSurge: 1`; args `["api"]`; requests `200m / 256Mi`, limit memory `1Gi`; probes `/readyz` (readiness), `/healthz` (liveness); PDB `minAvailable: 1` |
| Service `pq-api` | ClusterIP, port 80 -> 8080 |
| ScaledJob `pq-worker` | `jobTargetRef`: `backoffLimit: 0`, `activeDeadlineSeconds: 43800` (12 h + 10 min), `ttlSecondsAfterFinished: 600`, `restartPolicy: Never`, args `["worker"]`; requests `cpu: 6, memory: 3Gi`, limit memory `5Gi` (README: 1.4 GB standard, 2.2 GB extended at 1080p; headroom for the 4K model), **no CPU limit** (decoders and libvmaf burst; nice 15 keeps them behind probes); `pollingInterval: 5`, `maxReplicaCount: 1` (value `concurrency`), `successfulJobsHistoryLimit: 3`, `failedJobsHistoryLimit: 5`; trigger `postgresql` with `query: SELECT count(*) FROM jobs WHERE status='queued'`, `targetQueryValue: "1"`, `authenticationRef` -> TriggerAuthentication `pq-db` (`connection` from Secret `pq-db`/`uri`) |
| PVC `pq-service-results` | `nfs`, RWX, 10Gi, mounted at `/var/lib/pq-service/results` by API and worker |
| Volume `legacy` | `persistentVolumeClaim: legacy-core-data`, `readOnly: true`, mounted at `/var/lib/streamscope` by API and worker. local-path's PV node affinity schedules the pods on the legacy-core node automatically |
| Volume `work` | worker `emptyDir: {sizeLimit: 5Gi}` at `/work`; both get `emptyDir` `/tmp` |
| securityContext (all) | `runAsUser/runAsGroup: 10001`, `runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `readOnlyRootFilesystem: true`, `appArmorProfile: {type: Unconfined}` when value `appArmorUnconfined: true` (default true for k3s, plan 10.5) |
| NetworkPolicy | **none in cycle 2** (the cluster has none; adding one default-deny for a single service would be inconsistent). Intended later: ingress to `pq-api` only from Traefik (kube-system); egress to `si-pg-rw.streaminsight-data:5432` and DNS |

Files written by legacy-core (root, umask 022) are world-readable, so uid 10001 can read them. The tester checks this (section 5.1). The fallback, if a file is unreadable, is `runAsUser: 0` with the same capability drop.

## 5. Gateway routing

The route lives in `streaminsight-ingest`, next to Service `pq-api`. It attaches to Gateway `streaminsight` in `streaminsight-staging`. That works because the Gateway's `allowedRoutes` selector accepts namespaces labelled `app.kubernetes.io/part-of=streaminsight`, which `streaminsight-ingest` has. The route and backend are in the same namespace, so **no ReferenceGrant** is needed.

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata: {name: pq-service, namespace: streaminsight-ingest, labels: {app.kubernetes.io/part-of: streaminsight}}
spec:
  parentRefs: [{name: streaminsight, namespace: streaminsight-staging}]
  rules:
    - matches: [{path: {type: PathPrefix, value: /api/pq}}]
      backendRefs: [{name: pq-api, port: 80}]
```

Precedence: `PathPrefix /api/pq` (length 7) beats legacy-core's `PathPrefix /` (length 1). The web-ui Exact routes are unaffected. `/api/pq` matches `/api/pq/...` by path element, not `/api/pqx`.

**Rollback** = `helm upgrade pq-service deploy/pq-service --reset-then-reuse-values --set route.enabled=false` (or `kubectl -n streaminsight-ingest delete httproute pq-service`). Traffic then returns to legacy-core, whose own PQ queue never stopped. Jobs created in pq-service are not visible in legacy after rollback, and the reverse also holds; this is accepted for staging.

## 6. Tester acceptance

Setup:
```bash
export KUBECONFIG=$HOME/.kube/k3s.yaml
NS=streaminsight-ingest; K="kubectl -n $NS"; GW=http://192.0.2.105
$K port-forward svc/legacy-core 18080:80 & $K port-forward svc/pq-api 18081:80 &
L=http://127.0.0.1:18080; P=http://127.0.0.1:18081
```

**6.1 Test media** (synthesised as in `tests/test_pq.py`, written into the staging data dir through legacy-core):
```bash
$K exec deploy/legacy-core -- sh -ec '
d=/var/lib/streamscope/pq; ff="ffmpeg -hide_banner -loglevel error -y"
$ff -f lavfi -i testsrc2=size=960x540:rate=60000/1001 -f lavfi -i mandelbrot=size=960x540:rate=60000/1001 -t 8 \
  -filter_complex "[0:v][1:v]blend=all_mode=average,tinterlace=mode=interleave_top,setfield=tff" \
  -c:v prores_ks -profile:v 1 -flags +ildct+ilme -field_order tt $d/references/si-test-master-540i.mov
$ff -ss 1 -i $d/references/si-test-master-540i.mov -vf bwdif=mode=send_frame,scale=480:270 -c:v libx264 -crf 24 \
  -r 30000/1001 -an $d/outputs/si-test-encode-270p.ts
$ff -i $d/references/si-test-master-540i.mov -c:v libx264 -crf 30 -an $d/outputs/si-test-encode-540i-crf30.ts'
```
Real content: create a 60 s buffer capture of a live staging input with `curl -X POST $L/api/capture -d '{"stream_id":"<id>"}'`, then encode an output from it with `ffmpeg -i <capture> -vf scale=1280:720 -c:v libx264 -b:v 3M`. Also verify uid 10001 can read every listed file: `$K exec deploy/pq-api -- python -c "..."` opens each path from `/api/pq/files`.

**6.2 Unit tests (in the image):**
- `$K exec deploy/pq-api -- python -m unittest discover -s /opt/pq-service/baseline/tests -p test_pq.py`: the baseline PQ tests (including MediaTests) pass unchanged.
- `python -m unittest discover -s /opt/pq-service/tests`: adapter and store tests against `PQ_DB_SCHEMA=test_<rand>`.

**6.3 Endpoint parity** (`services/pq-service/tests/parity.sh`; the jq filter drops volatile fields):
```bash
VOL='walk(if type=="object" then del(.id,.created,.started,.finished,.progress,.threads,.vmaf_filter) else . end)'
for q in /api/pq/files "/api/pq/probe?path=/var/lib/streamscope/pq/references/si-test-master-540i.mov" \
         "/api/pq/probe?path=/etc/passwd" /api/pq/probe /api/pq/jobs/123 /api/pq/jobs/0000000000-deadbeef /api/pq/nope; do
  diff <(curl -s -w '\n%{http_code}' "$L$q" | jq -S "$VOL" 2>/dev/null || true) \
       <(curl -s -w '\n%{http_code}' "$P$q" | jq -S "$VOL" 2>/dev/null || true) && echo "OK $q"; done
```
POST validation parity: send each invalid body to both services and require the same status and `error` text:
- `{}`
- `{"reference":{"path":REF}}` (no outputs)
- 13 outputs
- `"model":"x"`
- `"max_duration_s":4`
- `"manual_offset_s":"a"`
- `"extended":1`
- `"scan":"x"`
- `"stream":99`
- a body over 1 MiB

Queue cap: submit to fill 40 active jobs (`max_duration_s: 5`, 12 outputs per POST), then require the 41st to return 400 `too many comparisons are waiting; wait for some to finish`. Delete all afterwards.

**6.4 End to end, results parity.** Submit the same comparison to both services:
```bash
B='{"reference":{"path":"/var/lib/streamscope/pq/references/si-test-master-540i.mov"},
    "outputs":[{"path":"/var/lib/streamscope/pq/outputs/si-test-encode-270p.ts"},
               {"path":"/var/lib/streamscope/pq/outputs/si-test-encode-540i-crf30.ts"}],"model":"hd","extended":true}'
curl -s -XPOST $L/api/pq/jobs -d "$B"; curl -s -XPOST $P/api/pq/jobs -d "$B"   # poll GET /api/pq/jobs until complete
```
Repeat with the real capture pair and `"extended": false`.

Pass criteria per job pair:
- `alignment.{offset_s, ref_step, dis_step, phase, events}` exactly equal.
- `compare.{width, height, pix_fmt, bit_depth, rate, frames, extended}` exactly equal.
- Summary means: |Δ| ≤ 0.01 for `vmaf*` and `psnr_*`; |Δ| ≤ 0.0001 for `ssim` and `ms_ssim`.
- Per-frame arrays have equal length, with max |Δ vmaf| ≤ 0.05. The same FFmpeg build is used, so equality is expected; the tolerance only covers thread-count differences.
- CSV bytes identical apart from these tolerances; the header equals the renamed `CSV_COLUMNS`.
- The 270p case meets the `test_pq.py` expectations: offset 1.0 ± 0.04 s, steps (2, 1), no events.

**6.5 Scaling and concurrency:**
- `kubectl -n $NS get scaledjob,jobs -w` shows 0 Jobs while idle.
- Submitting 3 outputs gives exactly one Job running at a time (`maxReplicaCount: 1`). The first goes from queued to running within 30 s, and Jobs return to 0 within 60 s after the last completes.
- While running, `$K top pod -l job-name` shows about 6 or more cores.

**6.6 Cancel (exercises the AppArmor fix):**
1. Submit the capture pair with `extended: true`.
2. When `progress > 0.5`, run `curl -XDELETE $P/api/pq/jobs/<id>`. It must return `{"deleted":...}` immediately.
3. Within 10 s, `$K exec <worker pod> -- pgrep -f 'ffmpeg|streamscope.worker'` returns nothing (or the pod has completed).
4. The row and the `results/<id>.result.json` file are gone.
5. No new `apparmor="DENIED" operation="signal"` lines appear in `ssh rulianov@192.0.2.105 sudo journalctl -k --since -5min`.
6. Deleting a *queued* job removes it and it never runs.

**6.7 Restart and failure:**
- (a) `kubectl delete pod <worker>` (SIGTERM) mid-job: within 15 s the job is `queued`, progress 0. A new Job runs it to `complete`.
- (b) `kubectl delete pod <worker> --grace-period=0 --force` (crash): the reaper re-queues within `PQ_STALE_S + 30 s` with `attempts=1`, and the job then completes.
- (c) `kubectl rollout restart deploy/pq-api` during a run: the job list is unchanged, progress keeps advancing, and the job completes.
- (d) Three forced crashes of the same job end in `failed` with error `the comparison worker stopped unexpectedly 3 times`.

**6.8 Through the gateway and UI:**
- `curl -sI $GW/api/pq/files | grep -i x-served-by` returns `pq-service`.
- `curl -sI $GW/api/status` has no such header (still legacy).
- In the browser at `$GW`, the Picture quality tab lists files, submits, shows progress, opens View (graph), downloads CSV and deletes.

**6.9 Rollback:**
- Disable the route (section 5). `$GW/api/pq/files` then lacks `X-Served-By` and the UI tab works against legacy. Re-enable the route.
- Run `helm rollback pq-service <prev>` after a dummy upgrade (`--set podAnnotations.x=y`). `pq-api` stays available, with no 5xx at 5 rps on `/api/pq/jobs` during the rollout.

## 7. Risks

1. **Shared RWO mount of `legacy-core-data`** works only while API, worker and legacy-core share one node, which is true on the current single node. A second node needs cycle 5's NFS media volume first. The mount is read-only, so legacy data is never written.
2. **Two PQ runners.** legacy-core's own `PqJobs` loop still runs. Jobs posted straight to the legacy Service (only the tester does this) can run at the same time as pq-service jobs: about 13 cores total, acceptable on 88 cores.
3. **CPU above request.** Decoders use 8 threads each (container `os.cpu_count()` = 88), so actual use can exceed the 6-core request. There is no CPU limit, and nice 15 plus ionice keep live inputs first. The tester records peak cores in 6.5.
4. **Job start latency** is about 5-15 s (KEDA poll plus pod start), against immediate start in legacy. This is invisible beyond the "queued" state in the UI.
5. **KEDA depends on the DB.** If si-pg is down, nothing scales and jobs wait; no data is lost.
6. **Absolute-path contract.** It is kept on purpose for UI parity. It is removed in cycle 5 (plan 7.3).

## 8. Not done in cycle 2

- `/v1/pq/*` API.
- NATS events (`si.v1.job.done`).
- Logical file IDs.
- Importing legacy staging PQ jobs.
- NetworkPolicies.
- Retention or auto-cleanup of results.
- Concurrency above 1 (value `concurrency`, tested only at 1).
- Multi-node.
- Thread tuning for decoders.
- Separate "cancel without delete" (legacy has none).

## 9. Questions for the user

None blocking. Defaults chosen:
- Concurrency 1, the legacy behaviour, raisable by Helm value.
- No import of legacy staging PQ jobs.
- Retry cap of 3 on worker crashes.
