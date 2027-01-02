# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- Incidents: channel problems that belong together are one incident, closed after 5 minutes of OK; `/api/incidents`. Closed ones are kept 90 days.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- No changes of its own; released with the product version.

## 2.3.0
- No changes of its own; released with the product version.

## 2.2.0
- `GET /api/alarms/episodes` and `/v1/alarms/episodes`: alarms as episodes (records at most 25 s apart) with viewer / monitor / technical class. No schema change.
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.1.0
- `GET /api/alarms/spans` (alarm bars). The alarm summary of long ranges is several times faster. No schema change.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit). The shared code moves from 0.16.0.

## 1.2.0 (release 1.2, 2026-11-22)
- `GET /v1/alarms/counts?sources=&from=&to=[&reasons=1]`: alarm counts per source, 15-minute bucket, code and priority (the monolith report
  rollup's GROUP BY), plus the input-state alarms report-service needs for outage reasons. New table `alarm_counts_15m` (schema step 2, expand
  only) snapshots the counts hourly before the prune, so reports cover 400 days (AL_COUNTS_RETENTION_DAYS) while alarm rows stay 30 days.

## 1.1.2
Same observability and budget changes as metrics-service 1.1.2 (docs/design/cycle14-fix-tg10.md section 2b): `http_503_total`, `http_503_seconds`, `http_503_by_reason_total{reason}`,
headers `X-SI-Handler-Ms` / `X-SI-Accept-Delay-Ms`, wait budget starting at accept(), /readyz ready while the pool is busy. Chart 0.2.2.

## 1.1.1
Cycle 14 fix round (G10 caps); evidence and deployer steps in docs/design/cycle14-fix-tg10.md.
- Pool (G10 b): `AL_DB_POOL_MAX_IDLE_S` (new, default 30; the pool used a fixed 120). psycopg_pool closes ONE idle connection per max_idle tick, so 3 -> 1 takes 2-3 ticks
  (up to 6 min at 120 s, more than the 150 s the gate waits).
- API (G10 a, hardening; the 1.1.0 figures already passed): a request's TOTAL wait for a pool connection is bounded by `AL_DB_POOL_TIMEOUT_S`; `AL_HTTP_BACKLOG` (128)
  sets the `listen()` backlog of the API and ingest HTTP servers (the Python default of 5 drops handshakes under 40 concurrent clients); `busy_503_seconds` timing.
- Behaviour, API and schema unchanged. Chart 0.2.1 (`database.poolMaxIdleSeconds`, `config.httpBacklog`).

## 1.1.0
- Cycle 14: hard PostgreSQL connection cap per pod. `AL_DB_POOL_MAX` (default 0 = unpooled, the 1.0.x behaviour; the chart sets 3 for the API and 2 for the
  ingest) switches `PgStore` to one bounded `psycopg_pool` pool per process (lazy, min 1, `max_idle` 120 s, `max_lifetime` 1800 s, `application_name`
  `alarm-service-api` / `-ingest`). `AL_DB_POOL_TIMEOUT_S` (5): a request that cannot get a connection in time answers **503 `{"error": "database busy; try again"}`
  with `Retry-After: 1`** (not the legacy fallback: busy is not down), counted in `alarms_api_db_pool_timeouts_total`.
- `AL_HTTP_MAX_INFLIGHT` (32): at most that many concurrent API requests per pod (health, readiness and metrics excepted); above it 503 + `Retry-After: 1` at once.
- Pool gauges `db_pool_size`, `db_pool_in_use`, `db_pool_waiting`. No schema change, no route change.

## 1.0.0
- First extraction (migration cycle 7) of the alarm read API of the monolith (baseline `1eab3b9`, v0.14.0): `GET /api/alarms/list|summary|timeline|facets`
  and `GET /api/alarms`, same JSON bytes, status codes and error texts (unit test `test_handlers_match_legacy` compares the baseline `ApiHandler` + `Store`
  on SQLite with this handler on PostgreSQL over a 100+ request matrix).
- Runs the **unmodified** `streamscope` code: `ApiHandler` is subclassed and `_alarm_report` is inherited; PostgreSQL text columns use collation "C" to
  reproduce SQLite BINARY ordering, bucket arithmetic truncates, ties are ordered explicitly.
- `alarm-service ingest`: one ordered JetStream consumer on `si.v1.alarm.>` applies `raised` and `sync` events in stream order; `last_seq` is stored in
  PostgreSQL in the same transaction as the rows. Upsert by legacy rowid with a `ts` guard (same `(id, ts)` is a no-op and keeps the ack state).
- Anti-entropy (every 60 s, or on a gap / stream reset / `POST /v1/admin/resync`): per-1,024-id-block digest request to legacy-bridge; the bridge answers
  with `si.v1.alarm.sync` messages that repair deletes, rowid reuse and lost messages.
- Additive `/v1`: list with keyset paging, stats, ack/unack (service-only: the monolith has no ack), purge of native rows, spreadsheet report (xlsx/xls/csv).
- DB-down fallback: `GET /api/alarms*` is forwarded to legacy-core (`X-SI-Upstream: legacy-core`) while `AL_LEGACY_FALLBACK=true` (default until cycle 16).
