# Cycle 6: ts-analysis, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (unmodified `streamscope` package). Parent plan: `docs/migration-plan.md`, cycle 6. Pattern reused: `docs/design/cycle3-media-batch.md` and `docs/design/cycle4-media-inspector.md`: same image recipe, `constraints.txt`, PostgreSQL queue with a KEDA ScaledJob, chart layout, reaper, and tester harness. This document covers only what differs from them.

Inputs checked for this design (2026-11-03, all read-only):
- `src/streamscope`: `app.py` 120-235, 380-430, 455-500, 560-600 and 648-685; `monitor.py` 2215-2221, 2280-2300 and 2347-2369; `worker.py`; `store.py` 59-62, 94-97, 354-430, 444-480, 603-614 and 700-721; `analyzer.py` 241-245, 520-535, 650-700 and 1741-1847; `psi_export.py`; `static/app.js` 2415-2600, 3000-3040, 3725-3740 and 5236-5260.
- Cluster: HTTPRoutes, Services, ScaledJobs, CNPG roles and Databases, and node allocation.
- Staging gateway: `GET /api/analyses`, `/api/analysis/17`, `/api/files`, `/api/scte35/facets` and `/api/status`.
- Production (192.0.2.159) was not touched.

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| Code reuse | Install the unmodified baseline and add the package `ts_analysis`. The handler **subclasses `streamscope.app.ApiHandler`** and reuses these unchanged: `_psi_export`, `_send`, `_json`, `_request_json`, `_query`, `_media`, `MonitorManager.resolve_media` (duck-typed `Files`), `worker.run_job` and `psi_export.*`. The branches for the routed paths are copied verbatim. | `_psi_export` needs only `self.manager.store.analysis(id)` (`app.py:560-596`). The worker must use `run_job("analyze", ...)` and must not call `analyze_file` in-process. The child process's `json.dumps(result, default=str)` followed by `json.loads` (`worker.py:23-56,110`) changes the report: int dict keys become strings and non-JSON values become `str`. Calling in-process would change the report. |
| Where `analyses` lives | PostgreSQL database **`analysis`** (role `analysis`, Secret `ts-analysis-db`) on `si-pg`. It holds one table `analyses` (also the queue) and one table `outbox`. | Plan 6.1 names the database `analysis`. The pattern is the same as `mediabatch`. |
| Results storage | The report is stored as **`text`, exactly the string `json.dumps(result)` that legacy stores** (`store.py:369`). It is not `jsonb`. | `jsonb` reorders object keys. The UI iterates report objects (pids, sections, graphs), so key order is visible in the UI. With `text`, `json.loads` + `_json` produces the legacy bytes. Reports are small: 260 KB for a 60 s, 150 MB capture (staging analysis #17, measured). Graphs are decimated to 1,200 points and sections are capped at 200 per PID (`analyzer.py:26,783`). |
| Two writers, one UI list | **Merge at the service, with a disjoint ID space.** ts-analysis owns every analysis URL. Its IDs start at **1,000,000** (`TA_ID_BASE`). Legacy-core keeps writing its own auto-analyses (`POST /api/capture`, `/api/upload`, recordings) to its SQLite. ts-analysis merges legacy rows into `GET /api/analyses` and forwards detail, PSI and delete requests for IDs below the base to legacy-core. | A split by route alone cannot work. `POST /api/capture` and `/api/upload` return a legacy `analysis_id` (`app.py:398-403,682`). The UI then opens `/api/analysis/<id>` (`app.js:2536-2540`) and lists everything from one call, `/api/analyses?limit=200` (`app.js:2525`). Gateway API cannot route by numeric ID range. A RegularExpression path match is implementation-specific, so it is not portable. Legacy IDs are `INTEGER PRIMARY KEY` rowids (max+1): staging is at 17 and production at 29, far below 1,000,000. |
| `DELETE /api/database` | **Interim owner: ts-analysis**, on a separate HTTPRoute `ts-analysis-db` (Exact). `scope=analysis` with an ID at or above the base is handled locally. Everything else is forwarded to legacy-core, and own rows are added for `scope=all`. Health-service takes the route in cycle 15 (Appendix A). | Without this, the UI's clean-database dialog lists service analyses (`app.js:2420-2430`) but legacy answers `analysis record does not exist`, and "clean all" leaves service rows behind. A separate route can be switched off on its own. |
| Queue + workers | Status lives in the `analyses` row (internal `queued/running/complete/failed`). Claims use `FOR UPDATE SKIP LOCKED`. **KEDA ScaledJob `ts-analysis-worker`** (`postgresql` trigger, `accurate`, `maxReplicaCount: 4`) runs one Kubernetes Job per claimed row. This replaces the plan's NATS `JOBS_ANALYSIS`. | Same reasoning as cycles 2-4: a low rate, and the status must be queryable by the list. |
| Status vocabulary | The UI sees only `running`, `complete` and `failed`. A `queued` row is shown as `running` with `"progress": 0.0`. | Legacy starts a thread at once (`monitor.py:2366`), so it never exposes `queued`. The UI shows a progress bar only for `running` (`app.js:2510-2513`). This matches cycle 3 audio and cycle 4 proxies. |
| Limits | **No queue limit and no "queue full" error** (legacy has none). The concurrency cap is 4 running jobs (legacy: unbounded threads, each with one child process). | `analyze_async` has no semaphore and `run_job` gets no timeout (`monitor.py:2347-2369`). |
| Pod kill | SIGTERM re-queues the row (attempts unchanged). A crash (no heartbeat for 90 s) is re-queued by the reaper. After 3 attempts the row becomes `failed` with **`Service restarted before analysis completed`**, the legacy text of `store.py:96`. | Acceptance: no row stays `running` after a pod kill. The legacy wording is reused because it is the legacy outcome for the same event. |
| File SCTE-35 | The worker writes the report and one outbox row per `result["scte35"]` event **in the same transaction**. An outbox publisher in the API pods sends them to JetStream subject **`si.v1.scte35.event`**, with `source_id = file:<name>` in the envelope and header `Nats-Msg-Id` for deduplication. A new stream `EVENTS` is needed (section 5). Nothing consumes it until cycle 8. | Legacy stores events, then the report (`monitor.py:2359-2361`). The outbox keeps that "both or neither". Deduplication by `Nats-Msg-Id` within the stream's duplicate window ([NATS headers](https://docs.nats.io/reference/jetstream/api/headers), [JetStream model deep dive](https://docs.nats.io/jetstream/model_deep_dive)). File names contain dots, so the source cannot be a subject token. |
| Inputs | `legacy-core-data` is mounted **read-only at `/var/lib/streamscope`** on the API and workers, with roots `captures` and `uploads` (as media-batch). | `resolve_media` at submit (`monitor.py:2348`). Identical paths give an identical `result.path`. |
| Namespace, AppArmor | `streaminsight-ingest` for the API, the worker and the HTTPRoutes. **Worker `Unconfined`; API default profile.** | The worker signals its `run_job` child on SIGTERM (psutil). The API starts no child process: `tstabcomp` is absent from both images, see section 1.3. The API needs the namespace-scoped `legacy-core-data` PVC. |
| No NFS PVC | ts-analysis owns no volume. Reports live in PostgreSQL and scratch in `emptyDir` `/tmp`. | So the NFS permission init container of cycle 4 is not needed. |

## 1. Scope: endpoints that move

Behaviour matches `app.py`, as in cycle 3 section 1:
- Compact JSON with `Cache-Control: no-store`.
- GET catches `KeyError/ValueError/OSError/JSONDecodeError/StopIteration` and returns 400 `{"error": str(exc)}`.
- POST and DELETE catch `KeyError/TypeError/ValueError/OSError`.
- A body over 1 MiB returns `request body too large`.
- An unknown POST or DELETE inside the routed paths returns 404 `{"error":"not found"}`.
- A GET that legacy sends to `_static` (`GET /api/analyze`, `GET /api/analysis`, `GET /api/database`) returns `send_error(404)`.
- `HEAD` behaves as `GET`.
- Every response carries `X-Served-By: ts-analysis`. Forwarded responses also carry `X-SI-Upstream: legacy-core`.

| Method + path | Legacy code | Service behaviour | Errors (verbatim) |
|---|---|---|---|
| `POST /api/analyze` `{path}` | `app.py:424-431`, `analyze_async` | `resolve_media(path)`. Insert the row (`queued`, `ts = time.time()`, path = resolved string). **202** `{"analysis_id": <id>}`. | `'path'` (KeyError); `path is outside the configured media directories`; `file does not exist` |
| `GET /api/analyses?limit=&since=&stream_id=` | `app.py:210-226`, `store.rows` (`store.py:444-480`) | Copy of the handler. Parse `since` with `float` first, then `limit = min(int(...), 5000)`. `stream_id` is ignored, as in legacy. Then **merge** (1.1). | `could not convert string to float: 'x'`; `invalid literal for int() with base 10: 'x'` |
| `GET /api/analysis/{id}` | `app.py:231-233`, `store.analysis` | `id = int(path.rsplit("/",1)[-1])`, same parse. If `id >= TA_ID_BASE`: local row as `{"id","ts","path","status","result","error","capture"}`, or 404 `{"error":"not found"}`. Otherwise forward to legacy (1.2). | `invalid literal for int() with base 10: ''` etc. |
| `GET /api/analysis/{id}/psi.xml[?mode=generic&pid=&table_id=&index=]`, `.../psi.bin[?...]` | `_psi_export` (`app.py:560-596`) | Local ID: the **unbound `ApiHandler._psi_export`** with `self.manager.store` = the service store adapter. Legacy ID: forward. | `no PSI/SI sections stored for this analysis; re-analyze the file` (this is also the answer for an unknown local ID, because legacy's `item` is `None`); `section index out of range`; `no sections match the filter`; `int(x, 0)` errors |
| `DELETE /api/database` `{confirmation, scope, analysis_id?, stream_id?, reset_counters?}` | `app.py:464-486`, `store.clean_database` | Same validation, in the same order (1.4). | `type DELETE to confirm database cleanup`; `scope must be all, analysis or stream`; `select an input`; `select a valid analysis record`; `analysis record does not exist`; `wait for this analysis to finish before deleting it`; `wait for running analyses to finish before clearing the database` |

A legacy row for a running analysis has `progress` only while it is running (`app.py:222-225`). The detail view never has `progress`. The service keeps both rules.

### 1.1 List merge

1. Own rows: `SELECT id, ts, path, status, error, progress FROM analyses [WHERE ts >= since if since] ORDER BY ts DESC, id DESC LIMIT n`.
   - `if since:` is falsy-tested as in legacy, so `since=0` means no filter.
   - `limit < 0` means no limit. SQLite treats `LIMIT -1` as unbounded, but PostgreSQL rejects it, so pass `NULL`.
   - `limit = 0` returns `[]`.
   - Shape: `{"id","ts","path","status","error","capture"}`, then `"progress"` (status `running`; a queued row has `0.0`). Keys are in exactly this order.
2. Legacy rows: `GET http://legacy-core.streaminsight-ingest.svc.cluster.local/api/analyses?<original query string>`. Timeouts: connect 1 s, read 5 s. Rows are used as returned, including `capture` and `progress`.
3. Merge: sort by `ts` descending (stable; ties put the higher `id` first), then truncate to the parsed limit. Each side already returns its own top N, so the merged top N is exact.
4. `capture` for own rows comes from the owner of `/api/files` (legacy-core now, media-catalog after cycle 5). The service calls it through the gateway's in-cluster Service (`TA_FILES_URL`, default `http://traefik.kube-system.svc.cluster.local/api/files`) and builds `meta` keyed by `path` (`monitor.py:2247`). The result is cached for 10 s per replica. This is the same value as legacy's `capture_meta().get(path)` for any file that still exists. Legacy deletes the meta row together with the file (`monitor.py:2297`). On error, `capture` is `null`.
5. Degraded modes (new; legacy has a single store):
   - legacy-core unreachable: own rows only, plus header `X-SI-Partial: legacy-core`;
   - database unreachable: legacy rows only, plus `X-SI-Partial: ts-analysis`;
   - both unreachable: 503 `{"error":"database unavailable"}`.

**Parity property:** before any service analysis exists, `P /api/analyses` equals `L /api/analyses` byte for byte, for every query.

### 1.2 Forwarding to legacy-core

- Scope: IDs below `TA_ID_BASE` on `/api/analysis/*` (detail, `psi.xml`, `psi.bin`) and the non-local cases of `DELETE /api/database`.
- What is sent: the same method, path and query, with the body for DELETE. Read timeout 70 s, because PSI decode and the legacy VACUUM in `clean_database` can be slow.
- What is relayed: the status, `Content-Type`, `Content-Length`, `Cache-Control`, `Content-Disposition` and the body.
- Connection failure: 502 `{"error":"legacy-core unavailable"}`.
- After cycle 16 (legacy retired), forwarding is switched off (`TA_LEGACY_URL=""`). IDs below the base then answer 404 `not found` (history is not migrated, plan 6.2).

### 1.3 PSI export

- The code runs in the API, synchronously, exactly as in legacy. The filename stem comes from `item["path"]`, which is equal on both sides.
- `to_decoded_xml` uses TSDuck `tstabcomp` if it is on `PATH` (`psi_export.py:96-110`). Neither `si-media-base` nor legacy-core installs TSDuck (grep of `services/`), so both fall back to the generic XML and stay byte-equal.
- **[unverified]** The production host may have TSDuck. Production was not inspected in this cycle. That is a staging-versus-production difference, not a service difference, and it is out of scope here.
- If TSDuck is ever added to the base image, the API needs `Unconfined`, because `subprocess.run(timeout=60)` kills its child on timeout.

### 1.4 `DELETE /api/database` (interim fan-out)

The validation is copied verbatim (`app.py:464-486`). Then:

| Scope | Action |
|---|---|
| `stream` | Forward unchanged (no analyses are involved). |
| `analysis`, ID below the base | Forward unchanged. |
| `analysis`, ID at or above the base | Locally, in one transaction: missing row → `analysis record does not exist`; status `queued` or `running` → `wait for this analysis to finish before deleting it`; otherwise delete and return `{"deleted":{"analyses":1}}`. Legacy's VACUUM warning does not apply to PostgreSQL. |
| `all` | 1. If own rows are `queued` or `running`, return `wait for running analyses to finish before clearing the database` without forwarding. 2. Forward. 3. If legacy returns 200, `DELETE FROM analyses` (also clearing `outbox`) and add the count to `deleted.analyses`. Keep legacy's `warning`. If legacy returns non-200, relay it unchanged and delete nothing. |

**Race:** an analysis submitted between step 1 and step 3 is deleted. Legacy prevents this with one lock. Here the window is milliseconds and the effect is staging only, so this is accepted.

## 2. Service structure

```
services/ts-analysis/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh (as media-batch), pyproject.toml
  constraints.txt            copy of services/media-batch/constraints.txt + nats-py==2.16.0
  src/ts_analysis/
    __main__.py              python -m ts_analysis api | worker | migrate
    config.py store.py adapters.py api.py legacy.py worker.py outbox.py log.py
  api/openapi.yaml           legacy paths + the /v1 subset (section 2.5)
  api/events/scte35.event.schema.json, analysis.done.schema.json
  tests/
deploy/ts-analysis/          Helm chart + db-init.sh (copy of media-batch's: DB=analysis ROLE=analysis APP_SECRET=ts-analysis-db;
                             make the role "comment" a variable, it is hard-coded "media-batch")
tests/cycle6/                tester scripts (section 7)
```

### 2.1 Image

- Same recipe as media-batch 1.0.1: `FROM si-media-base@sha256:653a128d...` (ffprobe must be the same binary, because `analyze_file` embeds `ffprobe_info` output in the report, `analyzer.py:1757-1767,1815`).
- `pip install -c constraints.txt ./baseline` (git archive `1eab3b9`). uid 10001. `readOnlyRootFilesystem`. Tag `1.0.0-<sha7>`.
- New dependency: `nats-py==2.16.0` (released 2026-09-16, `requires_python >=3.7`; [PyPI](https://pypi.org/project/nats-py/)) [single source]. psycopg is pinned as in cycle 3.

### 2.2 Configuration (env; one image)

| Var | Default | Notes |
|---|---|---|
| `TA_DB_URL` | Secret `ts-analysis-db`/`uri` | API and worker |
| `TA_MEDIA_ROOTS` | `["/var/lib/streamscope/captures","/var/lib/streamscope/uploads"]` | as cycle 3 (append the staging `media_dirs` if it is not empty); switches to the cycle 5 roots by values only |
| `TA_ID_BASE` | `1000000` | first service ID. **Never lower it after go-live** |
| `TA_LEGACY_URL` | `http://legacy-core.streaminsight-ingest.svc.cluster.local` | empty = no merge or forwarding (cycle 16) |
| `TA_FILES_URL` | `http://traefik.kube-system.svc.cluster.local/api/files` | capture meta; owner-agnostic through the gateway |
| `TA_NATS_URL` | `nats://nats.streaminsight-data.svc:4222` | outbox publisher (API only) |
| `TA_HEARTBEAT_S` / `TA_STALE_S` / `TA_MAX_ATTEMPTS` / `TA_REAP_S` | `2` / `90` / `3` / `30` | as cycle 3 |
| `TA_RETENTION_DAYS` | `30` | the staging config's `retention_days` (read from `/api/status`: 30) |
| `TA_VERSION` | from `VERSION` | `producer` field in events |

`/healthz` checks that the process is alive. `/readyz` checks `SELECT 1`. NATS and legacy-core are **not** readiness conditions, because the UI must keep working without them.

### 2.3 Adapters (load-bearing)

```python
from streamscope.app import ApiHandler                     # unmodified
from streamscope.monitor import MonitorManager
from streamscope.worker import run_job

class Files:                      # duck-typed manager for _media/resolve_media/log_message
    resolve_media = MonitorManager.resolve_media
    def __init__(self, roots, store): self.media_roots = [...resolved]; self.store = store; self.settings = {"access_log": False}

class StoreAdapter:               # what _psi_export touches: analysis(id) -> legacy-shaped dict or None
    def analysis(self, analysis_id): ...  # {"id","ts","path","status","result": json.loads(text) or None,"error","capture"}

class Handler(ApiHandler):        # do_GET/do_POST/do_DELETE: verbatim branches for the routed paths (section 1), else legacy 404 behaviour
```

Tests that pin the copies:
- `test_handlers_match_legacy` runs the **baseline `ApiHandler`** with a real baseline `Store` on a temporary SQLite and a stub manager, and the service handler with the memory store. It sends the same request matrix (every error row in section 1, limit/since edge cases, PSI filters) and asserts equal status and body. The legacy-forward paths are stubbed.
- `test_report_bytes`: for a generated TS, `json.dumps(json.loads(text), separators=(",",":"), default=str)` from the service store equals the legacy `_json(store.analysis(id))` body (keys in order).

### 2.4 Worker (`python -m ts_analysis worker`, one Kubernetes Job per claimed row)

1. **Claim**: `UPDATE analyses SET status='running', worker=$pod, heartbeat_at=now(), attempts=attempts+1 WHERE id = (SELECT id FROM analyses WHERE status='queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id, path`. If no row is claimed, `exit 0`.
2. **Heartbeat** thread every 2 s: `UPDATE analyses SET heartbeat_at=now(), progress=$p WHERE id AND worker=$pod AND status='running'`. If 0 rows are updated (reaped or deleted), kill the descendants and exit 0 without writing anything.
3. **Run**, unchanged legacy call: `run_job("analyze", {"path": path}, progress_cb)`, with no timeout and no isolation (`monitor.py:2358`). `worker.py` keeps `os.nice(15)`. The path is not resolved again: legacy does not either, and a vanished file fails with the child's own error text.
4. **Success**, in one transaction, guarded by `WHERE id AND worker=$pod`:
   - `status='complete', result=json.dumps(result) if result else NULL, error=NULL, progress=NULL, finished_at=now()`;
   - one outbox row per `result["scte35"][i]` plus one `analysis.done` row (section 5).
5. **Failure** (`run_job` raises): `status='failed', result=NULL, error=str(exc)` (the legacy `finish_analysis(id, None, str(exc))`) and an `analysis.done` outbox row with status `failed`.
6. **SIGTERM**: re-queue (`status='queued', progress=0, worker=NULL, attempts=attempts-1`), SIGKILL descendants (psutil, as cycle 3), exit 0. `terminationGracePeriodSeconds: 30`.
7. **Reaper** (API, every 30 s, under `pg_try_advisory_lock(hashtext('ts-analysis:reaper'))`):
   - rows `running` with `heartbeat_at < now() - 90 s`: if `attempts < 3`, re-queue them; otherwise set `failed` with `error='Service restarted before analysis completed'`;
   - once an hour: `DELETE FROM analyses WHERE ts < extract(epoch from now()) - retention_days*86400 AND status IN ('complete','failed')` (the legacy `prune`, which legacy only runs at shutdown, `app.py:795`).

### 2.5 `/v1` subset (needed by later cycles; additive)

- `GET /v1/analyses?status=queued|running&path=<abs>` returns `[{id, path, status}]`. Media-catalog (cycle 5 or later) uses it to refuse deleting a file under analysis, which is the rule at `monitor.py:2289-2294`.
- `GET /v1/analyses/stats` returns `{"running": <queued+running>}`. Health-service (cycle 15) adds this to `running_analyses`.
- `POST /v1/analyses {path}` returns `{"id"}`: the same as `/api/analyze`, for service callers.

## 3. Data (database `analysis`)

```sql
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS analyses (
  id           bigint GENERATED BY DEFAULT AS IDENTITY (START WITH 1000000) PRIMARY KEY,
  ts           double precision NOT NULL,           -- time.time() at submit, as legacy (float in JSON)
  path         text NOT NULL,                       -- resolved absolute path, as legacy
  status       text NOT NULL CHECK (status IN ('queued','running','complete','failed')),
  result       text,                                -- exactly json.dumps(result) (legacy text); NOT jsonb
  error        text,
  progress     double precision,
  worker       text, heartbeat_at timestamptz, attempts int NOT NULL DEFAULT 0,
  created      timestamptz NOT NULL DEFAULT now(), finished_at timestamptz
);
CREATE INDEX IF NOT EXISTS analyses_ts ON analyses (ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS analyses_status ON analyses (status) WHERE status IN ('queued','running');
CREATE INDEX IF NOT EXISTS analyses_path_active ON analyses (path) WHERE status IN ('queued','running');
CREATE TABLE IF NOT EXISTS outbox (
  id bigserial PRIMARY KEY, subject text NOT NULL, msg_id text NOT NULL UNIQUE,
  payload text NOT NULL, created timestamptz NOT NULL DEFAULT now(), attempts int NOT NULL DEFAULT 0
);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
```

- Exposed status: `CASE status WHEN 'queued' THEN 'running' ELSE status END`; a queued row's progress is `0.0`.
- `TA_ID_BASE` is applied by `migrate`: `ALTER TABLE analyses ALTER COLUMN id RESTART WITH <base>` only when the table is empty. A unit test checks that the first ID is at least the base.
- Size: about 0.3-1 MB per report, and the staging rate is a few per day. At legacy-like volumes (29 rows in production) this is well under the 1 GB that plan 6.4 allows for the small databases. TOAST compresses `text`.
- Ownership: ts-analysis alone owns database `analysis`. It **reads** legacy-core's analyses over HTTP (never its SQLite), `/api/files` meta through the gateway, and `legacy-core-data` read-only.
- Migration at cutover: none (plan 6.2).

**Provisioning (deployer).** Run `deploy/ts-analysis/db-init.sh` with `DB=analysis ROLE=analysis APP_SECRET=ts-analysis-db`. It creates the Secret `analysis-db-credentials`, the managed role, the `Database` CR `analysis` and the Secret `ts-analysis-db` (key `uri`) in `streaminsight-ingest`. The main session records the role in `deploy/platform/cnpg/cluster.yaml` (final report).

## 4. Placement and resources (Helm chart `deploy/ts-analysis`, namespace `streaminsight-ingest`)

Node state (read-only, 2026-11-03): 88 CPU and 61.3 GiB allocatable. Requests are 7.78 CPU / 10.7 GiB; use is 1.7 CPU / 5.1 GiB. Existing ScaledJobs: `pq-worker` (max 1), `media-batch-worker` (1), `media-batch-audio` (2), `media-inspector-proxy` (4).

| Object | Spec |
|---|---|
| Deployment `ts-analysis-api` | 2 replicas, `maxUnavailable: 0, maxSurge: 1`, preStop sleep 5 s, `terminationGracePeriodSeconds: 75` (lets a forwarded 70 s call finish). Requests `200m / 256Mi`, memory limit `1Gi` (a detail response holds the report text, the parsed dict and the bytes: about 3x the report). Default AppArmor. PDB `minAvailable: 1`. `/tmp` `emptyDir` 256Mi. |
| HPA `ts-analysis-api` | min 2, max 4, CPU `averageUtilization: 80` |
| Service `ts-analysis-api` | ClusterIP 80 -> 8080 |
| ScaledJob `ts-analysis-worker` | requests `cpu: "1"` (**quoted**, cycle 2 SSA lesson), `memory: 1Gi`; memory limit `4Gi`; **no CPU limit**; `maxReplicaCount: 4`; `scalingStrategy.strategy: accurate`; trigger `postgresql`, `SELECT count(*) FROM analyses WHERE status='queued'`, `targetQueryValue: "1"`, `pollingInterval: 5`, TriggerAuthentication `ts-analysis-db`; `activeDeadlineSeconds: 43200` (12 h backstop; legacy has no timeout; the reaper then retries); `backoffLimit: 0`, `podReplacementPolicy: Failed`, `restartPolicy: Never`, `ttlSecondsAfterFinished: 600`, `rollout.strategy: gradual`; `/tmp` `emptyDir` 1Gi (the `run_job` result file); `appArmorUnconfined: true` |
| Volumes | `legacy-core-data` `readOnly: true` at `/var/lib/streamscope` (API and worker; RWO local-path pins both to the legacy-core node until cycle 5) |
| securityContext | uid 10001, drop ALL, no privilege escalation, read-only root filesystem |

Sizing basis. These are estimates; the tester measures them in 7.6.
- **CPU**: `analyze_file` is single-threaded pure Python per 188-byte packet (`analyzer.py:1781-1802`), with one `ffprobe` at the end. 1 CPU per job.
- **Memory** grows with content duration: one 5-element list per PES packet per PID (`_pes_bytes`, `analyzer.py:545-553`), plus PCR samples and video DTS steps. That is roughly 200-400 MB per hour of a 1-video, 3-audio service. 4Gi covers about 10 h of content. A 50 GiB upload (the legacy maximum) at 20 Mb/s is about 6 h. An OOM kill shows up as reaper retries, then `failed`.
- **Worst case**: all 4 workers plus the API add 4.4 CPU / 4.5 GiB of requests, giving about 12.2 CPU (14%) / 15.2 GiB in total. That fits next to the other workers' worst case (cycle 4: about 36 CPU).

## 5. NATS: file SCTE-35 events

**Streams today:** only `TELEMETRY` (`si.v1.telemetry.>`) exists (`deploy/platform/nats/streams.yaml`). No service uses NATS yet, and NATS has no auth (`deploy/platform/nats/values.yaml`). ts-analysis is the first publisher.

New stream `EVENTS` (plan 6.4: 7 days, under 200 MB). It carries only the subjects published so far. Later cycles add theirs with `nats stream edit` (two streams must not overlap on a subject). **Never add `si.v1.probe.cmd.>` or any request-reply subject**: a stream would answer the request with a PubAck.

```json
{"name":"EVENTS","subjects":["si.v1.scte35.>","si.v1.analysis.>"],"retention":"limits","storage":"file",
 "discard":"old","max_age":604800000000000,"max_bytes":268435456,"max_msgs":-1,"max_msg_size":-1,
 "max_msgs_per_subject":-1,"max_consumers":-1,"num_replicas":1,"duplicate_window":120000000000}
```

Total JetStream use stays under the 3Gi `maxSize`: `TELEMETRY` 2 GiB plus `EVENTS` 256 MiB.

**Subject `si.v1.scte35.event`**: one message per event, envelope as in plan 4.4:

```json
{"schema":"si.scte35.event","v":1,"id":"<uuid5(NAMESPACE_URL,'ts-analysis/<analysis_id>/scte35/<i>')>",
 "ts":<event["timestamp"]>,"source_id":"file:<file name>","producer":"ts-analysis@1.0.0",
 "data":{"origin":"file","analysis_id":<id>,"path":"<abs path>","event":<result["scte35"][i], unchanged>}}
```

- Header `Nats-Msg-Id: ts-analysis/<analysis_id>/scte35/<i>`.
- `source_id` is `f"file:{Path(path).name}"`, exactly the legacy `stream_id` (`monitor.py:2360`).
- Cycle 8 stores `data.event` as legacy `Store.scte35(source_id, event)` does. That function derives `command`, `event_id` and `pts_time` from the event (`store.py:337-352`), so no derived fields are sent.
- Consumers deduplicate on the envelope `id`. Server-side deduplication covers only the 2-minute window.

**Subject `si.v1.analysis.done`**: `{"schema":"si.analysis.done","v":1,"id":"<uuid5(... '/done')>","ts":<finish>,"source_id":"file:<name>","producer":...,"data":{"analysis_id","path","status","error","scte35_count"}}`. It has no consumer yet.

**Outbox publisher** (`outbox.py`, a thread in each API pod):
1. Every 2 s, in one transaction: `SELECT ... FROM outbox ORDER BY id LIMIT 100 FOR UPDATE SKIP LOCKED`.
2. `js.publish(subject, payload, headers={"Nats-Msg-Id": msg_id}, timeout=5)`; delete each acked row; commit.
3. On error: `attempts += 1`, back off up to 30 s, and log `outbox.publish_failed` with the count.
4. If NATS is down, rows accumulate (bytes per event) and the UI is unaffected.
5. If the stream is missing, the publish fails with "no responders" and rows wait. The tester checks the stream exists before go-live.

**Gap while no consumer exists (accepted, plan cycle 6):**
- The SCTE-35 tab (`/api/scte35`, still legacy-core) does not show `file:` events from **service-run** analyses until cycle 8. The UI refreshes it on completion (`app.js:2531`) and finds nothing new.
- The report itself (`result.scte35`) is complete.
- Analyses still run by legacy-core keep writing to legacy's table. The cycle 7 bridge publishes those.

## 6. Gateway routing

Existing routes (cluster, 2026-11-03):

| Owner | Matches |
|---|---|
| legacy-core | `PathPrefix /` |
| media-batch | `Exact /api/media/align`, `PathPrefix /api/media/captions`, `PathPrefix /api/media/jobs`, `Exact /api/audio` |
| media-inspector | `Exact /api/media/{info,index,frame,metrics}`, `PathPrefix /api/media/proxy`, `PathPrefix /media/proxy` |
| pq-service | `PathPrefix /api/pq` |
| web-ui | `Exact /`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html` |

New routes, both in `streaminsight-ingest`, attached to Gateway `streaminsight` in `streaminsight-staging` (as cycles 2-4):

```yaml
# HTTPRoute ts-analysis  (route.enabled)
rules:
  - matches:
      - path: { type: Exact,      value: /api/analyze }
      - path: { type: Exact,      value: /api/analyses }
      - path: { type: PathPrefix, value: /api/analysis }    # /api/analysis/{id}, /psi.xml, /psi.bin
    backendRefs: [{ name: ts-analysis-api, port: 80 }]
---
# HTTPRoute ts-analysis-db  (dbRoute.enabled; interim owner until health-service, cycle 15)
rules:
  - matches:
      - path: { type: Exact, value: /api/database }
    backendRefs: [{ name: ts-analysis-api, port: 80 }]
```

- No method matches are used (method matching is not needed and keeps to core features).
- `PathPrefix /api/analysis` matches whole path elements, so it does not match `/api/analyses` (that one is Exact anyway) or `/api/analysisX` ([Gateway API HTTPRouteRule](https://gateway-api.sigs.k8s.io/reference/spec/#httprouterule)) [single source; Exact-before-prefix precedence confirmed on Traefik in cycles 2-4].
- Disjoint from every existing route. Nobody claims `PathPrefix /api/media` (unchanged).
- Rollback: `route.enabled=false` and/or `dbRoute.enabled=false`.
  - legacy-core never stopped analysing, and its list shows only its own rows.
  - Service rows stay in the database but are invisible. An ID at or above the base gives 404 from legacy.
  - Queued service rows wait and are processed when the route is back (the worker does not depend on the route).

## 7. Tester acceptance (`tests/cycle6/`, harness copied from `tests/cycle4/common.sh`)

Definitions:
- L = legacy-core Service, P = `ts-analysis-api` Service; G = gateway, for UI-path checks.
- **Volatile fields**: top-level `id` and `ts`; `result.alarms[].timestamp`; `result.scte35[].timestamp` (wall clock, `analyzer.py:54,533`).
- "Equal" means: after deleting the volatile fields, the `json.loads` objects are equal **and key order is equal** (`object_pairs_hook` lists).
- **L-vs-L control**: every reference file is analysed twice on L. Any other field that differs between the two L runs is added to the volatile list and reported. It must not be added silently.

**7.0 Preconditions**
1. `sha256` of `ffprobe` (and `ffmpeg`) is equal in legacy-core and the ts-analysis image.
2. `pip freeze` pins are equal (cycle 3).
3. uid 10001 can read `captures/` and `uploads/`.
4. The `EVENTS` stream exists with both subjects (`nats stream info EVENTS -j` from `nats-box`).
5. `TA_RETENTION_DAYS` equals `/api/status` `retention_days`.
6. The staging config's `media_dirs` is `[]`.

**7.1 Reference TS files** (written into `uploads/`, or captured, with unique run names):
1. **S1, synthetic SCTE-35** (`tests/cycle6/make_scte_ts.py`):
   - ffmpeg 30 s `testsrc2` 1080i25 H.264 (`-streamid 0:256`) with AC-3 stereo (`-streamid 1:257`) in MPEG-TS.
   - The script drops ffmpeg's PAT/PMT packets and inserts the PAT plus `pmt_section()` from `tests/test_analyzer.py:15-44` every 40 ms of packets (PCR PID 0x100, CUEI, SCTE PID 0x1F4).
   - At fixed packet offsets it injects `SPEC_TIME_SIGNAL`, `REAL_SPLICE_INSERT`, one splice_null and one copy with a damaged CRC.
   - It flips one continuity counter on PID 0x100.
   - Expected: 4 SCTE events (one `crc_ok:false`), CC error 1, and PSI sections for PAT, PMT and 0xFC.
2. **R1, real with SCTE-35**: `hallmark` (the only staging input with SCTE-35: 374 events in the facets).
   - Arm `POST /api/capture/trigger` on L for `scte35` (pre 10 s, post 20 s) and wait for a recording. Legacy auto-analyses it, and that analysis is the L result.
   - Fallback: a 120 s `mode: record`.
3. **R2, real VVC**: a 60 s buffer of `SPORTS1-VVC` (6 Mb/s; covers `VvcScanner`) via `POST /api/capture` on L (`analyze` defaults to true, giving the L result).
4. Extras (not reference; parity of edge cases): a 188-byte-aligned file of random bytes named `.ts`; a 0-byte `.ts`; one 20 Mb/s `NEWS1-SRT-DIRECT-MAIN` 60 s buffer for throughput.

**7.2 Unit tests in the image** (a one-shot test pod, cycle 2 finding):
- the baseline `tests/test_analyzer.py` and `test_codecs.py` pass unchanged;
- the service tests pass, including `test_handlers_match_legacy`, `test_report_bytes` and the first-ID-at-least-base test.

**7.3 Endpoint and error parity** (equal status and body on L and P; port-forward, because the gateway drops `etc/passwd` URLs):
- `POST /api/analyze` with `{}`, `{"path":"/etc/passwd"}`, a missing file, a body over 1 MiB, and `[]`. For `[]` legacy drops the connection; record it (cycle 4 benign difference).
- `GET /api/analyses?limit=x`, `?since=x`, `?limit=0`, `?limit=-1`, `?limit=99999`, `?since=0`, `?since=<ts of the 5th row>`, `?stream_id=foo`.
- `GET /api/analysis/`, `/api/analysis/x`, `/api/analysis/5/foo`, `/api/analysis/999999999` (404 `not found`).
- PSI on a failed analysis and on an unknown ID: both give `no PSI/SI sections stored ...`.
- `?index=999`, `?pid=0x1FFF`, `?pid=zz`.
- `GET /api/analyze` and `GET /api/analysis` (404 status only); `POST /api/analyses` (404 JSON).
- `DELETE /api/database` with each validation error.
- **List merge**: before the first P analysis, `P /api/analyses` is byte-equal to L for all the queries above. After P analyses exist, P equals the ts-ordered union, and the L subset of P equals L.

**7.4 Results parity** (S1, R1, R2; extras too):
- For each file, `POST /api/analyze` on P and poll until it is complete. Compare with L's analysis of the same path: L's auto-analysis for R1 and R2, and `POST /api/analyze` on L for S1 and the extras.
- `/api/analysis/{id}`: equal (definition above).
- `path`, `capture` and `status` are equal.
- PSI exports are **byte-identical** on L and P:
  - `psi.xml`, `psi.xml?mode=generic`, `psi.bin`;
  - `?index=0` and the last index;
  - `?pid=0&table_id=0`;
  - for S1 and R1, `?pid=<scte pid>&table_id=0xFC`;
  - `Content-Disposition` is equal too.
- The **raw body** of P's detail, after removing the volatile fields while keeping the key order, is byte-equal to L's. This proves the `text` storage.
- Report sizes are recorded.

**7.5 Progress, queue and scaling 0 -> 1 -> 0**
- Progress: a 3 GB concatenation of R2 (or a 5-minute recording) analysed on P, with `/api/analyses` polled every 1 s:
  - status `running` with `progress` from 0.0, non-decreasing, more than 5 distinct values;
  - then `complete` with no `progress` key;
  - the UI "running N%" bar is seen through G.
- Idle: 0 Jobs. One POST gives 1 Job within 30 s and 0 Jobs within 60 s after it completes.
- 10 POSTs in a burst on S1 copies:
  - all return 202 with distinct, increasing IDs (no queue-full error on L or P);
  - never more than 4 Jobs run at once (`accurate`);
  - waiting rows show `running`/0.0;
  - all complete.
- Throughput and peak RSS per job are recorded (`kubectl top pod` every 2 s), in MB/s and MB per minute of content. The memory limit is adjusted before closing.

**7.6 Restart and failure** (cycle 2/3 methods)
- SIGTERM'd worker (`kubectl delete pod`): the row goes back to queued within 2 s (it shows running 0%), a new Job takes it, it completes with an equal report, and `attempts` is unchanged.
- Crash emulation (relabel the row's `worker` first, then delete the pod): reaped within 120 s and completed.
- 3 crashes: `failed` with error **`Service restarted before analysis completed`**, and no row stays `running` (`SELECT count(*) ... status IN ('queued','running')` = 0 at the end).
- Child kill (`pkill -9 -f streamscope.worker` in the worker pod): `failed` with `analyze job failed (exit -9)`, the `run_job` text.
- `rollout restart deploy/ts-analysis-api` during a job: the job is intact.
- legacy-core unreachable: emulate with a scratch release whose `TA_LEGACY_URL` points to a closed port. Do not touch legacy-core. The list shows own rows with `X-SI-Partial`.
- NATS unreachable: emulate with a scratch release whose `TA_NATS_URL` is wrong. Analyses complete and outbox rows accumulate. Restoring the URL drains them with no duplicates (count messages per `Nats-Msg-Id`).
- DB unreachable: emulate as cycle 4, with a scratch release. The list returns legacy rows with `X-SI-Partial`, and POST returns 503.
- No new `apparmor="DENIED" operation="signal"` lines appear in the node kernel log.

**7.7 SCTE-35 events**
- After S1 and R1 complete on P, read `EVENTS` with `nats stream view` or an ephemeral consumer filtered on `si.v1.scte35.event`. Check:
  - message count per analysis equals `len(result.scte35)`;
  - `data.event` equals `result.scte35[i]` exactly (including `timestamp`);
  - `source_id` is `file:<name>`;
  - the envelope matches `api/events/scte35.event.schema.json`;
  - the `Nats-Msg-Id` header is present;
  - one `si.v1.analysis.done` message per analysis, including failed ones.
- Re-publishing a batch (unit test, or an outbox row reinserted by hand) within 2 min is deduplicated: the stream message count is unchanged.

**7.8 Clean-database facade**
- `scope=analysis` on a P ID: deleted, and it disappears from the merged list.
- `scope=analysis` on an L ID: L deletes it.
- A queued or running P ID gives the verbatim "wait" error.
- `scope=all` with a P job running is refused without forwarding (L data is untouched: check the alarm count).
- `scope=all` when idle: both sides are empty, and `deleted.analyses` = L + P.
- `scope=stream` is forwarded (the response equals what L returns directly).
- **Run `scope=all` last, and only after the cycle 7 tester's data needs are cleared with the main session.** It wipes legacy-core's staging alarms and metrics. If that is not acceptable, run it against a scratch legacy-core-less release with `TA_LEGACY_URL` pointing to a stub.

**7.9 Gateway and UI**
- `X-Served-By: ts-analysis` on all 4 paths through G.
- `/api/scte35`, `/api/files`, `/api/capture` and `/api/media/*` keep their current owners.
- API call sequence replayed through G: Analysis view list poll, open a report, PSI download links, "Analyze" button, database dialog. Use a browser pass if one is available.

**7.10 Rollback** (copy `tests/cycle4/12-rollback.sh`):
- Disable `route.enabled` and `dbRoute.enabled`, with a **trap that re-enables both on any exit**.
- The 4 paths then have no `X-Served-By`, and L serves its own list. Re-enable.
- Rolling update (pod annotation) and `helm rollback` under a 5 rps loop of `GET /api/analyses?limit=200` + `GET /api/analysis/<P id>` + `GET /api/analysis/<L id>`: no non-2xx and no dropped requests.

## 8. Risks

1. **Merged list cost**: each 5 s UI poll costs one DB query plus one HTTP call to legacy-core (plus `/api/files` at most every 10 s per replica). This is light at staging volume. The `/api/files` call ends when cycle 5 exposes a meta lookup, or in cycle 16.
2. **Clean-all race and partial failure** (section 1.4). Staging only. Health-service replaces it in cycle 15.
3. **Two analysers**: legacy still runs capture, upload and recording analyses unbounded on its own node CPU, while the service runs up to 4 more. This is fine on 88 CPUs.
4. **Delete under analysis**: legacy's `delete_capture` checks only legacy's running analyses (`monitor.py:2289-2294`). A file deleted while P analyses it fails that analysis, or the report lacks ffprobe data. Media-catalog should call `GET /v1/analyses?status=running&path=` (section 2.5).
5. **`running_analyses`** in `/api/health` counts only legacy's analyses until cycle 15 (`monitor.py:2018`).
6. **Start latency**: 5-15 s (KEDA poll and pod start) where legacy starts at once. The UI shows `running 0%`.
7. **Memory on very long files**: estimated, not measured (7.5). Above the 4Gi limit, the job ends `failed` after 3 OOM kills.
8. **ID cosmetics**: the UI shows `#1000000` and up.

## 9. Not done in cycle 6

- Consuming `si.v1.capture.created` (auto-analysis stays in legacy-core until cycle 12).
- Routing media-catalog uploads to ts-analysis. Cycle 5 should submit through `POST /api/analyze` via the gateway, so the current owner answers without coordination.
- The full `/v1` contract.
- A NetworkPolicy.
- TSDuck in the image.
- Multi-node.

## 10. Open questions

None blocking. Defaults chosen:
- merge plus ID base 1,000,000;
- interim `DELETE /api/database` facade on its own route;
- `text` report storage;
- concurrency 4;
- the legacy failure text after 3 attempts;
- hourly retention prune;
- `EVENTS` stream with only the subjects published so far.
