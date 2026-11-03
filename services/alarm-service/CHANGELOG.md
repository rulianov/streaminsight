# Changelog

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
