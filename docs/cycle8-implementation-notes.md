# Cycle 8: implementation notes (coder)

Design: `docs/cycle8-scte35-service.md`. This file records what the code does that the design left open, the deviations, and what the local
tests do not cover. Shared-file changes are in `docs/cycle8-shared-snippets.md`.

## What was built

| Piece | Where | Version |
|---|---|---|
| scte35-service (API, ingest, migrate) | `services/scte35-service/`, `deploy/scte35-service/` | 1.0.0 (chart 0.1.0) |
| legacy-bridge `scte35` table spec, `nameOverride` | `services/legacy-bridge/`, `deploy/legacy-bridge/` | 1.1.0 (chart 0.2.0) |
| ts-analysis `TA_DB_OWNERS` purge fan-out | `services/ts-analysis/`, `deploy/ts-analysis/` | 1.1.0 (chart 0.2.0) |
| local tests | `services/*/tests/`, `tests/cycle8/` | |

## Local tests (all pass; PostgreSQL 16 from `pgserver`, SQLite 3.54.1, Python 3.15 venv)

| Suite | Tests | Notes |
|---|---|---|
| `services/scte35-service/tests` | 109 | includes `test_handlers_match_legacy`: **1,231 request pairs** against the baseline `ApiHandler` + `Store` on SQLite |
| `services/legacy-bridge/tests` | 58 | the 45 cycle 7 tests (one renamed: `test_alarms_and_scte35_are_bridged_since_cycle_8`) + 13 new |
| `services/ts-analysis/tests` | 182 | the 156 existing + 26 new (`OwnerFanoutTests`, 13 per store kind) |
| `tests/cycle8/test_bridge_to_service.py` | 16 | real baseline `Store` writer -> bridge -> decode/apply on PostgreSQL |
| `tests/cycle8/test_helm.py` | 19 | `helm lint/template`, alarm release diff against the 1.0.0 chart from git (`bb3b1c5`) |
| cycle 7 (`alarm-service` 85, `tests/cycle7/test_bridge*` 9) | unchanged | re-run: still pass |

Run: `SC_TEST_DB_URL=postgresql://... tests/cycle8/run-local.sh` (needs the packages on `PYTHONPATH`, PyYAML, `helm`).

### Parity matrix (what `test_handlers_match_legacy` pins)

Every filter alone and combined (450 seeded random combinations), `since`/`until` (NaN, infinities, `1e400`, whitespace, `0x10`, `1_000`, Arabic digits,
empty), `stream_id`/`command` (case variants, empty, non-ASCII, quotes), `event_id` (present values, 0, negative, 2^33, 2^63-1, -2^63, `" 7"`, `7.0`),
`event_id` beyond 64 bits (both sides drop the connection, also together with `since=nan`), `pid` post filter (valid, garbage with and without a
candidate row), `immediate`/`out_of_network`/`crc_bad` with valid and invalid values, `segmentation` (case, spaces, `0x`, non-ASCII, `%`, `_`, `\`),
`q` (ASCII case folding, `%`, `_`, `\`, quotes, non-ASCII, Kelvin sign, 300 characters, NUL, patterns of 49,990-50,001 bytes), NUL in other strings,
`limit` -1/-2/0/1/2/7/50/2000/10000/10001/99999/abc/empty/` 5`/`5.0`/`+3`/int64 edges/beyond int64 (plain and in post mode, 10 filter variants each),
the post-mode `limit=0` single row, equal-`ts` ties (pairs of equal timestamps, with and without `stream_id`, with `pid`), facet tie order
(equal counts, case-differing and non-ASCII names), HEAD, error texts, unknown subpaths (404), POST/DELETE (404 JSON), PUT/PATCH/OPTIONS (501), and
odd data: float/string/bool/huge `pid` (including the `sorted()` TypeError that drops the connection on both sides), a non-dict descriptor
(AttributeError on both sides), `detail` that is not a dict, NUL in a label, Unicode everywhere, SQLite column affinity (`7.0`, `'12'`, NULL).
The tests were mutation-checked: reversing the facet tie order or the list tie order makes them fail.

## Findings that changed the code (measured against the baseline, not in the design)

1. **`q` containing NUL**: SQLite reads the LIKE pattern as a C string, so it ends at the first NUL (`q=%00` matches every row, `q=CUEI%00` means
   `%CUEI`). The design guessed "matches nothing" ([inferred]). `PgStore.scte35_list` truncates the pattern at the first NUL, as SQLite does. NUL in
   `stream_id`, `command` and `segmentation` does match nothing, as designed.
2. **LIKE patterns longer than 50,000 bytes** raise `sqlite3.OperationalError` in the monolith (not in the caught tuple: the connection drops). The service
   raises a `RuntimeError` for the same case, so it drops too (the length is measured on the escaped pattern including the two `%`).
3. The measured SQLite tie behaviour of the design (3.40.1 / 3.43.2) also holds on **3.54.1** (local), for both list and facet ties.

## Decisions on points the design left open

- **No outbox in scte35-service** (the design lists none; alarm-service's outbox publishes `recorded`/`acked`, which have no SCTE-35 counterpart in cycle 8).
- **Poison rows that PostgreSQL refuses** (for example a `UNIQUE (event_uuid)` clash, NUL in a text, a lone surrogate): `decode` rejects NUL/non-UTF-8 text
  up front; anything the database still refuses makes `Ingest._apply` retry the batch op by op and skip the failing op (`scte35_events_rejected_total`,
  log `ingest.bad_event`), so one bad row can never stall the cursor.
- **`ingest.gap` on a fresh start** (`last_seq = 0`, stream trimmed) is not a gap and does not count native messages as lost; only a stored cursor that
  is behind `first_seq` does (`native_gap_messages_total`, log `ingest.native_gap`, also in `/v1/scte35/stats`).
- **`SC_INGEST_START=new`** only applies while the stored cursor is 0 (first start); afterwards the ingest always resumes. Chart value `config.ingestStart`.
- **Legacy rows with non-conforming `event_id`/`pts_time`** (a REAL like 7.5, a text) are stored as NULL with `scte35_affinity_mismatch_total` and a warning
  (a `bigint` column cannot hold them); native rows follow SQLite INTEGER/TEXT affinity (`7.0 -> 7`, `"12" -> 12`, `True -> 1`, `command=5 -> "5"`).
- **Derived columns**: `pid` is stored only when it is a plain int within int32, otherwise `derived_exact = false` and the facets parse `data` (the output is
  identical either way). A `detail` that is not an object leaves `splice_immediate`/`out_of_network` NULL.
- **`purge` `before_ts`** compares `ts` (as alarm-service). File events are inserted when the analysis ends with `ts` in the past, so a file row inserted
  after the fan-out request started but stamped before it would also be purged; ts-analysis refuses `scope=all` while analyses run, which closes the window.
- **`scope=analysis`** purge deletes native rows by `analysis_id` (the legacy facade never sends it).
- **`/v1/scte35/events` `segmentation`** uses PostgreSQL `lower()` on the stored labels (locale dependent for non-ASCII); the legacy endpoint keeps Python `str.lower`.
- **Bridge**: the `ts` guard / tail logic is untouched. `Config.kv_key` and the default resync subject follow the table name; `bridge_bad_rows_total` counts rows whose
  `data` is not JSON (published with `event: null` and `data_text`).
- **Charts**: `deploy/legacy-bridge` is 0.2.0 / app 1.1.0 and `deploy/ts-analysis` is 0.2.0 / app 1.1.0. The alarm bridge release rendered with the new chart differs from
  the 1.0.0 chart only in `app.kubernetes.io/version` and `BRIDGE_VERSION` (both derive from `appVersion`; verified by `test_helm`). **Do not upgrade the alarm release during its soak**; the
  object names, selectors and every other field are identical, so a later upgrade only changes the image and these two values.

## Not covered locally (for the cluster tester / deployer)

- The real `nats-py` wiring of `NatsSource` (ordered consumer from `by_start_sequence`, `consumer_info` pending count, core request-reply) and the
  bridge's `NatsIO`/KV CAS: unit tests use in-memory doubles (as in cycle 7). Gate A, restarts, NATS outage, stream gap (10.8, 10.9) cover them.
- The ts-analysis outbox -> `EVENTS` -> scte35-service path with a real analysis (the native shape is covered by the decoder and the consumer schema test).
- Read-only mount behaviour of the second bridge on the SQLite WAL (cycle 7 T0 cluster step is unchanged; only a second reader is added), `bridge_read_txn_seconds` and the legacy `/api/health` impact (10.7).
- HPA, rolling updates, PDB, CNPG role/Secrets/`db-init.sh` against the real cluster (the script is only syntax-checked and run with `DRY_RUN=1`), the gateway route and the browser pass of the SCTE-35 tab.
- Python 3.12 (the image) instead of the 3.15 test venv; PostgreSQL 16.2 (pgserver) instead of the CNPG version; SQLite 3.54.1 instead of legacy-core's 3.40.1 (the design measured the tie behaviour on both).
- Real staging data: the 638-row fixture of the design was not available offline; the test data is synthetic (shaped like `Analyzer._scte35` events, with ties, mixed-case ids, odd rows).
- `ts-analysis 1.1.0` against a real scte35-service (the stub owner in the unit tests follows the `/v1/admin/purge` contract).
