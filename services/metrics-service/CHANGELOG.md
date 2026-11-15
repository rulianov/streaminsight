# Changelog

## 1.1.2
G10 (a) second round, evidence in docs/cycle14-fix-tg10.md section 2b.
- Every 503 is counted and timed, whatever its path: `http_503_total`, timing `http_503_seconds` (from the start of the handler to the response), and
  `http_503_by_reason_total{reason=inflight|pool|upstream|db|readyz}`. (1.1.1 only timed the pool timeout, so the shed-at-once 503s were invisible in `busy_503_seconds`.)
- Every response carries `X-SI-Handler-Ms` (handler time) and `X-SI-Accept-Delay-Ms` (accept() to handler thread running); a client's total minus the handler time is what happened outside it.
- The request wait budget now starts at accept(): the time the handler thread needed to start is charged to the first request of a connection (`take_accept_delay`).
- `sys.setswitchinterval(MS_SWITCH_INTERVAL_S, default 0.001)` in the API (CPython default 5 ms): handler threads waking from a pool wait need the GIL while a few threads serialise big answers.
- `/readyz`: a pool with nothing free while somebody holds a connection is busy, not down (`borrowed` is raised only after a connection is handed over, so between handoffs it read below the cap and a /readyz that had waited 1 s answered 503).
- No behaviour, API or schema change. Chart 0.2.2.

## 1.1.1
Cycle 14 fix round (G8 writer lag, G10 caps); evidence and deployer steps in docs/cycle14-fix-tg10.md.
- Writer (G8): status, resync poll, partition maintenance and anti-entropy (digest scans, the 5 s bridge request, `consumer_info`) run in their own
  **housekeeping thread** (`MS_HOUSEKEEPING_THREAD`, default true) instead of between two batches on the ingest thread; a failure there is logged and counted
  (`housekeeping_errors_total`) and never stops ingest. Partition DDL is serialised by a lock (two threads create partitions now).
- Writer: the touched-sources `UPDATE` (one statement per source, about 200 per batch at 2,000 sources) and the new-source `INSERT` are now one statement each
  (`unnest`); measured locally the CPU per message fell from 66 to 35 us and the throughput rose 26 %. `MS_WRITER_SYNC_COMMIT` (default `off`): `synchronous_commit` of the
  applier session only (the cursor commits with the rows, so a commit lost in a PostgreSQL crash is replayed; ON CONFLICT and `rows_noop_total` unchanged).
- Writer telemetry: histograms `batch_messages`, `apply_seconds`, `housekeeping_seconds`, gauge `queue_depth`; `lag_seconds` gets buckets 15, 20 and 60 (p99 in 10..30 s
  was one bucket). Batch size / max-wait stay `MS_BATCH_MAX` (1000) / `MS_BATCH_MS` (100).
- API (G10 a): a request's TOTAL wait for a pool connection is now bounded by `MS_DB_POOL_TIMEOUT_S` (psycopg_pool applies the timeout to each `getconn`; a request
  that needs several connections one after the other could wait it several times). `end_request()` releases the budget. `busy_503_seconds` timing (server-side
  time of each pool 503). `MS_HTTP_BACKLOG` (128): `listen()` backlog of the API and writer HTTP servers (socketserver's default of 5 drops handshakes under 40
  concurrent clients: client retransmits after 1, 3, 7 s).
- Pool (G10 b): `MS_DB_POOL_MAX_IDLE_S` default 120 -> 30. psycopg_pool closes ONE idle connection per max_idle tick, so 3 -> 1 takes 2-3 ticks (up to 6 min at 120 s).
- Behaviour, API and schema unchanged. Chart 0.2.1 (`database.poolMaxIdleSeconds`, `config.httpBacklog`, `writer.synchronousCommit`, `writer.housekeepingThread`;
  writer CPU request 200m -> 500m, no limit).

## 1.1.0
- Cycle 14: hard PostgreSQL connection cap per pod. `MS_DB_POOL_MAX` (default 0 = uncapped, the 1.0.x behaviour; the chart sets 3 for the API and 3 for the
  writer) puts EVERY connection of the process (reads, writes, DDL, the writer's persistent applier session, anti-entropy, partition maintenance) behind one
  bounded `psycopg_pool` pool (lazy, min 1, `max_idle` from `MS_DB_POOL_MAX_IDLE_S`, `max_lifetime` 1800 s, `application_name` `metrics-service-api` / `-writer`).
  The idle read pool `MS_DB_POOL` is only used when `MS_DB_POOL_MAX` is 0. `MS_DB_POOL_TIMEOUT_S` (5): no connection in time -> **503 `{"error": "database busy; try again"}`
  with `Retry-After: 1`** (not the legacy fallback), counted in `metrics_api_db_pool_timeouts_total`; the writer treats a pool timeout as transient and retries.
- `MS_HTTP_MAX_INFLIGHT` (32): at most that many concurrent API requests per pod (health, readiness and metrics excepted); above it 503 + `Retry-After: 1` at once.
- Pool gauges `db_pool_size`, `db_pool_in_use`, `db_pool_waiting`, `db_pool_max`. No schema change, no route change. CronJobs and the migrate Job keep plain connections.

## 1.0.1
- D1 (blocking, found by the cluster test): the dirty-minute INSERT after a `metrics` anti-entropy sync part below the rollup watermark called
  `generate_series(float8, float8, int)`, which PostgreSQL does not have; the writer retried the same message forever (readyz 503, CrashLoopBackOff, no rows
  stored). It now iterates over bigint minute numbers and multiplies back to the float8 minute (same minutes, same float8 keys in `rollup_dirty`).
- Poison messages no longer wedge the writer: a batch that fails with the same non-transient error on the same first sequence `MS_POISON_MAX_ATTEMPTS` (5)
  times in a row is applied op by op, the op that still fails is parked in the new table `dead_letter` (payload, error, attempts), counted
  (`dead_letter_total`, `dead_letter_rows`) and the cursor moves past it. Connectivity errors are never counted. `/v1/metrics/stats` shows
  `ingest.dead_letter {count, last_seq}` and `ingest.status` is `degraded` while dead letters exist (data was lost: anti-entropy re-repairs sync parts, other ops are in the table).
- D2 (low): a pinned test (integer stored-fill `t` at the stored/live junction, byte equal with the baseline, also through the legacy adapter). Not reproduced locally, see docs/cycle9-implementation.md.
- Schema: additive `dead_letter` table (`CREATE TABLE IF NOT EXISTS`, applied by the migrate Job; schema_version unchanged).

## 1.0.0
- Migration cycle 9: first release. Serves `GET /api/streams/{id}/series`, `/bitrates`, `/srt` and `GET /api/metrics` of the monolith on PostgreSQL
  (database `metrics`), byte-identical JSON, and the additive `/v1/metrics/sources/{id}/series`, `/v1/metrics/stats`, `/v1/admin/{purge,resync}`.
- One image, five roles (`python -m metrics_service api | writer | rollup | partitions | migrate`): Deployments `metrics-service-api` (HPA 2..6, PDB) and
  `metrics-service-writer` (1 ordered consumer, no HPA, no KEDA), CronJobs `metrics-service-rollup` (*/5) and `metrics-service-partitions` (*/15),
  pre-install/pre-upgrade migrate Job.
- Parity by construction: the handler subclasses the unmodified baseline `ApiHandler` (streamscope 0.14.0, `1eab3b9`) and copies the four `do_GET` branches;
  `HistoryManager` is `MonitorManager.bitrate_history/_worker/srt_report` copied verbatim (tests compare their AST with the baseline's). Queries run in
  PostgreSQL behind a `StoreAdapter` that returns legacy keys, key order and Python types; order-sensitive aggregates use `ORDER BY ts`.
- Data: `samples_1s` (hourly partitions, raw 192 h), `samples_1m`, `pid_1m`, `srt_1m` (daily, 30 d). Windows below the raw floor are answered from the
  1-minute rollups with `X-SI-Approximate: rollup-1m`.
- Writer: one ordered JetStream consumer on `si.v1.telemetry.>`, cursor in PostgreSQL in the batch transaction, COPY into a temp table then
  `INSERT ... ON CONFLICT DO NOTHING`; skips `Si-Shadow`/`shadow` and inactive probes; handover overlap guard (0.5 s); SRT open minutes of probe sources are
  accumulated in Python exactly like `Store.srt_metric`; legacy `srt_metrics` rows are replaced (`samples` only grows). Anti-entropy by (stream, hour) digests.
- Live slices (last hour of `/bitrates`, live `/srt`) come from the record owner: legacy-core or probe-gateway. DB-down fallback to legacy-core
  (`X-SI-Upstream: legacy-core`).
- `python -m metrics_service.spike`: spikes S1/S2 (float and PID order against the baseline `Store`).
- Route (`route.enabled`, default false): `Exact /api/metrics`, `PathPrefix /v1/metrics`. The history paths are reached through probe-gateway `config.historyUrl`.
