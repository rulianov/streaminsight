# Cycle 8 fixes (findings F1-F4)

Versions: scte35-service 1.0.1 (chart 0.1.1), ts-analysis 1.1.1 (chart 0.2.1), legacy-bridge 1.1.1 (chart 0.2.1). F5-F8 and the P-vs-L timing gate are untouched.

## What changed

| Finding | Change |
|---|---|
| F1 ts-analysis | `PgStore.migrate` restarts the `analyses` identity of an empty table only if its next value is below `TA_ID_BASE`; the sequence is the persistent high-water mark. The event key (Nats-Msg-Id, envelope id seed) is now `ts-analysis/<id>.<created_ms>/scte35/<i>`; `created_ms` is the `analyses.created` time of the row, returned by `claim()`, so it is stable across retries and reaper re-queues and unique even if an id repeats. Without `created_ms` the old key format is produced. No migration, no schema change. |
| F1 scte35-service | `apply_batch` compares the stored row (data, stream_id, ts, path) when `ON CONFLICT (event_uuid)` hits. Different payload: counted in `scte35_ingest_conflicting_duplicates_total`, warning log `ingest.conflicting_duplicate` (event_uuid, seq, stored_id, stream/analysis id), row kept. Identical payload: silent no-op as before. |
| F2 chart | API readinessProbe is `/healthz` when `config.legacyFallback` is true and `config.legacyUrl` is non-empty, otherwise `/readyz` (unchanged 503/NotReady behaviour). Ingest readiness is unchanged (`/readyz`). `/readyz` semantics are unchanged. |
| F3 bridge | `lag_s` after a failed publish = age of the oldest unpublished row, with `legacy_max_id`/`cursor_id` refreshed (backlog visible); legacy DB or KV unreachable = time since the last successful pass; successful pass = as before. |
| F3 ingest | `/v1/scte35/stats` `ingest_lag_s` = stored lag + (status age - 10 s) when the ingest status is older than 10 s; the gauge `scte35_ingest_lag_seconds` is at least the time since the last successful step while the loop is failing. |
| F4 | `native_gap_messages_total` (and stats `native_gap_messages`) is an estimate: gap range x (retained messages on the filter / retained messages in the stream, from `stream_info(subjects_filter)`) x (native rows / all rows). The raw sequence range is `ingest_gap_stream_messages_total` (stats `gap_stream_messages`). Evicted messages cannot be classified (legacy and native events share `si.v1.scte35.event`), so this stays an estimate. |

## Backward compatibility and the live database

- Events already stored keep their uuids (old key format). New analyses use the new key, so they cannot collide with any stored row even though the live
  sequence may already have been reset to 1000000 by 1.1.0 (ids 1000000-1000002 were reused; ids seen in old events may be handed out again). The sequence fix
  only prevents further resets; the discriminator is what protects against the already-used id range.
- scte35-service accepts any UUID `id`, so no consumer change is needed for the new key format.
- `ingest.native_gap` log field `messages` became `stream_messages` plus `native_messages_estimate`.

## Upgrade order

1. scte35-service 1.0.1 (chart 0.1.1) first: it must be ready to count conflicts and the readiness change is independent.
2. ts-analysis 1.1.1 (chart 0.2.1): the migrate hook is idempotent; any workers still running 1.1.0 keep producing the old key format until rolled.
3. legacy-bridge-scte35 1.1.1 (chart 0.2.1). Do not upgrade the alarm release (`legacy-bridge`) during its soak; the chart change only moves the version labels and
   `BRIDGE_VERSION` for it. The soak (CronJob `cycle8-soak`) is affected by restarts of scte35-service and legacy-bridge-scte35: decide whether to restart the 24 h clock.

Image tags in values files of running releases are not changed here; the deployer sets `image.tag`.

## Local test results

Python 3.15 venv, PostgreSQL 16.15 (pixeltable-pgserver), `tests/cycle8/run-local.sh`: legacy-bridge 60, scte35-service 113 (incl. the 1,231-pair parity test), ts-analysis 186
(incl. `test_handlers_match_legacy` and the store contract on memory and PostgreSQL), `tests/cycle8` 36 (bridge to service end to end 16, helm 20): all OK.
New tests: ts-analysis `test_ids_are_never_reused_after_the_table_is_emptied`, `test_migrate_still_raises_an_empty_unused_sequence_to_a_higher_base`, event key uniqueness;
scte35-service conflicting duplicate vs redelivery, native gap estimate, lag gauge, stale stats lag; bridge lag during publish failure and KV outage; helm readiness follows the fallback.

## What the cluster tester must re-run

- `tests/cycle8/01-preconditions.sh` (versions/probe path), `02-unit-in-image.sh` (new image unit tests).
- F1: `tests/cycle8/07-ordering-dedupe-poison.sh` (the id-reuse step now must show the second event with the old key still dropped AND
  `scte35_ingest_conflicting_duplicates_total` +1 on the scratch ingest; a true redelivery adds no conflict) and `tests/cycle8/06-native-events.sh`
  (new ts-analysis keys carry `.<created_ms>`; duplicate Nats-Msg-Id count for new analyses must be 0; run an analysis after emptying the analyses table and check the id is above the previous maximum).
  The scripts' FINDING-1 info lines can be turned into checks.
- F2: `tests/cycle8/08b-readiness-fallback.sh` (probe now `/healthz`: pod stays Ready/endpoint with PostgreSQL cut, request through the Service gets the fallback answer) and
  `tests/cycle8/08-scratch-outages.sh` O4 (fallback=false still 503; with the scratch chart probe `/readyz` for that case).
- F3: `tests/cycle8/08-scratch-outages.sh` O1/O2 (bridge `lag_s` grows during the NATS cut and `cursor_id` < `legacy_max_id`; `ingest_lag_s` grows during the PostgreSQL cut) and `d_tool.py caughtup`.
- F4: `tests/cycle8/08-scratch-outages.sh` O6 (`native_gap_messages_total` +~native share, `ingest_gap_stream_messages_total` +102; stats has both).
- Regression: `03-endpoint-parity.sh`, `04-gate-a-counts.sh`, `05-bridge-restart-idempotency.sh`, `10-v1-api.sh` (stats shape gained `gap_stream_messages`), `12-security-logs.sh`, `14-rollout-rollback.sh`, `15-soak-install.sh`/`16-soak-final.sh` as scheduled.

## Latency fix 1.0.2 (finding F10: P p95 1.70 x L on identical data, facets 2.0 x R)

Versions: scte35-service 1.0.2 (chart 0.1.2). No change to responses (status, headers, bytes), to the HPA/PDB, to the readiness probe (`/healthz` while `config.legacyFallback` and `legacyUrl`, else `/readyz`),
to the legacy fallback path, or to the ingest (ingest, anti-entropy, purge and prune code and their fresh-connection-per-operation behaviour are untouched).

### Where the time went (local profile, mean ms per request, 240 rows of about 2.1 KB = 505 KB, 200 requests, 1.0.1)

| Stage (Q2 `since=1&until=fixed&limit=2000`) | 1.0.1 | 1.0.2 |
|---|---|---|
| connection (psycopg.connect: socket, start-up, `search_path`; closed after the request) | 1.5 | 0 (pooled, reused) |
| SQL + fetch of the rows | 1.9 | 1.0 (prepared after 5 uses) |
| row -> dict + `json.loads` of every `data` | 1.45 | 0 on a memo hit (0.33 for the hit path: lookups + join) |
| `json.dumps` of the list | 1.1 | 0 on a memo hit |
| HTTP handling (thread, parse, headers, one 505 KB send) | about 3.4 | about 2.9 (headers and body in one `send()`, TCP_NODELAY) |
| facets: connection / SQL / Python | 1.4 / 2.0 / 0.1 | 0 / 0.35 / 0.1 (`data` is no longer transferred for rows with exact derived columns) |

The monolith pays the same loads/dumps but has no connection, no socket hop to the database and no second copy of the rows. In the cluster the connection stage is the biggest item: TCP connect plus SCRAM authentication plus start-up
to CNPG over the pod network is several ms (here it is a Unix socket without authentication: 1.5 ms), which matches the +15-18 ms of F10 together with the ~3 ms of loads/dumps and the 3-statement round trips.

### What changed

1. Persistent read connections (`PgStore._read`): up to `SC_DB_POOL` (4) idle connections per API pod, most recently used first, dropped after `SC_DB_POOL_MAX_IDLE_S` (120 s) idle, TCP keepalives (30/5/3) and
   `tcp_user_timeout` 10 s so a vanished peer fails fast. A reused connection that is found broken is replaced once and the read repeated (reads only; a SQL error is not retried). Only the legacy GET reads and the `/v1` reads
   (events, event, facets) use it; `/readyz`, `stats`, every write, the ingest and the migrate Job still open a connection per operation, so outages are detected exactly as in 1.0.1 and a down database still surfaces as
   `psycopg.Error` (503 or the legacy fallback). `SC_DB_POOL=0` restores the old behaviour. Worst case 6 pods x 4 = 24 idle connections.
2. Row encode memo (`EncodeCache`, `SC_ENCODE_CACHE_MB` 16, 0 = off): `/api/scte35` without post filters builds the body from JSON fragments, memoised under the COMPLETE row tuple (id, ts, stream_id, command, event_id, pts_time,
   data). The fragment is a pure function of the key, so it cannot be stale: a deleted/purged/pruned row is simply not returned by the query, a replaced or re-ingested row has a different key. There is nothing to invalidate
   and no response is cached (errors are never memoised: a bad row raises before anything is stored). The list is the concatenation `[` + fragments joined by `,` + `]`, which is what `json.dumps(list, separators=(",", ":"))`
   produces. Requests with post filters (`pid`, `immediate`, `out_of_network`, `segmentation`, `crc_bad`) take the verbatim baseline loop as before. Limit semantics (limit 0, negative) are covered by tests. This was enough, so the
   optional short-TTL response cache (`cache.enabled`) was NOT built: it would add an invalidation problem for no measured need.
3. Facets (`/api/scte35/facets`, `/v1/scte35/facets`): `data` is selected only for rows whose derived columns are not exact (`CASE WHEN derived_exact THEN NULL ELSE data END`), the remaining Python is unchanged.
4. Response write: `_send` sends status line, headers and body in one `send()` (identical bytes) and `TCP_NODELAY` is set.
5. Chart: `SC_DB_POOL` and `SC_ENCODE_CACHE_MB` from `config.dbPool` (4) and `config.encodeCacheMb` (16); chart 0.1.2, appVersion 1.0.2.

### Before / after (tests/cycle8/bench_local.py, same machine, same data, 200 alternating requests each, one new HTTP connection per request, bodies byte-identical in every run)

PostgreSQL 16 (pgserver, Unix socket) and the baseline `ApiHandler` + SQLite `Store` in the same process, Python 3.15. Local numbers, NOT cluster numbers.

| Query | L p50 / p95 | P 1.0.1 p50 / p95 | P/L p95 | P 1.0.2 p50 / p95 | P/L p95 |
|---|---|---|---|---|---|
| Q2 `since=1&until=fixed&limit=2000` (505 KB) | 6.8 / 8.0 ms | 9.7 / 11.0 ms | 1.38 | 4.5 / 5.2 ms | 0.72 |
| Q2 `limit=2000` | 6.7 / 7.2 ms | 9.6 / 10.9 ms | 1.50 | 4.4 / 5.2 ms | 0.69 |
| facets | 3.4 / 3.7 ms | 5.0 / 5.6 ms | 1.51 | 1.3 / 1.6 ms | 0.45 |

Other runs (same bench): 1.0.1 P/L p95 1.37-1.51 over three runs; 1.0.2 0.69-0.76. With the memo off (`--cache-mb 0`, a cold or all-new set of rows) Q2 is 1.06-1.12 x L p95 and facets 0.46 (the pool and the single write alone);
with the pool off (`--pool 0`) and the memo on Q2 is 1.42. 2,500 rows (1.8 MB): L 42 / 58 ms, P 1.0.1 32 / 42 ms, P 1.0.2 13 / 16 ms.

### Expected effect in the cluster (honest)

- Removing the per-request connect (TCP + SCRAM + start-up + close, plus the three-statement facets on a fresh connection) should remove most of the +15-18 ms; the memo removes about 2.5 ms per 240 rows (more for more rows); the single send
  removes a syscall. Expected P p95 for the 554 KB query: roughly 25-30 ms against L 26 ms (P/L about 1.0-1.15), facets about 8-12 ms against R 14 ms. This is an estimate: the loopback/Unix-socket test cannot show the real connect cost,
  and the pool only helps while connections stay warm (at 1 request per few seconds the 120 s idle limit still keeps them). The first request after a rollout or a pod restart pays the connect and the memo fill once.
- The gate may still fail by a few ms if the network path to CNPG dominates; the next lever then is the response cache (not built) or accepting an absolute budget. The cluster tester must re-run `11b-timing-rounds.sh` (rounds, `--r` for R).
- Memory: the memo holds at most 16 MB (key text + fragment) per pod, within the 768 Mi limit.

### Local tests

`tests/cycle8/run-local.sh` (Python 3.15 venv, PostgreSQL 16 via pgserver): legacy-bridge 60, scte35-service 132 (113 earlier + 19 new in `tests/test_latency_fix.py`, including the 1,231-pair `test_handlers_match_legacy` unchanged and passing),
ts-analysis 186, `tests/cycle8` 36 (bridge end to end 16, helm 20): all OK. New tests: body equals the 1.0.1 serialisation for limits 2000/1/5/40/41/0/-1/-7/10000 and for all filter families; memo hit/miss counters, bound and LRU,
memo off; invalid stored JSON fails with the same exception as the baseline loop and is not memoised; ingest / purge / delete / prune / replaced row visible on the very next read (library and HTTP); pool reuse, size 0, idle expiry,
a backend killed with `pg_terminate_backend` is replaced transparently (one retry), SQL errors are not retried, database down still `psycopg.Error`, a connection left in a transaction is not pooled; GET/HEAD headers unchanged with the
single write; config switches.
