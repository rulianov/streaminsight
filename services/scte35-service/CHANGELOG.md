# Changelog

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
