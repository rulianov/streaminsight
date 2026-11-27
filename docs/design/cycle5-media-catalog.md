# Cycle 5: media-catalog, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (unmodified `streamscope` package). Parent plan: `docs/migration-plan.md`, cycle 5, sections 6-7 and 10.5. Pattern reused: `docs/design/cycle3-media-batch.md` and `docs/design/cycle4-media-inspector.md` (same image recipe, `constraints.txt`, PostgreSQL role, chart layout, NFS permission init container, tester harness). This document covers only what is different.

Cluster facts used here were read on 2026-11-03 with read-only `kubectl`/`ssh` commands:
- Traefik `3.7.13`, Gateway API CRDs `v1.6.1` (standard channel). Live args include `respondingTimeouts.readTimeout=0s`, `writeTimeout=0s`, `idleTimeout=300s` on `web`/`websecure`. No middleware is attached to any route.
- Node root LV is 54 GB with **23 GB free** (55% used). Plan section 6.4 assumed 37 GB free.
- The NFS export (`192.0.2.38:/tsanalyzer`) has 46 TB free. **The node reaches it over `enp1s0f0` at 1 Gb/s**, the management NIC; the 10 Gb/s `bond0` carries media only.
- `legacy-core-data` holds no media at the moment: `captures/` contains only `.thumbnail-slots/`, `uploads/` is empty and `pq/` has only empty folders. `streamscope.db` is 153 MB.
- No `si-media` PVC exists yet.

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| Code reuse | Install the unmodified baseline and add package `media_catalog`. The service reuses these **unbound and unchanged**: `ApiHandler._upload`, `_serve_file`, `_send`, `_json`, `_request_json`, `_query`; `MonitorManager.list_media`, `resolve_media`, `capture_download`, `set_capture_meta`; `clean_capture_meta`; `MonitorManager.MEDIA_EXTENSIONS`; `app.MAX_UPLOAD_BYTES`. It does this through a duck-typed manager (section 2.3) | Each of these touches only `media_roots`, `capture_dir`, `upload_dir`, `cache_dir`, `settings`, `store.capture_meta/set_capture_meta` and `analyze_async` (`app.py:254-272,408-410,648-684`, `monitor.py:2093-2099,2213-2270`). Only `delete_capture` cannot be reused, because it locks in-process recorder workers (`monitor.py:2272-2298`) |
| **Where media lives (authoritative)** | **"Step A" (storage move)**: create the NFS RWX PVC **`si-media`** in `streaminsight-ingest` with the layout `captures/`, `uploads/`, `pq/references/`, `pq/outputs/`, `.staging/`. **legacy-core mounts its subdirectories over the same paths** (`/var/lib/streamscope/{captures,uploads,pq}`, nested inside its local-path data mount). media-inspector, media-batch and pq-service switch `legacy.claimName` from `legacy-core-data` to `si-media` (values only, same mount path). From then on, **`si-media` holds every capture and upload**, and `legacy-core-data` keeps only SQLite, config and cache | The plan says "`si-storage` `fs` becomes authoritative on `si-media`". Uploads cannot go to `legacy-core-data`: local-path does not enforce its 20Gi size, the root disk has 23 GB free, and kubelet evicts pods below 10% free. A 10 GiB test upload or a 50 GiB legacy-limit upload there would endanger the node. Overlaying at the **same absolute paths** keeps every `path` string, every `capture_meta` key, every reader's `resolve_media` and every earlier tester harness unchanged. It also moves 50 GiB recordings (`DEFAULT_MAX_RECORD_BYTES`) off the root disk |
| legacy-core-data from another pod | **Not needed by media-catalog.** The catalog mounts only `si-media` (RWX), so it is **not pinned** to the legacy node. The readers are unpinned by Step A too | RWO "can allow multiple pods to access ... when the pods are running on the same node" ([K8s PV access modes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes)), so a same-node mount would work, as cycles 2-4 already do. It is still avoided: SQLite and the legacy files stay legacy-core's alone |
| `capture_meta` | Database **`catalog`**, table `capture_meta`, owned by the catalog. The catalog serves `/api/files` from it. **Bridge until cycle 12:** (a) an **importer** polls legacy-core's own `GET /api/files` (Service, not gateway) every 10 s, and on demand, and upserts rows newer than its own. This picks up recordings and triggers that legacy-core titles; (b) catalog writes are **written through** to legacy-core's `POST /api/capture/meta` on a best-effort basis, so legacy's `/api/analysis/{id}` (`store.py:612`) and a route rollback show the same titles | legacy-core keeps creating captures with metadata (`monitor.py:2065-2080`, `receiver.py:400`) until probes take over in cycle 12. The catalog never writes legacy's SQLite. Reading SQLite from another pod would need the RWO mount and WAL `-shm` access; the HTTP poll needs neither |
| Delete and "in use" | `DELETE /api/capture`: the catalog validates as legacy does, then asks the registered **in-use checkers** (`GET <url>/v1/in-use?path=`; none in cycle 5, ts-analysis from cycle 6). Then it **delegates the unlink to legacy-core** with `DELETE http://legacy-core/api/capture`. legacy-core performs its own recording check, analysis check, unlink and metadata delete **atomically under its locks**. The catalog passes the answer through verbatim and then deletes its own metadata row | legacy-core has no "in use" query API. `/api/status` shows `recording.path`, but it does not show the post-stop flush window (`last_recorder`, `monitor.py:1250-1258`) or running analyses held in `self.progress`. Delegating gives exact error texts and no check-then-unlink race. Cycle 12 replaces the delegation with `si.v1.probe.cmd.<source>.in_use` plus a local unlink (section 2.5) |
| Uploads | **Two paths.** (1) **Legacy `POST /api/upload`** (single request, `X-Filename`, `X-Capture-*` headers, 50 GiB cap). It reuses `ApiHandler._upload` unbound; the UI keeps using it, and `app.js` is not changed. (2) **New resumable `/v1/uploads`** using the **tus 1.0.0** protocol (core + creation + expiration + termination). Partial data goes to `si-media/.staging/<id>.part` on NFS; session state goes to PostgreSQL with a lease column | tus is a stable, published protocol with off-the-shelf clients ([tus 1.0.0](https://tus.io/protocols/resumable-upload)) [single source]. Its HEAD and offset semantics give resume after a pod kill without a custom protocol. Staging sits on the same NFS export as `uploads/`, so finishing an upload is an atomic `rename`, not a 10 GiB copy |
| Upload analysis | After an upload, `analyze_async` becomes an HTTP `POST /api/analyze {"path"}` to the **gateway Service** (`http://traefik.kube-system.svc.cluster.local/api/analyze`). The response's `analysis_id` is returned as legacy does | Calling through the gateway follows whichever service owns `/api/analyze`: legacy-core now, ts-analysis after cycle 6, and back again on a cycle 6 route rollback. No catalog reconfiguration is needed |
| Body limit | The legacy 50 GiB cap is enforced in the app (`max_upload_bytes = 53687091200`, the same value as legacy-core's config). Traefik needs **no change**: no Buffering middleware is attached and its `maxRequestBodyBytes` default `0` "means unlimited" ([Traefik Buffering](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/buffering/)). The read/write timeouts are `0s` (checked live) | Cycle 0 already configured this; verified read-only today |
| Routes | HTTPRoute `media-catalog`: `Exact /api/files`, `Exact /api/upload`, `Exact /api/capture/download`, `Exact /api/capture/meta`, **`Exact /api/capture` + `method: DELETE`**, `PathPrefix /v1/files`, `PathPrefix /v1/uploads` | `POST /api/capture`, `/api/capture/stop` and `/api/capture/trigger` stay with legacy-core (the probe owns them). Traefik 3.7.10 is listed as supporting HTTPRoute Method Matching ([Gateway API implementation versions](https://gateway-api.sigs.k8s.io/docs/implementations/versions/)) [single source; the tester verifies it, section 6.8] |
| Events | **Not published in cycle 5** (deviation). `si.v1.file.*` is added when its first consumer appears | No consumer exists before cycle 12. Publishing reliably would need an outbox for nothing |
| Namespace, AppArmor | `streaminsight-ingest` (deviation: the plan puts the catalog API in staging). **Default AppArmor profile**, not Unconfined | `si-media` is namespace-scoped and must sit beside legacy-core and the readers. The catalog starts no subprocesses and sends no signals (section 10.5) |
| DB | Database and role **`catalog`** (the plan 6.1 name), Secret `media-catalog-db`. Tables `capture_meta`, `uploads`, `legacy_sync`, `schema_version`. **Readiness depends on the DB**: list, meta, upload and delete all need it | Same pattern as cycles 3-4 |

## 1. Scope: endpoints that move

Behaviour identical to `app.py`, as in cycle 3 section 1:
- compact JSON with `Cache-Control: no-store`;
- GET catches `KeyError/ValueError/OSError/JSONDecodeError/StopIteration` and answers 400 `{"error": str(exc)}`;
- POST and DELETE also catch `TypeError`;
- a JSON body over 1 MiB gives `request body too large`;
- an unknown POST or DELETE inside routed paths gives 404 JSON;
- `HEAD` is the same as `GET`.

Every response adds `X-Served-By: media-catalog` and `X-SI-Pod`.

| Method + path | Legacy code (reused) | Response | Errors (verbatim, examples) |
|---|---|---|---|
| `GET /api/files` | `{"roots": [str(r) ...], "files": list_media()}` (`app.py:267-272`), unbound `list_media` | `{"roots":["/var/lib/streamscope/captures","/var/lib/streamscope/uploads"],"files":[{path,name,size,mtime,root,pcap_available,meta,deletable}]}`, newest first. Legacy quirk kept: when it reaches 2000 files it returns unsorted | – |
| `GET /api/capture/download?path=&format=ts\|pcap` | unbound `capture_download` + `_serve_file(..., download=True)` | 200/206 Range, `Content-Disposition: attachment; filename*=UTF-8''…`, `application/vnd.tcpdump.pcap` for `.pcap`; 416 with `bytes */<size>` | `path is outside the configured media directories`; `file does not exist`; `select a capture file`; `No original PCAP was recorded for this capture. …`; `download format must be ts or pcap` |
| `POST /api/capture/meta {path,title,reference,description}` | unbound `MonitorManager.set_capture_meta` → `store.set_capture_meta` (PG adapter) | the full row `{path,title,reference,description,source,created,updated}` | `'path'`; `title must be text`; `title is longer than 120 characters` (reference 64, description 2000); path errors |
| `DELETE /api/capture {path}` | first half of `delete_capture` copied (validation), then delegation (section 2.5) | legacy-core's body passed through: `{"deleted":true,"path","bytes"}` | `only files directly inside the capture directory can be deleted`; `capture file does not exist or is not a transport stream`; **`stop the active recording before deleting it`**; `wait for the running analysis to finish before deleting this capture`; new: 503 `{"error":"legacy-core is unavailable; try again"}` |
| `POST /api/upload` (raw body) | unbound `ApiHandler._upload` | 201 `{"path","analysis_id"}` | `unsupported capture file name`; `invalid upload size`; `upload interrupted`; meta length errors. Deviation: the connection is closed after an error, as `/api/inputs/import` already does, so an unread body cannot corrupt a reused gateway connection |
| `/v1/files*`, `/v1/uploads*` | new | section 3 | section 3 |

**Not migrated:** legacy SQLite `capture_meta` rows (plan 6.2: no history). The importer carries over the rows of files that exist, because legacy-core keeps creating them.

## 2. Service structure

```
services/media-catalog/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh, pyproject.toml (psycopg[binary]>=3.2,<4)
  constraints.txt            copy of services/media-batch/constraints.txt (legacy-core freeze)
  api/openapi.yaml           /v1 contract (section 3), plus the in-use checker contract (section 2.5)
  src/media_catalog/
    __main__.py              python -m media_catalog api | migrate
    config.py store.py adapters.py api.py tus.py legacy.py janitor.py log.py
  tests/
deploy/media-catalog/        Helm chart + db-init.sh (copy of media-inspector's; DB=catalog ROLE=catalog APP_SECRET=media-catalog-db)
deploy/media-catalog/storage/si-media.yaml   PVC + directory-init Job (Step A; applied with kubectl, NOT part of the Helm release)
tests/cycle5/                tester scripts (section 6)
```

### 2.1 Image

Same recipe as media-inspector 1.0.2: `FROM si-media-base@sha256:653a128d...`, `pip install -c constraints.txt ./baseline` (`git archive 1eab3b9`), uid 10001, `readOnlyRootFilesystem`, tag `1.0.0-<sha7>`. The catalog needs none of the media tools. The base is reused because importing `streamscope.app` pulls in the baseline's dependencies, and its layers are already on the node.

### 2.2 Configuration (env)

| Var | Default | Notes |
|---|---|---|
| `CAT_DB_URL` | Secret `media-catalog-db`/`uri` | psycopg pool, min 1, max 8 |
| `CAT_MEDIA_MOUNT` | `/var/lib/streamscope` | `si-media` mounted here read-write |
| `CAT_CAPTURE_DIR` / `CAT_UPLOAD_DIR` | `<mount>/captures` / `<mount>/uploads` | identical to legacy-core's forced paths (`legacy-core/templates/deployment.yaml`) |
| `CAT_MEDIA_DIRS` | `[]` | staging `media_dirs`, appended to the roots exactly like legacy |
| `CAT_STAGING_DIR` | `<mount>/.staging` | outside every root, so it is never listed or resolved |
| `CAT_MAX_UPLOAD_BYTES` | `53687091200` | `settings["max_upload_bytes"]` |
| `CAT_LEGACY_URL` | `http://legacy-core.streaminsight-ingest.svc.cluster.local` | importer, metadata write-through, delete delegation. Timeouts: connect 2 s, read 15 s |
| `CAT_ANALYZE_URL` | `http://traefik.kube-system.svc.cluster.local/api/analyze` | empty value: uploads return `analysis_id: null` |
| `CAT_INUSE_URLS` | `[]` | base URLs of in-use checkers (cycle 6 adds ts-analysis) |
| `CAT_IMPORT_INTERVAL_S` | `10` | 0 disables the importer |
| `CAT_UPLOAD_EXPIRY_S` / `CAT_LEASE_S` | `86400` / `15` | tus expiry after last activity; PATCH lease |
| `CAT_UPLOAD_WRITE_MBPS` | `0` (off) | per-pod write throttle; turn it on if 6.6 shows recordings starved on the 1 Gb/s NFS link |
| `CAT_DRAIN_S` | `280` | SIGTERM: stop accepting, let in-flight transfers run this long |

`/healthz` checks that the process is alive. `/readyz` checks that `.staging` is writable, that `captures/` and `uploads/` are readable, and that `SELECT 1` succeeds (result cached for 2 s).

### 2.3 Adapters (load-bearing)

```python
from streamscope.app import ApiHandler, MAX_UPLOAD_BYTES          # unmodified
from streamscope.monitor import MonitorManager, clean_capture_meta

class PgMetaStore:               # what list_media/_upload/set_capture_meta call on manager.store
    def capture_meta(self) -> dict[str, dict]       # path -> {path,title,reference,description,source,created,updated}
    def set_capture_meta(self, path, title, reference, description, source=None) -> dict
        # SQL = legacy store.py:490-495 verbatim (ON CONFLICT ... source=CASE WHEN excluded.source='' THEN old ELSE new),
        # created/updated = time.time() as double precision; then enqueue write-through (section 2.4)
    def delete_capture_meta(self, path) -> None

class Catalog:                   # duck-typed MonitorManager
    MEDIA_EXTENSIONS = MonitorManager.MEDIA_EXTENSIONS
    resolve_media = MonitorManager.resolve_media
    list_media = MonitorManager.list_media
    capture_download = MonitorManager.capture_download
    set_capture_meta = MonitorManager.set_capture_meta
    def __init__(self, cfg, store):
        self.capture_dir, self.upload_dir = Path(cfg.capture_dir), Path(cfg.upload_dir)
        self.cache_dir = Path(cfg.mount) / "cache"   # does not exist on si-media; list_media only uses it to exclude
        self.media_roots = [p.resolve() for p in (self.capture_dir, self.upload_dir, *map(Path, cfg.media_dirs))]
        self.settings = {"access_log": False, "max_upload_bytes": cfg.max_upload_bytes}
        self.store = store
    def analyze_async(self, path) -> int | None:     # POST CAT_ANALYZE_URL {"path": str(resolve_media(path))}
        # 202 -> body["analysis_id"]; 400 -> ValueError(body["error"]); network/5xx -> OSError("analysis service unavailable")

class Handler(ApiHandler):       # manager = Catalog; GET/POST/DELETE dispatch for the routed paths only
```

Unit tests that pin the reuse to the baseline:
- `test_list_equals_legacy`: build a real `MonitorManager` on a temp config, with a SQLite store and the same tree of files. The tree includes nested folders, a symlink, `.pcap` siblings, upper-case extensions and non-media files. Assert that `list_media()` returns the same result for both stores given the same metadata rows.
- `test_upload_equals_legacy`: drive `_upload` through both managers with the same headers, including every error case.
- `test_meta_sql_semantics`: an empty `source` keeps the existing source.

### 2.4 capture_meta bridge (until cycle 12)

**Importer** (`legacy.py`, one thread per pod; a `pg_try_advisory_lock(hashtext('media-catalog:import'))` makes sure only one replica runs it per tick):
1. Call `GET CAT_LEGACY_URL/api/files`. This is legacy's own listing on the same NFS files.
2. For each file whose `meta` is not null, upsert with this conflict rule:
   ```sql
   ON CONFLICT (path) DO UPDATE SET title=EXCLUDED.title, reference=EXCLUDED.reference, description=EXCLUDED.description,
     source = CASE WHEN EXCLUDED.source='' THEN capture_meta.source ELSE EXCLUDED.source END,
     created = LEAST(capture_meta.created, EXCLUDED.created), updated = EXCLUDED.updated
   WHERE EXCLUDED.updated > capture_meta.updated
   ```
3. Record `legacy_sync(last_run, last_ok, rows)`.
4. Failures are logged and counted (`import_fail`) and never fail a request.

**On-demand import.** `GET /api/files` runs one import first, with a 2 s budget, when any listed file has `mtime` later than `last_ok`. A recording that was just made with a title is then listed with its title. On timeout, the list is served with the current metadata.

**Write-through.** After each catalog `set_capture_meta`, a background queue sends `POST CAT_LEGACY_URL/api/capture/meta {path,title,reference,description}`. It retries 3 times with 1/5/30 s backoff, then logs and counts `writethrough_fail`. legacy-core's row gets its own `updated` value, and the importer then sees the same content. Its `source` rule keeps `"Uploaded file"`. No loop occurs, because the importer never writes through.

**Known gap.** legacy-core's own copy of an upload's metadata row has `source: ""`, because its API cannot set `source`. This shows only in legacy-served `/api/analysis/{id}`.`capture.source` until ts-analysis reads metadata from the catalog in cycle 6.

### 2.5 Delete (in-use check)

```
DELETE /api/capture {path}
 1. data = _request_json(); p = data["path"]
 2. validation, copied verbatim from monitor.py:2273-2283 against CAT_CAPTURE_DIR (symlink / parent / suffix / is_file)
 3. for url in CAT_INUSE_URLS: GET url/v1/in-use?path=<resolved>  (2 s timeout)
        {"in_use": true, "reason": "<text>"} -> 400 {"error": reason}; unreachable -> 503 "<url host> is unavailable; try again"
 4. DELETE CAT_LEGACY_URL/api/capture {"path": <resolved>}        (10 s timeout)
        200 -> body passed through; 400 -> {"error"} passed through; otherwise -> 503 "legacy-core is unavailable; try again"
 5. on 200: PgMetaStore.delete_capture_meta(path)
```

**In-use checker contract** (`api/openapi.yaml`; ts-analysis implements it in cycle 6, the probe-gateway in cycle 12):
- Request: `GET /v1/in-use?path=<absolute resolved path>`.
- Response: `200 {"in_use": bool, "reason": "<legacy text>"}`.
- ts-analysis's reason text is `wait for the running analysis to finish before deleting this capture`.

**Residual race.** An analysis that starts in ts-analysis between step 3 and step 4 fails with a missing file. That is acceptable.

**Cycle 12.** Step 4 becomes `si.v1.probe.cmd.<source>.in_use` (the source id is the file-name part before `-YYYYmmdd-HHMMSS-`, `monitor.py:1238-1240,1302-1309`; ids may contain `-`, so match against the registry's id list) followed by a local `unlink`.

### 2.6 Upload flows

**Legacy `POST /api/upload`.** `_upload` unbound, unchanged:
1. It writes `.<name>.part` in `uploads/` on NFS.
2. It renames the file to `<name>`, replacing an existing one as legacy does.
3. It calls `store.set_capture_meta(source="Uploaded file")` and then `analyze_async`.

A pod kill mid-upload fails the request (legacy behaviour). The janitor removes `uploads/.*.part` files that have not been modified for 24 h. Legacy leaks them forever.

**tus `/v1/uploads`** (`tus.py`; `Tus-Resumable: 1.0.0` is required on every request except OPTIONS; anything else gets 412):

| Request | Behaviour |
|---|---|
| `OPTIONS /v1/uploads` | 204, `Tus-Version: 1.0.0`, `Tus-Extension: creation,expiration,termination`, `Tus-Max-Size: 53687091200` |
| `POST /v1/uploads` with `Upload-Length`, `Upload-Metadata: filename <b64>, title <b64>, reference <b64>, description <b64>, analyze <b64 "true"\|"false">` | Validates `filename` with `_upload`'s rules (`Path(name).name`, no leading `.`, `MEDIA_EXTENSIONS`; error `unsupported capture file name`). Then `0 < length <= max` (otherwise **413** for too large, 400 `invalid upload size` for ≤ 0), and `clean_capture_meta`. Inserts a row (`status='receiving'`) and creates an empty `.staging/<uuid>.part`. Returns 201 with `Location: /v1/uploads/<uuid>` and `Upload-Expires`. `Upload-Defer-Length` is not supported (400) |
| `HEAD /v1/uploads/<uuid>` | 404 if unknown or the id is not a UUID; 410 if expired or terminated. Otherwise **`Upload-Offset` = `os.fstat` of a freshly opened `.part`** (NFS close-to-open revalidates attributes on open). Also returns `Upload-Length`, `Upload-Expires`, `Cache-Control: no-store`. When `status` is `stored` or `complete`, offset = length |
| `PATCH /v1/uploads/<uuid>` with `Content-Type: application/offset+octet-stream`, `Upload-Offset`, `Content-Length` (required; chunked encoding gets 411) | 1. **Lease**: `UPDATE uploads SET lease_owner=:me, lease_until=now()+15s WHERE id=:id AND status='receiving' AND (lease_owner IS NULL OR lease_until<now() OR lease_owner=:me)`. If no row is updated, answer **423** with `Retry-After: 5`.<br>2. If `Upload-Offset` ≠ the `fstat` size, answer **409** with the current `Upload-Offset`.<br>3. `open(part,'r+b')`, `seek(offset)`, then stream 1 MiB reads to writes. The lease is renewed every 5 s; a lost lease means stop and close.<br>4. A short body (client gone) keeps what was written, as tus requires.<br>5. `flush` + `fsync` (one NFS COMMIT), `UPDATE offset, updated, expires`, release the lease, answer 204 with `Upload-Offset`.<br>6. When offset = length, finalise before answering. The final 204 also carries `X-SI-Path` and `X-SI-Analysis-Id` |
| `DELETE /v1/uploads/<uuid>` | 204; status becomes `terminated`; the `.part` file is unlinked |
| `GET /v1/uploads/<uuid>` (JSON, not part of tus) | `{"id","filename","length","offset","status","path","analysis_id","error","expires"}` |

**Finalise** (idempotent; also run by the janitor for rows stuck in `stored`):
1. `os.replace(.staging/<id>.part, uploads/<name>)`. This is an atomic rename within one export, with the same overwrite semantics as legacy.
2. Set `status='stored', target=<resolved path>`.
3. `store.set_capture_meta(path, **meta, source="Uploaded file")`.
4. If `analyze` is set, `analyze_async(path)`.
5. Set `status='complete', result={path, analysis_id}`.

A crash after step 1 is resumed by the janitor (every 60 s; rows in `stored` for more than 30 s). It can, rarely, start a second analysis, which is harmless.

**SIGTERM.** Stop accepting new requests and fail readiness at once. In-flight transfers get `CAT_DRAIN_S`. A tus PATCH that is still running then fsyncs, updates its offset and closes, and the client resumes on another pod. A legacy single-request upload that is still running fails, as it would on a legacy restart. `terminationGracePeriodSeconds: 300`, preStop sleep 5 s.

**Hard kill.** The kernel closes the file, so the node's NFS client flushes dirty pages. The lease expires within 15 s, and the next HEAD reads the size that was actually stored.

**Janitor** (one replica per tick, advisory lock):
- expire `receiving` rows past `expires` (unlink `.part`, set status `terminated`);
- delete `.staging/*.part` files that have no row and an mtime older than 1 h;
- delete `uploads/.*.part` files older than 24 h;
- delete rows older than 7 days in a final state.

## 3. `/v1` contract (`api/openapi.yaml`, additive-only rules per plan 4.4)

| Endpoint | Purpose |
|---|---|
| `GET /v1/files?root=captures\|uploads` | `{"files":[{key:"captures/<rel>", root, name, size, mtime, path, pcap_available, deletable, meta}]}`. `key` is the logical key from plan 7.2 |
| `GET /v1/files/meta?path=` | the metadata row or `null`. For ts-analysis (cycle 6), which needs the capture's metadata in its analysis items (`store.py:612`) |
| `PUT /v1/files/meta` `{path,title,reference,description}` | same as `POST /api/capture/meta` |
| `DELETE /v1/files?path=` | same as `DELETE /api/capture` |
| `GET /v1/files/content?path=&format=` | same as `/api/capture/download` |
| `/v1/uploads*` | tus, section 2.6 |
| `GET /v1/resolve?path=` (internal; not routed at the gateway) | `{key, path, size, mtime_ns}` or the `resolve_media` texts. Other services keep resolving in-process on their own `si-media` mount in this cycle. The endpoint exists for the later `s3` backend |

## 4. Data

### 4.1 Database `catalog`

```sql
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS capture_meta (
  path        text PRIMARY KEY,
  title       text NOT NULL DEFAULT '', reference text NOT NULL DEFAULT '',
  description text NOT NULL DEFAULT '', source    text NOT NULL DEFAULT '',
  created     double precision NOT NULL, updated double precision NOT NULL   -- epoch seconds, as legacy REAL
);
CREATE TABLE IF NOT EXISTS uploads (
  id          uuid PRIMARY KEY,
  filename    text NOT NULL,
  length      bigint NOT NULL CHECK (length > 0),
  "offset"    bigint NOT NULL DEFAULT 0,
  meta        jsonb NOT NULL,                 -- {title,reference,description,analyze}
  status      text NOT NULL CHECK (status IN ('receiving','stored','complete','failed','terminated')),
  target      text, result jsonb, error text,
  lease_owner text, lease_until timestamptz,
  created     timestamptz NOT NULL DEFAULT now(), updated timestamptz NOT NULL DEFAULT now(),
  expires     timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS uploads_status_expires ON uploads (status, expires);
CREATE TABLE IF NOT EXISTS legacy_sync (id int PRIMARY KEY CHECK (id = 1), last_run double precision, last_ok double precision, rows int);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
```

The JSON output of a metadata row has exactly the legacy keys (`path,title,reference,description,source,created,updated`).

**Provisioning** (as cycles 3-4): the main session adds the role under `spec.managed.roles` in `deploy/platform/cnpg/cluster.yaml` (snippet in the final report). `deploy/media-catalog/db-init.sh` then creates the `Database` CR `catalog` and the Secret `media-catalog-db` (key `uri`) in `streaminsight-ingest`.

### 4.2 Volumes and ownership

| Data | Location | Writer(s) | Readers |
|---|---|---|---|
| `captures/` | `si-media` (NFS RWX) | legacy-core recorder (cycle 12: probe-worker); unlink through legacy-core (section 2.5) | catalog, inspector, batch, pq-service, legacy-core |
| `uploads/` | `si-media` | **catalog**; legacy-core only after a route rollback or the testers' `kubectl exec` | same |
| `pq/references/`, `pq/outputs/` | `si-media` (moved only; contents unchanged) | legacy-core / out of band | pq-service, legacy-core |
| `.staging/` | `si-media` | catalog | catalog |
| `captures/.thumbnail-slots/` | **per-pod `emptyDir` over the NFS path** in legacy-core | legacy-core (`fcntl.flock`, `receiver.py:15-30`) | – |
| `capture_meta`, `uploads`, `legacy_sync` | DB `catalog` | catalog | catalog (ts-analysis through `/v1/files/meta`) |
| legacy SQLite `capture_meta` | `legacy-core-data` | legacy-core (+ catalog write-through over its API) | legacy-core |

Why `.thumbnail-slots` goes to `emptyDir`: on NFS, each thumbnail's `flock` would become an NFS lock round trip, and a crashed legacy-core would hold its slots until the NFS lease expires.

**Permissions.** NFS squashes root to 65534, and `si-media`'s root directory is `0777` (`mountPermissions`). legacy-core runs as root, so its files are owned by 65534 with mode 0644. The catalog runs as uid 10001.
- Every shared folder is created **`0777` without the sticky bit** by the Step A init Job, which runs as 65534 (the cycle 4 lesson). Each side can then rename over, or unlink, the other's files.
- Readers only need world-read access, which 0644 gives.
- If kubelet auto-created the `subPath` folders, they would be 0755 and owned by nobody, and the catalog could not write. The init Job must therefore run before legacy-core mounts `si-media`.

### 4.3 Step A: storage move (main session/deployer; before the catalog goes live)

1. `kubectl apply -f deploy/media-catalog/storage/si-media.yaml`. It contains:
   - PVC `si-media` (`nfs`, RWX, 500Gi; `helm.sh/resource-policy: keep` is not needed because Helm does not own it);
   - Job `si-media-init` (uid/gid 65534, read-only rootfs), which runs `mkdir -p captures uploads pq/references pq/outputs .staging && chmod 0777 . captures uploads pq pq/references pq/outputs .staging`.
2. Pre-flight (read-only): `find captures uploads pq -type f ! -path '*/.thumbnail-slots/*'` in legacy-core must print nothing. On 2026-11-03 it did. If it prints anything:
   - scale legacy-core to 0;
   - run a copy Job (`cp -a --no-clobber`, mounting `legacy-core-data` read-only and `si-media`);
   - continue.
3. `helm upgrade legacy-core` with `media.claimName=si-media` (template change in the final report). The Deployment uses `Recreate`, so the 13 inputs reconnect in about a minute; run this when no recording is active. Then verify:
   - `mount` shows the NFS submounts and the `.thumbnail-slots` emptyDir;
   - a `POST /api/capture` buffer capture appears on `si-media`;
   - 13/13 inputs are running.
4. Run `helm upgrade --reuse-values --set legacy.claimName=si-media` for `media-inspector`, `media-batch` and `pq-service`. This is a values-only rollout, with no image change. Their pods are no longer pinned to the node.
5. Smoke tests: cycle 3 tests 03-04, cycle 4 tests 03-04 (parity subset) and cycle 2 test 03 (one PQ job). Their harnesses create media through `kubectl exec deploy/legacy-core` into `uploads/`, which now lands on NFS.

**Rollback of Step A** (independent of the catalog route):
1. Reverse step 4, then step 3.
2. Before doing that, copy files created since the move back with `cp -a` from `si-media` into `legacy-core-data`, checking free root-disk space first.

Files that stay hidden under the overlays in `legacy-core-data` take up root-disk space; today that is nothing.

## 5. Placement, resources, routing (chart `deploy/media-catalog`, namespace `streaminsight-ingest`)

| Object | Spec |
|---|---|
| Deployment `media-catalog-api` | 2 replicas; `maxUnavailable: 0, maxSurge: 1`; preStop sleep 5 s; `terminationGracePeriodSeconds: 300`; requests `cpu: "200m"`, `memory: 256Mi`; limit memory `1Gi`; no CPU limit; default AppArmor; uid 10001, drop ALL, read-only rootfs; `/tmp` emptyDir `64Mi`; volume `si-media` read-write at `/var/lib/streamscope`. **No `legacy-core-data` mount** |
| HPA | min 2, max 4, CPU `averageUtilization: 300` (of 200m); scale-down stabilisation 600 s, so fewer long uploads are cut. CPU is a weak signal for network-bound uploads, but uploads are capped by the 1 Gb/s NIC, not by pod count. More replicas only help list or metadata bursts. A request-count signal would need a Prometheus adapter the cluster does not have; it is not worth adding |
| PDB | `minAvailable: 1` |
| Service | ClusterIP 80 → 8080 |
| Migrate Job | pre-install/pre-upgrade hook, `python -m media_catalog migrate` (as cycle 4) |

Memory: the server streams in 1 MiB buffers, so it does not depend on upload size. The tester checks that RSS stays flat during a 2 GiB single-request upload. Node now: 7.8 CPU / 10.7 GiB requested out of 88 / 64, so the catalog adds 0.4 CPU / 0.5 GiB.

**Root disk: zero.** Uploads, staging and captures all go to NFS. The catalog's only local use is the 64Mi `/tmp`.

**HTTPRoute `media-catalog`** (attached to Gateway `streaminsight` in `streaminsight-staging`, as in cycles 2-4):

```yaml
rules:
  - matches:
      - path: { type: Exact, value: /api/files }
      - path: { type: Exact, value: /api/upload }
      - path: { type: Exact, value: /api/capture/download }
      - path: { type: Exact, value: /api/capture/meta }
      - path: { type: Exact, value: /api/capture }
        method: DELETE                     # POST /api/capture (buffer/record) stays with legacy-core
      - path: { type: PathPrefix, value: /v1/files }
      - path: { type: PathPrefix, value: /v1/uploads }
    backendRefs: [{ name: media-catalog-api, port: 80 }]
```

Existing routes (read live): legacy-core `PathPrefix /`; media-batch `Exact /api/media/align`, `PathPrefix /api/media/captions`, `PathPrefix /api/media/jobs`, `Exact /api/audio`; media-inspector `Exact /api/media/{info,index,frame,metrics}`, `PathPrefix /api/media/proxy`, `PathPrefix /media/proxy`; pq-service `PathPrefix /api/pq`; web-ui Exact `/`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html`.

Precedence (Exact before PathPrefix, then the longest prefix, then method; [Gateway API HTTPRouteRule](https://gateway-api.sigs.k8s.io/reference/spec/#httprouterule), confirmed on Traefik in cycles 2-4):
- every catalog match beats legacy-core's `PathPrefix /`;
- none of them overlaps another service's match;
- **nobody claims `PathPrefix /api/media`, `PathPrefix /api/capture` or `PathPrefix /v1`**;
- `/api/capture/stop` and `/api/capture/trigger` stay with legacy-core;
- PathPrefix matches whole segments, so `/v1/filesX` stays with legacy-core (which answers 404).

**Rollback**: `--set route.enabled=false`. legacy-core then serves the same files on the same NFS paths. Metadata edited through the catalog was written through, except the `source` of uploads.

## 6. Tester acceptance (`tests/cycle5/`, harness copied from `tests/cycle4/common.sh`)

L = legacy-core Service, P = media-catalog Service. Tests run from a **one-shot in-cluster pod** (cycle 4 lesson: `port-forward` truncates bulk transfers). Gateway checks use `192.0.2.105`.

**6.0 Preconditions (after Step A)**
1. `mount` in legacy-core shows NFS at `captures`, `uploads` and `pq`, plus the emptyDir at `captures/.thumbnail-slots`.
2. media-inspector, media-batch and pq-service pods mount `si-media`, and their Step A smoke tests passed.
3. Folder modes on `si-media` are 0777 without the sticky bit.
4. `pip freeze` pins are equal (as cycle 3).
5. The staging `media_dirs` is `[]`.

**6.1 Test media** (unique run names; created through `kubectl exec deploy/legacy-core`, so the files are owned by 65534 as real captures are):
- 3 short TS files in `captures/`, one with a `.pcap` sibling;
- 2 TS files in `uploads/`;
- `captures/sub/n.ts` (nested: listed, not deletable);
- a symlink `captures/link.ts` pointing to a capture;
- a symlink `captures/out.ts` pointing to `/var/lib/streamscope/config/config.json` (avoid `etc/passwd` in URLs: the gateway drops them, cycle 2 finding);
- `captures/x.TS` (upper case);
- `captures/notes.txt`;
- one real 60 s buffer capture with a title (`POST $L/api/capture` with `meta`).

**6.2 Unit tests in the image** (one-shot pod): the baseline `test_features.py` file and capture tests pass unchanged; the service tests pass, including the three pinning tests in section 2.3 and the tus state machine (409/412/413/423/410).

**6.3 List and metadata parity**
- `GET /api/files` on L and P: equal under `jq -S`, including `meta`, after at most one import interval. Also equal with 2000 synthetic files (the 2000-entry cut-off branch).
- Record the p50/p95 latency of both sides at 2000 files. **Gate: P p95 ≤ 1.5 x L p95**; both now scan NFS.
- Metadata written through P (`POST /api/capture/meta`) appears in L within 5 s with equal fields except `updated`.
- Metadata written on L directly appears in P within 10 s.
- A fresh titled capture on L is listed by P **with its title on the first request** (on-demand import).
- Metadata errors are equal (`title` 121 characters, `reference` 65, a non-string, a missing path).

**6.4 Traversal and validation** (same status and body on L and P):
- `path` values:
  - `…/captures/../config/config.json`;
  - `…/captures/%2e%2e/…` (URL-encoded);
  - `/var/lib/streamscope/streamscope.db`;
  - `captures/out.ts` (symlink outside the roots);
  - a relative path;
  - an empty path;
  - a nonexistent file.
- Downloads: `notes.txt` (`select a capture file`), `format=pcap` without a pcap (the long text), `format=foo`.
- `DELETE` on `link.ts`, `sub/n.ts` and an upload (`only files directly inside…`), and on `notes.txt` (`…not a transport stream`).
- Upload `X-Filename` values: `../../a.ts` (stored as `uploads/a.ts`), `.h.ts`, `a.mp4`, no header (defaults to `capture.ts`), an empty header (`unsupported capture file name`).
- tus: `filename` metadata cases as above, an id that is not a UUID (404), and `/v1/uploads/../x` (404).
- **Range on downloads**, L vs P: `0-99`, `100-`, `-100`, `<size>-` (416); HEAD. Bytes equal.

**6.5 Delete in use**
1. Start `POST $L/api/capture {mode: record, duration_s: 90}` on a live input. `DELETE $P/api/capture` on that file gives **400 `stop the active recording before deleting it`**, the same as L. The file remains.
2. Stop the recording, wait for it to finish, then delete through P. The response equals legacy's shape (`bytes` = size). The file is gone from both lists, and the metadata row is gone from PG and from L.
3. Start an analysis of a large capture on L and delete it through P: legacy's analysis text.
4. legacy-core unreachable (scratch release with `CAT_LEGACY_URL` pointing at an unused ClusterIP port): 503 text; nothing is deleted.

**6.6 Uploads, body limit and resume**
- Legacy path through the **gateway**:
  - a 2 GiB single POST succeeds (201, `analysis_id` set, `meta.source = "Uploaded file"` in P's list); P's RSS stays under 300 Mi;
  - curl with `Expect: 100-continue` works;
  - a header-only request with `Content-Length: 53687091201` gives 400 `invalid upload size` on L and P, without sending a body;
  - `Content-Length: 0` gives the same error.
- **10 GiB resume (gate)**:
  - **Client.** A Python tus client in a one-shot pod streams a **deterministic, non-sparse, seekable** generator: block *i* of 1 MiB = `blake2b(seed‖i)` expanded. The client keeps the running sha256, so neither client nor server needs local disk. A sparse or zero file is **not** used, because zeros hide misplaced offsets.
  - Run with `analyze=false` (random data is not TS) and PATCH chunks of 256 MiB.
  - At about 3 GiB, `kubectl delete pod` the serving pod (SIGTERM).
  - At about 7 GiB, hard-kill the container on the node: `sudo crictl stop --timeout 0 <id>` over the allowed node SSH. If sudo is not available, use a scratch release with `shareProcessNamespace: true` and `kill -9`. Neither cycle 2 nor cycle 4 tested a real SIGKILL.
  - Expected: the client's HEAD gets the stored offset within 30 s (423 at most while the lease runs out) and resumes. The final file is exactly 10 GiB. The **sha256 of `GET /api/capture/download`** (streamed in the pod) equals the client's. `.staging` is empty, the row is `complete`, and the file is listed in `uploads/`.
- **Disk budget**: node root free space (`df /` over SSH) before and after differs by less than 200 MB. Today there are 23 GB free on root and 46 TB on NFS. The 10 GiB file lives only on NFS and is deleted by `99-cleanup` (uploads cannot be deleted through the API).
- **NFS contention (gate)**: during the 10 GiB upload, a 90 s recording on one live input (L) completes with the expected size and no `disk too slow` error, and the inputs show no new drops. The NFS link is 1 Gb/s (`enp1s0f0`). If this fails, set `CAT_UPLOAD_WRITE_MBPS=50` and repeat.
- Record the throughput and the CPU of the serving pod.
- A small real TS through tus with `analyze=true` returns `X-SI-Analysis-Id`, and the analysis completes on L.
- Expiry: a session with `CAT_UPLOAD_EXPIRY_S=60` (scratch release) gives 410 after expiry, and its `.part` is gone.

**6.7 Restart, scaling and failure**
- Run `rollout restart` during a 2 GiB tus upload with a 5 rps `/api/files` loop. The upload completes after resuming, and the loop sees 0 non-2xx.
- HPA: 2 → 3 under a list load, then back to 2 (record only).
- PostgreSQL unreachable (scratch release): `/readyz` fails, and the gateway answers 503 (documented).
- No `apparmor DENIED` lines from catalog pods.

**6.8 Gateway and UI**
- `X-Served-By: media-catalog` on all 5 legacy paths and both `/v1` prefixes.
- **`POST /api/capture` (buffer) still reaches legacy-core** (no `X-Served-By`; this verifies the method match).
- `/api/capture/stop` and `/api/capture/trigger` stay with legacy-core; `/api/media/*`, `/api/audio` and `/api/pq/*` keep their owners.
- Browser pass (or an API replay, as in cycle 4, if no browser):
  - file list;
  - edit metadata;
  - upload with metadata;
  - analysis starts;
  - download TS and PCAP;
  - delete a capture;
  - the Inspector opens an uploaded file.

**6.9 Rollback** (copy `tests/cycle4/12-rollback.sh`):
- `route.enabled=false` with a **trap that re-enables the route on any exit**. After it, the 7 matches carry no `X-Served-By`, L lists the same files, an upload through the gateway lands in the same `uploads/`, and P lists it after re-enabling, with its metadata imported.
- Rolling update and `helm rollback` under a 5 rps loop of `/api/files` plus Range downloads: 0 non-2xx.

## 7. Risks

1. **NFS over 1 Gb/s for recordings.** Captures leave the local disk. If NFS stalls for more than about 100 s at 20 Mb/s, the recorder's 256 MiB pending buffer overflows, and the recording ends with `disk too slow` (`monitor.py:271-279`). Mitigations: gate 6.6, the upload write throttle, LACP or moving NFS onto `bond0` later. This is the cost of getting 50 GiB recordings off a root disk that has 23 GB free.
2. **List latency on NFS** with many files: every `list_media` stats each file and two pcap siblings. Gate 6.3. If it misses, add a short TTL cache, invalidated on the catalog's own writes. The real fix is the event-fed file index of cycle 12.
3. **legacy-core dependency** for delete, metadata import and write-through until cycle 12. A legacy outage gives 503 on delete only; the list keeps working with stale metadata.
4. **Long single-request uploads** are cut by rolling updates or scale-down, as they would be by a legacy restart. tus covers this for clients that use `/v1/uploads`; the UI moves to it when web-ui moves to `/v1` (not in this cycle).
5. **Lease takeover in a network partition** (multi-node only): a zombie writer could append after losing its lease. It checks the lease every 5 s and before fsync. Single-node now; revisit in the multi-node follow-up.
6. **Step A restarts legacy-core**, and it touches three charts owned by earlier cycles (values only).

## 8. Not done in cycle 5

- `si.v1.file.*` events and the `capture.created` consumer (cycle 12).
- The `s3` backend.
- tus checksum and concatenation extensions.
- Moving `app.js` to `/v1/uploads`.
- NetworkPolicies; multi-node.
- Deleting the now-hidden local `captures/` and `uploads/` folders in `legacy-core-data` (they are empty).

## 9. Open questions

None blocking. Defaults chosen:
- Step A moves captures, uploads and `pq/` to `si-media`, all at once.
- Delete is delegated to legacy-core.
- The importer polls legacy-core's HTTP API, not its SQLite.
- tus 1.0.0 for resumable uploads.
- The `si-media` PVC is 500Gi.
- No events yet.
