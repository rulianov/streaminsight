# Containers for cycles 20, 21 and 23 (coder hand-off, 2026-11-22)

Scope of this branch: cycle 20 W1c (media-catalog), cycle 21 W5 (media-inspector, media-batch, pq-service), cycle 23 W6
code parity (probe-worker, legacy-bridge, source-registry check) and test hygiene T1-T4, plus two follow-ups from the main
session: capture names with a UTC offset (probe-gateway) and inbox moves through pq-service (media-ingest, pq-service,
media-inspector). Offline only: nothing ran against 192.0.2.159, the cluster or ECR. No VERSION, Chart.yaml, pyproject or
BASELINE was changed; the CHANGELOG entries are headed "Unreleased".

## 1. What changed per service

| Service | Change | Tests (this branch, against `./src` at the merged main da0966d) |
|---|---|---|
| media-catalog (planned 1.2.0) | Schema v2 (extended `capture_meta`, `uploads.target_id`); `/api/library`, `/api/library/meta` GET/PUT, `/api/library/meta/bulk`, `DELETE /api/library/file` with the monolith's `Library`/`LibraryRoots` unchanged; in-use over `CAT_INUSE_URLS` (503 when a checker is down); `PUT /v1/files/meta` partial form for extended keys, `GET /v1/files/meta` library row; importer copies extended columns from legacy-core >= 0.16.0 (feature: `role`), write-through via `PUT /api/library/meta`; tus targets `pq-references/pq-outputs/pq-inbox`, `role/tags/settings`, per-target max size, free-space reserve and `CAT_UPLOAD_QUOTAS` (507), collisions 409, background SHA-256 | `services/media-catalog/tests` incl. new `test_library.py` (HTTP parity with the real monolith handler + Library on SQLite, schema migration from v1, PG vs SQLite row equality, tus targets). Chart: `tests/cycle20/catalog-chart` |
| media-inspector (planned 1.1.0) | `MI_PQ_DIR` (PQ references/outputs/inbox as media, monolith rule), `proxy_key` follows `KEY_INDEX_VERSION`, `Handler.inbox = PqMoved(MI_PQ_URL)` for moved inbox files; digests re-pinned | `services/media-inspector/tests` |
| media-batch (planned 1.1.0) | align v2 request fields (`allow_rate_conversion`, `anchors`, `method: framealign-v2`), `MB_PQ_DIR`, `_send_json_bytes`/`_accepts_gzip` (every JSON answer failed on the new baseline without them) | `services/media-batch/tests` |
| pq-service | Schema v3 `moved_paths`; internal `POST /v1/relocate/check`, `POST /v1/relocate`, `GET /v1/moved`; stale inbox selections resolve on submit | `services/pq-service/tests` |
| media-ingest | `relocate.PqRelocator` wired into `InboxWatcher` (`MI_PQ_URL`, `MI_MOVED_FILE`); chart `config.pqUrl`, egress to pq-service; `config.catalogUrl` default fixed to `media-catalog-api` (it pointed to a Service that does not exist) | `services/media-ingest/tests` incl. new `test_relocate.py` |
| probe-gateway | Capture names `<id>-YYYYmmdd-HHMMSS[+-]hhmm-<kind>.ts` (U4d) are attributed to their source (`+0000`, `+0530` failed before) | `services/probe-gateway/tests` |
| probe-worker | C3: PID detail of a state over 64 KiB goes to KV `SOURCE_DETAIL/<CR name>` with a pointer `detail{bucket,key,published_at}` in the state; schema `api/events/detail.kv.schema.json` | `services/probe-worker/tests` |
| legacy-bridge | C3 for the status mode, same contract (`BRIDGE_DETAIL_BUCKET`) | `services/legacy-bridge/tests` |
| source-registry | CR mapping of `pcr_repetition_limit_ms` / `psi_profile` verified (`tests/cycle23/test_containerised.py`, three copies agree); no change | `services/source-registry/tests` (needs the `kubernetes` package; without it 2 errors in `test_kubeapi`) |
| tests / README | T1 `tests/cycle14/test_round3.py` H+7; T2 `tests/cycle15/test_lib15.py` skips `Stubs` without psycopg; T3 was already done; T4 README test commands | - |

The baseline every service test ran against is the importable `streamscope` (the worktree `./src`, installed editable in a
scratch venv). Tests never name a baseline commit any more; the one place is `BASELINE` in each `prepare-context.sh`.

## 2. Shared-file edits needed (main session)

1. `docs/migration-plan.md` Appendix A, new rows:
   * `GET /api/library`, `GET|PUT /api/library/meta`, `POST /api/library/meta/bulk`, `DELETE /api/library/file` -> media-catalog
   * `GET|POST|PUT|DELETE /api/ingest*` -> media-ingest
   * `/api/upload-servers*`, `/api/inbox*` -> media-ingest
   * `/api/pq/report*` (`/api/pq/reports*`, `/api/pq/report-templates*`) -> pq-service (already under `/api/pq/*`; list explicitly)
   * `/api/reports*` (cycle 22 live-stream reports) -> report-service (the other coder's cycle 22 endpoints)
   * internal, not routed: pq-service `POST /v1/relocate/check`, `POST /v1/relocate`, `GET /v1/moved`; KV `SOURCE_DETAIL`
2. `deploy/platform/crds/livesources.streaminsight.io.yaml` `spec.limits` (structural schema prunes unknown fields, so today a
   non-default value is silently dropped by the API server): `pcrRepetitionLimitMs: {type: number, enum: [40, 100]}` and
   `psiProfile: {type: string, enum: [atsc, dvb]}` (not in `required`; the registry writes them only when not default).
   Check the ValidatingAdmissionPolicy in `deploy/source-controller/templates/vap.yaml` / `deploy/platform/policies` for limits checks.
3. `deploy/platform/nats/streams.yaml`: KV bucket `SOURCE_DETAIL` (`--history 1 --ttl 90s --storage file --replicas 1`, max
   value size 1 MiB), like `SOURCE_STATE`. Until it exists probe pods count `publish_errors` and legacy-bridge
   `bridge_detail_errors_total` for over-size states only; nothing else changes.
4. health-service (other coder): merge `SOURCE_DETAIL` into `/api/status`: when a state has `truncated` and `detail`, read KV
   `detail.bucket/detail.key` and, if its `published_at` equals `detail.published_at`, put back `pid_names`,
   `metrics.pid_packets`, `metrics.pes_timing`; stop stripping `truncated` (`selection.py:21`). That closes C3.
5. CNPG / roles: no new database or role. pq-service schema v3 and media-catalog schema v2 run in their existing `migrate` Jobs.
6. `deploy/README.md` / deployment guide: media-catalog `config.inUseUrls` now defaults to ts-analysis, probe-gateway and
   `http://pq-api.streaminsight-ingest.svc.cluster.local` (remove a URL before rolling its owner back to a version without
   `/v1/in-use`); deploy order media-catalog 1.2.0 -> pq-service (schema v3) -> media-ingest -> media-inspector.
7. BASELINE moves (all services touched here): media-catalog, media-inspector, media-batch, pq-service, media-ingest,
   probe-worker, probe-gateway, source-registry need a baseline that contains cycles 20-23 and da0966d (`streamscope.library`,
   `streamscope.uploads`, `pq_jobs.FileInUse`, `capture_stamp`); 1eab3b9 no longer imports for media-catalog. The
   Dockerfiles' `streaminsight.baseline` labels repeat the value.

## 3. Images to rebuild

media-catalog, media-inspector, media-batch, pq-service (api, worker and report images share it), media-ingest, probe-worker,
probe-gateway, legacy-bridge; legacy-core and web-ui at the merge commit (monolith changes). source-registry only for the
baseline move (no code change here).

## 4. Deliberate differences and gaps

* media-catalog tus: a missing `filename` still means `capture.ts` for the `uploads` target (1.1.0 behaviour); the monolith refuses it.
* media-catalog checksums run in a background thread per pod (`streamscope.uploads.Checksums`); a pod restart loses queued
  ones (the monolith hashes while receiving). `remoteMedia` (W8b) is not in the chart.
* Inbox relocation is check -> move -> rewrite across two services: a queued comparison claimed by a worker inside that
  window fails on the old path (the monolith excludes it with its queue lock). Failed rewrites are retried from memory only.
* media-batch has no `_media` fallback for moved inbox files (it copies the validation, not `ApiHandler._media`).

## 5. Not verified

Cluster behaviour of everything above (no deploy), real NATS without the `SOURCE_DETAIL` bucket, Traefik routing of
`PathPrefix /api/library`, NFS performance of the library scan with PQ folders, real legacy-core 0.16.0 importer feature
detection (faked), and the probe-worker C3 path on a real large MPTS. `media-batch` `test_late_completion_after_reap_does_not_overwrite`
(PG) failed once under parallel load and passed on three reruns (timing).
