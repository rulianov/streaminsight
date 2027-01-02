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
- Ad marker supervision: optional alarms for no marker for N hours, a break that does not return, or runs too long; off by default.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- No changes of its own; released with the product version.

## 2.3.0
- No changes of its own; released with the product version.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit). The shared code moves from 0.16.0.

## 1.1.0 (release 1.2, 2026-11-22)
- `GET /v1/scte35/counts?sources=&from=&to=`: live SCTE-35 events per source, 15-minute bucket and command. New table `scte35_counts_15m`
  (schema step 2, expand only), snapshotted hourly before the prune (SC_COUNTS_RETENTION_DAYS 400).

### also in 1.1.0: cycle 23 W3; version assigned at merge
- `/api/scte35` follows the monolith: `fields=summary` (flat rows from the vendored `streamscope.psi.scte35_brief`, `brief_vendored.py`, generated
  by `tools/vendor_brief.py`), `X-SI-Truncated: 1` when the 50,000-candidate post-filter scan did not fill `limit`, and `out_of_network` filters on
  the A12 direction (a time_signal's segmentation start/end type). New `GET /api/scte35/{id}`. Facets count PIDs and segmentation types over all
  rows (U6). JSON bodies over 32 KiB are gzipped when `Accept-Encoding` allows it. No schema change: schema v1 already has the
  `(ts DESC, id)`, `(stream_id, ts DESC, id)` and `(command, ts DESC, id)` indexes the monolith gained in this cycle.

## 1.0.2
- Latency fix for cycle 8 finding F10 (P p95 1.70 x L p95 on identical data; docs/design/cycle8-fixes.md, section "Latency fix 1.0.2"). Response bytes, status
  codes and headers are unchanged (parity test over 1,231 request pairs). (1) The read paths of the API (`/api/scte35`, `/api/scte35/facets`, `/v1`
  events, event, facets) use a small pool of persistent PostgreSQL connections instead of a TCP connect, authentication and `search_path` start-up per
  request (`SC_DB_POOL`, default 4 idle connections per pod, 0 = old behaviour; idle connections expire after `SC_DB_POOL_MAX_IDLE_S`, default 120; TCP
  keepalives and `tcp_user_timeout` 10 s). A pooled connection found broken is replaced once and the read repeated; `/readyz`, ingest, anti-entropy,
  purge, prune and stats keep using a fresh connection per operation, and a database outage still ends in `psycopg.Error` (503 / legacy fallback).
  (2) `/api/scte35` without post filters builds the body from per-row JSON fragments memoised by the complete row (`SC_ENCODE_CACHE_MB`, default 16,
  0 = off): the key contains every column, so a delete, purge, replace or re-ingest can never be served stale and no invalidation exists. Post-filter
  queries and errors take the verbatim loop. (3) Facets no longer transfer `data` of rows whose derived columns are exact. (4) Headers and body leave in
  one send() with TCP_NODELAY. Chart 0.1.2 passes `SC_DB_POOL` and `SC_ENCODE_CACHE_MB` (`config.dbPool`, `config.encodeCacheMb`).

## 1.0.1
- Cycle 8 fixes (docs/design/cycle8-fixes.md). F1: an `ON CONFLICT (event_uuid)` hit whose stored row differs (data, stream_id, ts, path) is counted in
  `scte35_ingest_conflicting_duplicates_total` and logged as `ingest.conflicting_duplicate` (warning); an identical redelivery stays a silent no-op
  (`rows_noop_total`). F3: `/v1/scte35/stats` `ingest_lag_s` grows with the age of a stale ingest status; `scte35_ingest_lag_seconds` no longer freezes
  while the ingest cannot fetch or apply. F4: `native_gap_messages_total` is now an estimate of the native share of the evicted range (filter share of the
  retained stream x native share of the stored rows); the raw sequence range is `ingest_gap_stream_messages_total` (stats: `gap_stream_messages`).
  Chart 0.1.1: the API readinessProbe is `/healthz` while `config.legacyFallback` is true and `legacyUrl` is set (F2), else `/readyz` as before.

## 1.0.0
- First extraction (migration cycle 8) of the SCTE-35 read API of the monolith (baseline `1eab3b9`, v0.14.0): `GET /api/scte35` and
  `GET /api/scte35/facets`, same JSON bytes, status codes and error texts (unit test `test_handlers_match_legacy` compares the baseline `ApiHandler` +
  `Store` on SQLite with this handler on PostgreSQL over a matrix of more than 1,200 requests: every filter alone and combined, limits including
  negative/zero/huge, NaN and infinities, NUL, ASCII case folding of `q`, equal-`ts` ties, facet tie order, event ids beyond 64 bits).
- Runs the **unmodified** `streamscope` code: `ApiHandler` is subclassed and the post-filter loop and the `Counter` code of `Store.scte35_list` /
  `scte35_facets` are the baseline's own (`Store._scte_labels` is called, not copied). PostgreSQL text columns use collation "C" (SQLite BINARY
  order); `data` is stored as the exact legacy text; ties are ordered explicitly.
- `scte35-service ingest`: one ordered JetStream consumer on `si.v1.scte35.>` applies `event` and `sync` messages in stream order; `last_seq` is stored
  in PostgreSQL in the same transaction as the rows. Three producers share the subject (legacy-bridge rows, ts-analysis file events, reserved probe
  events), classified by `legacy_id` / `analysis_id` and cross-checked with `producer`; poison messages are counted and skipped, and a row the
  database refuses is skipped without stalling the stream. Native rows get ids from 1,000,000,000 and are deduplicated on the envelope id.
  First start replays the retained stream (`SC_INGEST_START=new` skips it).
- Anti-entropy (every 60 s, or on a gap / stream reset / `POST /v1/admin/resync`) over legacy rows only; native rows are never part of the digest.
- Additive `/v1/scte35`: events (strict validation, keyset paging, filters on derived columns), event by id, windowed facets, stats, admin resync and
  purge of native rows (the owner contract of the history fan-out).
- DB-down fallback: `GET /api/scte35*` is forwarded to legacy-core (`X-SI-Upstream: legacy-core`, `X-SI-Partial: scte35-native`) while
  `SC_LEGACY_FALLBACK=true` (default until cycle 16); `/v1` answers 503.
