# Cycle 9: metrics-service, implementation notes (coder)

Design: `docs/cycle9-metrics-service.md`. Shared-file edits for the main session: `docs/cycle9-shared-snippets.md` (nothing in it was applied or changed). Branch `cycle9-code`, baseline `1eab3b9`.

## 1. What exists

| Path | What |
|---|---|
| `services/metrics-service/` | 1.0.0. `src/metrics_service/`: `api.py` (handler subclassing the unmodified `ApiHandler`, four copied `do_GET` branches, `/v1/metrics/*`, admin), `manager.py` (`bitrate_history`, `_worker`, `srt_report` copied verbatim), `store.py` (PostgreSQL `StoreAdapter`, tiers, digests, purge), `live.py` (legacy-core / probe-gateway adapters), `applier.py` (write transaction, SRT accumulation), `ingest.py` (decoder, writer loop), `antientropy.py`, `partitions.py`, `rollup.py`, `nats_source.py`, `schema.py`, `spike.py` (S1/S2 command), `writer_app.py`, `__main__.py` (`api|writer|rollup|partitions|migrate`). `api/openapi.yaml`, `api/events/*`, Dockerfile, `prepare-context.sh`, `constraints.txt`, `VERSION`, `CHANGELOG.md`. |
| `services/legacy-bridge/` | 1.2.0. New `tstail.py` (`TsBridge`, digests, sync parts, resync queue/reply), `TsState` in `state.py`, `Config.ts_mode`, schemas `telemetry.{sample,pid,srt,sync}`, `resync.ts.request`. `tailer.py`, `tables.py`, `envelopes.py`, `resync.py` untouched. |
| `deploy/metrics-service/` | Chart 0.1.0: api Deployment + HPA 2..6 + PDB + Service, writer Deployment (no HPA, no KEDA), CronJobs rollup (*/5) and partitions (*/15), migrate hook Job, HTTPRoute (`route.enabled` default **false**), `db-init.sh`. |
| `deploy/legacy-bridge/` | Chart 0.3.0 (appVersion 1.2.0): values/doc only plus optional `config.tsStreamLimit`. The alarms and scte35 releases render exactly as before apart from version labels, image and `BRIDGE_VERSION` (tested against the previous chart from git). Third release: `--set nameOverride=legacy-bridge-metrics --set config.tables=metrics\,pid_metrics\,srt_metrics --set config.resyncSubject=si.v1.legacy.bridge.resync.metrics`. |
| `tests/cycle9/` | `run-local.sh`, `test_bridge_to_service.py`, `test_helm.py`; cluster gates for the tester (**written, not run**): `common.sh`, `scratch.sh`, `01`..`16`, `19`, `99`, `run-all.sh`, `07b-synthetic-2000.sh` (needs Q5 approval), `route-enable.sh` (needs Q2/Q3 approval), helpers `lib9.py`, `d_*.py`, `s_export.py`, `w_legacy.py`. |

User decisions applied: Q1 raw retention 8 days (`config.rawRetentionHours: 192`, one value for writer, API, CronJobs); Q4 one writer, no KEDA, no HPA (documented plan 4.2 change); Q6 three bridge releases. Q2, Q3, Q5 are cluster-stage and have guard scripts (`need_approval`).

## 2. Test results (local, 2026-11-07; PostgreSQL 17 on 127.0.0.1, Python 3.12, SQLite 3.43.2)

`MS_TEST_DB_URL=... tests/cycle9/run-local.sh`: legacy-bridge **85** tests OK (60 existing cycle 7/8 tests unchanged + 25 new ts-tail tests), metrics-service **70** OK, tests/cycle9 **19** OK (7 bridge-to-service end to end, 12 helm). Cycle 8 `test_bridge_to_service.py` (scte35 through the 1.2.0 bridge) still passes (16 OK).

Coverage that matters for parity:
- **Verbatim**: AST of `bitrate_history`, `_worker`, `srt_report` equals the baseline's; the `/srt`, `/series`, `/bitrates` branch bodies equal the baseline `do_GET` branches (`test_manager_verbatim.py`).
- **R against P over HTTP** (`test_parity.py`, 13 tests): the baseline `ApiHandler` + baseline manager methods + `Store` on SQLite against the metrics-service handler on PostgreSQL, same rows (3 h x 3 streams, gaps, NULL network columns, PID sets): status, `Content-Type` and body bytes identical for `/series` (random windows and buckets), `/bitrates` (stored and live branch, names/other_pids), `/srt` (with worker, errors), 14 `/api/metrics` variants incl. `limit=-1`, error texts, HEAD. Live adapters against a simulated legacy-core (= R) and probe-gateway: equal bytes.
- **Writer** (`test_applier.py`, `test_ingest_loop.py`): shadow/inactive/overlap/window/redelivery/rejects, rollback leaves memory untouched, two writers serialise, SRT accumulation of probe samples **bit-equal to `Store.srt_metric`** on 400 random points (random, non-dyadic floats), legacy SRT upsert only grows, sync replaces only the legacy range, dirty marks, stream reset/gap/outage recovery.
- **Bridge to service** (`tests/cycle9/test_bridge_to_service.py`, the real baseline `Store`): key sets and all values bit-equal to SQLite; open SRT minute equal; lost cursor republish changes nothing; `delete_stream_history`, `clean_database` (VACUUM) and phantom rows repaired through the real request/sync protocol; probe rows untouched; publish failure loses nothing.
- **Tiers** (`test_tiers.py`): a rollup minute equals the aggregate of its raw rows (bit-equal), dirty recompute, partitions create/drop/raw_floor, windows below the floor answered from rollups with `X-SI-Approximate: rollup-1m` and equal to the raw answer for minute-aligned steps.
- Throughput (informal, local PG with `fsync=off`): decode + apply 20,000 probe-shaped messages of 2,000 sources in 1.5 s (about 13,600 msg/s); decode alone 137,000 msg/s. The cluster figure is gate G9.

## 3. Spikes

- **S2 (pid order)**: PostgreSQL `GROUP BY 1, pid ORDER BY 1, pid` returns PIDs ascending inside every bucket (60/120/2880); identical bytes to the baseline `Store.pid_rows` in `test_spike.py` and in the `python -m metrics_service.spike` run on a local SQLite.
- **S1 (float order)**: PostgreSQL `avg(x ORDER BY ts)`, `sum(x ORDER BY ts)` equal the plain left-to-right running sum (checked bit for bit against a Python loop for 6 bucket sizes on 7,200 random non-dyadic floats; this is the SQLite 3.40.1 algorithm). **Finding**: the local SQLite 3.43.2 sums with compensation (`sum(1e16, 1, -1e16)` = 1.0), and on random floats its `/series`, `/bitrates` and `pid_rows` bytes differ from PostgreSQL's in the last digits (`metric_series` b=4..2880, `bitrate_series` b>=60, `pid_rows` b=2880). Any SQLite >= 3.43 on the legacy side would therefore break byte parity for AVG/float SUM. The staging bridge image reports 3.40.1 (design); **the legacy-core image's own SQLite must be confirmed** (`01-preconditions.sh` checks the bridge-side version, `02-spikes.sh` runs the spike on the real rows). If S1 fails in the cluster: switch the affected aggregates to Python accumulation in `ts` order (compensated like the legacy version), cost: slower 7-day windows. The local parity tests use multiples of 1/64 so that every algorithm is exact; they prove the SQL, S1 proves the arithmetic.

## 4. Choices and deviations from the design text (all small; none changes a gate)

1. `srt_metrics`: the minute that contains `window_start_ts` is published whole (floor aligned to the minute), the writer drops legacy srt rows only below that floor. Design said `ts >= window_start_ts`.
2. One KV key per table (`metrics`, `pid_metrics`, `srt_metrics`) with its own CAS; the cursor map is part of the value. At 2,000 streams the value grows to about 90 KB and is rewritten every pass: acceptable for staging, a known limit for the scale-out step.
3. The anti-entropy hash is `CAST(ts*1e6 AS INTEGER) % 1000000007` (pid tables: `* 16384 + pid % 16384`, srt: `+ samples`) to stay far below int64 overflow over a 1 h block; `sum(DISTINCT ...)`. SQLite and PostgreSQL agree (tested on random data incl. after deletes).
4. Bridge reply to a resync request carries the table's `window_start_ts`; the writer stores it in `meta.window_start_ts` per table and filters stale legacy rows with it (cached 5 s).
5. Legacy worker existence: legacy lists a source without a worker as a synthetic item without `pid_names`; the adapter treats that as "no worker" (stored branch, as legacy). A live answer with `resolution_s != 1` yields an empty live part (the copied manager then fills 1 s rows from storage). The live slice is requested with `since = max(now - seconds, now - 3595)`: legacy answers from memory only for `since >= now - 3600`, so the oldest few seconds of a window that starts within 5 s of the one-hour limit come from storage instead (same family as P-D2).
6. `X-SI-Approximate` is set only when rollup rows were actually merged (a window below `raw_floor` that predates the system returns the exact raw answer and no header). The bucket that contains the floor is the only merged one; every bucket above it is the exact raw answer. Rollup minutes are assigned to the bucket that contains their start; the boundary minutes of the window are included whole.
7. `GET /api/metrics`: the branch is copied for table `metrics` only (the `analyses` post-processing is irrelevant); a negative `limit` means "no limit" as in SQLite (PostgreSQL would error).
8. The synthetic load generator is `tests/cycle9/d_synth.py` (there is no `services/si-loadgen` in this branch).
9. The writer creates raw partitions on demand inside the retention window (not only the current/next ones), so anti-entropy and late legacy rows do not need the CronJob; rows outside it are rejected and counted (`rows_rejected_total{reason="out_of_range"}`).
10. Legacy-to-probe flip: a probe sample from a new `boot` within 0.5 s of the newest stored `ts` of any origin is dropped (design rule applied literally); cycle 13 may want to tighten it.

## 5. Tester notes

- Local: `MS_TEST_DB_URL=postgresql://... tests/cycle9/run-local.sh` (needs Python >= 3.11, the packages of `constraints.txt`, PyYAML, helm). The bridge suite runs without PostgreSQL.
- Cluster order: `tests/cycle9/run-all.sh` (01 preconditions, 02 spikes, 15 soak install, 03..14, 19; 16 after 24 h; 99 cleanup). Gate map: G1 01, G2 02, G3 04 (+16), G4-G6/G17 05, G7 06, G8 04 + scratch cases via `d_synth.py cases`, G9 07 (real) and 07b (synthetic, **Q5 approval**), G10/G11 08, G12 09, G13 10, G14 11, G15 12, G16 13.
- Not covered by the unit tests (needs a real nats-server): `nats_source.py`, `nats_io.py` subscriptions, KV CAS. The scratch pipeline (03) is the first run against NATS.
- Build: `services/metrics-service/prepare-context.sh && deploy/kaniko/build.sh metrics-service build-context/metrics-service 1.0.0-<sha7>` and the same for `services/legacy-bridge` (1.2.0). ECR repository `streaminsight/metrics-service` must exist.
- `deploy/metrics-service/db-init.sh` is the scte35 script parametrised (`DB=metrics ROLE=metrics APP_SECRET=metrics-service-db`); the managed-role edit is in the snippets file (main session).

## 6. Open issues

1. **S1 in the cluster** (section 3): legacy-core's SQLite version decides whether byte parity holds for float aggregates.
2. Writer throughput at 2,000 sources is measured only locally; G9 (Q5) decides.
3. The `/v1/metrics/stats` row counts are `reltuples` estimates (0 until ANALYZE); exact counts would scan the tables.
4. The KV cursor value of the bridge grows with the number of streams (item 2 in section 4).
5. The anti-entropy "all blocks" rotation visits one (table, stream) at most every `max(10 s, 3600 s / pairs)`; at 2,000 sources a full pass takes about 5 hours, not 1.
6. Compensated summation in SQLite >= 3.43 also affects `Store.srt_history`/`pid_rows` parity (same S1 outcome).

## 7. Release 1.0.1: defects D1 and D2 of the cluster test (docs/cycle9-test-results.md)

**D1 (blocking), cause and fix.** `Applier._sync` marks the minutes of a repaired block dirty when a `metrics` sync part has `lo` below the rollup watermark. The statement used
`generate_series(float8, float8, 60)`; PostgreSQL only has integer, bigint and numeric forms, so the first such message failed with `UndefinedFunction` on every attempt. Now it
runs `generate_series(floor(lo/60)::bigint, floor((hi-0.000001)/60)::bigint)` and inserts `(i*60)::float8`: the same minutes (`floor(x/60)*60` for the range `[lo, hi)`), the same
float8 keys in `rollup_dirty` (`minute` is float8, an integer-valued float8 is exact), no change to the float summation order (the rollup SQL is untouched, `ORDER BY ts` stays).
All other SQL was reviewed for float/int mismatches: this was the only `generate_series` in the service; `floor(ts / 60) * 60`, `%(b)s::float8` and the `::bigint` casts elsewhere are typed correctly.
Test: `tests/test_applier.py::test_sync_below_the_rollup_watermark_marks_minutes_dirty_and_rollup_recomputes` (rows missing in PG for rolled-up minutes, repaired by a sync part, `rollup.run` recomputes 20 -> 40 rows per
minute; a non-aligned `[lo, hi)` too) fails with the exact PostgreSQL error on 1.0.0 and passes now. Cluster gate: `tests/cycle9/09-failures.sh` case 5b.

**Poison messages (writer liveness).** Before: any non-data error (`ProgrammingError`, a bug) was treated like an outage: `ingest.db_error`, resubscribe from the same sequence, forever; liveness killed the pod.
Now `Ingest._apply_guarded` counts consecutive failures per (first sequence of the batch, exception class); connectivity errors (OperationalError incl. deadlock/serialization, InterfaceError, pool timeouts, OSError) are
never counted and always retried, so an outage cannot park anything. After `MS_POISON_MAX_ATTEMPTS` (default 5; the backoff makes this about 15 s) the batch is applied op by op; an op that still fails is written to
`dead_letter` (seq, op, source_id, error, attempts, payload jsonb) in its own transaction, the cursor advances past it in the next batch transaction, the others are applied normally. Chosen over "skip and only log"
because the payload is kept for replay and counted. Over "stop the writer" because a stopped writer loses every later row (the TELEMETRY window is 2 h).
Data loss is explicit: `dead_letter_total` / `dead_letter_rows` metrics, a `ingest.dead_letter` error log line with the error, and `/v1/metrics/stats` `ingest.dead_letter {count,last_seq}` with
`ingest.status = "degraded"` (the scripts that require `status == "ok"`, the soak among them, fail while a dead letter exists). A parked sync part is not a permanent loss: its block still differs, so anti-entropy re-requests it; a parked
probe sample is lost (the row is in the table payload). After inspection clear with `DELETE FROM dead_letter` (status returns to `ok` within 5 s). If no single op reproduces the failure (it needed the batch context) nothing is parked and the
ops applied one by one count as progress. Tests: `test_ingest_loop.py` (poison op parked, 19 of 20 rows stored, last_seq 20; a 15-failure outage parks nothing; status carries the dead-letter count). The table is additive in the schema
(`CREATE TABLE IF NOT EXISTS`, applied by the migrate Job on `helm upgrade`); a writer on an older schema logs the parked op and counts it from the in-process counter.

**D2 (low), analysis.** Legacy builds the stored fill with `Store.bitrate_series(..., 1)`: `CAST(ts/1 AS INTEGER)*1`, an integer `t` with no fraction, and the live samples keep the receiver's `round(t, 3)`;
`HistoryManager.bitrate_history` is the verbatim baseline method and `PgStore.bitrate_series` returns `floor(ts/1)::bigint * 1` (a Python int), so the stored fill is `int` in both. I could not reproduce a fractional first stored-fill
`t` in P: two pinned tests (`test_parity.py::test_bitrates_stored_fill_at_the_junction_has_integer_t_like_legacy`, `test_api.py::test_live_junction_after_a_receiver_restart_through_the_adapter_equals_legacy`; live history
starting mid-window with millisecond `t`, fractional raw `ts`, 12 random junctions x windows 300/600/1800 s, direct worker and through the HTTP legacy adapter) are byte-equal with the baseline and assert `int` stored-fill `t`.
A fractional `t` at the head of the answer is a LIVE sample (the stand-in's history stores `round(t, 3)`), so the observation is consistent with P holding one live head sample where R has one more stored row in front of it
(the d_parity check reports a symmetric difference of 1 `t` and the 600 s case differs by one sample in count): a one-row difference of the stored rows at the live/stored junction rather than a type difference. That points at the stand-in
data or at the ingest of the newest rows at that second (`ts <= start - 0.5`), not at the query code. No service code was changed for D2; to settle it the tester should capture both JSON bodies (first 3 samples) on a repeat of 06 (b)
and `SELECT ts FROM samples_1s` / `SELECT ts FROM metrics` around that second on both sides.
