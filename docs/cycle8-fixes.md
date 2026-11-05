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
