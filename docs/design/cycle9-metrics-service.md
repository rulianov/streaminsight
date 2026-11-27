# Cycle 9: metrics-service, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (unmodified `streamscope`). Parent plan: `docs/migration-plan.md` cycle 9, sections 4.2-4.4, 6.1-6.4, 9.0.
Patterns reused, with only the differences described here:
- `docs/design/cycle7-bridge-alarms.md`: read-only SQLite tailer in its own pod, KV cursor with CAS, ordered ingest with the cursor in PostgreSQL (`FOR UPDATE`), anti-entropy, DB-down fallback, `/v1/admin/purge`, Helm layout, tester harness. Cycle 7 section 6 reserved the metric subjects; this design fixes them and changes one reservation (8.2).
- `docs/design/cycle8-scte35-service.md`: verbatim copy of the baseline handler branches, a `StoreAdapter` that runs the SQL in PostgreSQL and returns rows in legacy order, reference model **R** for parity, consumer schema as `oneOf` of producer shapes.
- `docs/design/cycle12-probe-worker.md` 3.1: the probe telemetry contract (`row`, `srt`, `pid`, `shadow`, `active`, `boot`, `seq`).

This cycle delivers **one new service and one release of an existing one**:
- **`metrics-service`** 1.0.0 (new, one image): Deployments `metrics-service-writer` and `metrics-service-api`, CronJobs `metrics-service-partitions` and `metrics-service-rollup`, migrate hook Job. Owns database `metrics`.
- **`legacy-bridge` 1.2.0**: a `ts`-tail mode for `metrics`, `pid_metrics`, `srt_metrics`, deployed as a third release `legacy-bridge-metrics` (one process, three tables). The alarm and scte35 releases are not upgraded.

Out of scope (owned elsewhere): KV `SOURCE_STATE` and input-down (cycle 10); who holds `active`, rollouts, cutover per source (cycle 13); host metrics (cycle 15); `/pidstats` and thumbnails (probe-gateway, cycle 11/12).

Inputs checked (2026-11-07, all read-only):
- `src/streamscope/store.py` 12-207 (schema, `metric`, `pid_metrics`, `metric_series`, `srt_metric`, `srt_history`, `bitrate_series`, `pid_rows`), 378-476 (`clean_database`, `delete_stream_history`, `rows`), 707-721 (`prune`); `monitor.py` 75 (`HISTORY_SECONDS`), 304-335 (`condense_pids`), 980-1036 (`_history`, per-minute PID rows, worker `bitrate_history`), 1072-1093 (`srt_report`, `clear_history`), 1673 (`pid_names` in state), 2123-2193 (manager `bitrate_history`, `srt_report`); `receiver.py` 427-458; `srtstats.py` 95-175; `app.py` 28-33 (`history_window`), 92-97 (`_json`), 208-253, 795 (prune at shutdown only); `static/app.js` 561-571, 897, 916-935; `static/index.html` 109-117, 1260.
- `services/probe-gateway` (`api.py` header, `api/openapi.yaml`, `api/probe-cmd.schema.json`), `deploy/probe-gateway/values.yaml` (`historyUrl`), `deploy/probe-gateway/templates/httproute.yaml`, `services/probe-worker/api/events/telemetry.{sample,pid}.schema.json`, `deploy/platform/{cnpg/cluster.yaml,nats/streams.yaml,nats/values.yaml,versions.env}`.
- Cluster: PVCs, pods, `kubectl top`; `psql` database sizes (all < 25 MB); `nats stream info TELEMETRY` (95,040 msgs / 118 MiB / 2 h, 0 consumers, 26 subjects); node root disk **107 GB, 87 GB free** (plan 6.4 says 54/37 GB: the disk was grown); 88 CPU, 61 GiB.
- Staging legacy SQLite, through the alarm bridge pod (`mode=ro`, `query_only`, short transactions): SQLite **3.40.1**; 13 stream ids; window since 2026-11-02; **46,746 metric rows/h** (0.999 Hz per input), **7,669 pid rows/h**, **420 srt rows/h** (7 SRT/RIST inputs); insert age of the newest row 0.2-1.0 s; 0 duplicate `(stream_id, ts)` in 24 h; loose index scan for the stream list 0.6 ms; `pid_rows` returns PIDs ascending within a bucket (0 violations at buckets 60/120/2880 over 24 h); an 8-day `(hour)` digest of one stream costs 0.35 s.
- Staging gateway (GET): `/bitrates?seconds=3600` 11.9 KB (stored branch, see 1.3), `seconds=86400` 139 KB / 0.83 s, `/series?seconds=86400` 398 KB / 1.47 s, `/srt?seconds=900` 6.1 KB; `/api/status` items carry `pid_names`.
- `chat.json`: access was denied by a permission rule; nothing from it is used (the code is the source of truth).

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| Endpoints | Legacy: `GET /api/streams/{id}/bitrates`, `/srt`, `/series`, `GET /api/metrics`. Additive `/v1/metrics/sources/{id}/series`, `/v1/metrics/stats`, `/v1/admin/{purge,resync}`. `/pidstats` stays with probe-gateway (pure live data). | `app.py:208-253`; Appendix A |
| Parity technique | Subclass the baseline `ApiHandler`, copy the four `do_GET` branches and `history_window` verbatim; copy `MonitorManager.bitrate_history` and `srt_report` verbatim onto a `HistoryManager` whose `store` is a `StoreAdapter` (PostgreSQL) and whose `workers` are **live adapters** (1.3). | Same as cycles 8 and 12. Output depends on Python dict order, `round()`, `condense_pids` and float summation order; copying is the only way to be byte-identical |
| Float exactness | Order-sensitive aggregates (`AVG`, float `SUM`) run as `avg(x ORDER BY ts)`; integer sums are cast to `bigint`; JSON types match SQLite affinities (2.4). | PG feeds rows to an aggregate in unspecified order unless the call has an `ORDER BY` ([PG 4.2.7](https://www.postgresql.org/docs/17/sql-expressions.html#SYNTAX-AGGREGATES)). PG `avg(float8)` keeps a plain running sum and divides by N, as SQLite 3.40.1 does [unverified for both; gate G2 proves it bit for bit]. SQLite later moved to compensated summation [single source: model knowledge, the changelog fetch did not confirm the version], so G2 also pins the legacy-core SQLite version |
| Raw and rollups | `samples_1s` (hourly partitions, **raw kept 8 days** at staging), `samples_1m` (daily, 30 d), `pid_1m` and `srt_1m` (legacy's own minute tables, daily, 30 d). Queries use raw whenever the window is inside raw retention (exact); older parts use `samples_1m` and set `X-SI-Approximate: rollup-1m`. | `/series` buckets are `int(window/900)` seconds (4, 24, 96, 672 s for the presets), so only 1 s rows reproduce them. 8 days covers every preset up to 7 d exactly. 30 days of raw at 13 sources is about 12.5 GB: open question 1 |
| Writer | **One active ordered consumer** over `si.v1.telemetry.>`, cursor (`last_seq`) in PostgreSQL in the same transaction as the rows, batches of up to 1,000 messages or 100 ms, `COPY` into a temp table then `INSERT ... ON CONFLICT DO NOTHING`. A second replica during a rollout waits on the `FOR UPDATE` row lock. | Cycle 7 pattern (passed 24 h soak). Per-source order is required by the SRT minute accumulation (2.3). Estimated capacity of one Python writer is well above 2,000 msg/s [unverified; gate G9] |
| Autoscaling | Writer: **no HPA, no KEDA** (1 replica). API: HPA on CPU 2..6. Partition token as the documented next step (7). | Writer load follows the enabled-source count, not bursts; there is nothing to scale to zero. Lag-driven scaling would add replicas when PostgreSQL is the bottleneck. KEDA's JetStream scaler reads the lag of a named consumer ([KEDA](https://keda.sh/docs/2.18/scalers/nats-jetstream/)); an ordered consumer is ephemeral. Change to plan 4.2 row 5 |
| Shadow and active | Skip `Si-Shadow: true` (header, no JSON decode) and `data.shadow`; skip probe messages with `active=false`; insert with `ON CONFLICT (source_key, ts) DO NOTHING`; drop a probe sample from a new `boot` that lands within 0.5 s of the last stored `ts` (handover overlap). | Cycle 12 contract 3.1. Cycle 13 owns who is active; this service only filters |
| Legacy input | `legacy-bridge` 1.2.0 tails the three tables **by `ts` per stream** (rowids are not stable: VACUUM, cycle 7 F3). Subjects `si.v1.telemetry.{sample,pid,srt}.<stream_id>` in TELEMETRY; `srt_metrics` rows are published **on every change of the open minute** (state upsert), not only closed minutes. Anti-entropy by `(stream, hour)` digests. | Cycle 7 section 6 reserved these subjects. Closed-minute-only would leave the last two minutes of every live `/srt` window empty for legacy sources (8.2) |
| Live last hour | `bitrates` live branch and the `srt` live report come from the source's **record owner**: legacy-core (`GET /api/streams/{id}/bitrates|srt`, live part only) or the probe (probe-gateway `POST /v1/probe/{id}/bitrate_history|srt_report`). The merge with stored rows is the verbatim manager code. | Plan cycle 9 scope; probe-gateway already exposes these verbs for metrics-service |
| Routing | No new route for `/api/streams/*`: probe-gateway's `historyUrl` points to metrics-service (cycle 11 rule). Own HTTPRoute only for `Exact /api/metrics` and `PathPrefix /v1/metrics` (5). Both off until the soak passes. | `deploy/probe-gateway/templates/httproute.yaml` comment: no other service may add a GET match under `/api/streams`. Gateway API core has no path regex |
| Retention | Partition drop by CronJob (every 15 min). Legacy prunes only at shutdown (`app.py:795`), so legacy can hold rows older than 30 d; windows older than 30 d are a documented deviation. | `store.py:707`, `retention_days` 30 |
| Window | **No backfill** (plan 9.0): `window_start_ts` per table is set by the bridge's first start. Parity is measured inside the window. | User decision |
| Database | Database `metrics`, role `metrics`, Secret `metrics-service-db` in `streaminsight-staging`. Text `COLLATE "C"`. | Plan 6.1; cycle 7/8 convention |

## 1. Endpoints and parity

### 1.1 Legacy endpoints (byte-identical: status, body, `Content-Type`)

| Path | Baseline | Data |
|---|---|---|
| `GET /api/streams/{id}/series` | `app.py:240-250`: `history_window(query, 3600)`, `bucket = max(1, int((until-since)/900))`, `{"bucket_s", "rows": metric_series(...)}` | raw (or rollup), 19 aggregates |
| `GET /api/streams/{id}/bitrates` | `app.py:251-253` -> `MonitorManager.bitrate_history` (`monitor.py:2123`) | live branch: live samples + 1 s stored fill; stored branch: `pid_rows` + `bitrate_series` at `resolution = max(60, ceil(window/900/60)*60)` |
| `GET /api/streams/{id}/srt` | `app.py:237-239` -> `MonitorManager.srt_report` (`monitor.py:2176`) | live report from the worker, then `history`, `since`, `until`, `resolution_s`, `window` from `srt_history` |
| `GET /api/metrics?stream_id&since&limit` | `app.py:210-224` -> `store.rows("metrics")`: `SELECT * ... ORDER BY ts DESC LIMIT min(limit,5000)`; `since` ignored when 0; empty `stream_id` means all | raw |

Error texts and status codes come from the copied branches (`ValueError` -> 400 `{"error": ...}`, e.g. `choose a valid time window of up to 30 days`, `input is not running`, `this input is not an SRT or RIST input`). `HEAD` = `GET`, as the baseline.

### 1.2 Query translation (load-bearing)

`StoreAdapter` methods return lists of dicts with legacy keys, key order and Python types:

| Method | PostgreSQL | Notes |
|---|---|---|
| `metric_series(sid, since, bucket, until)` | `SELECT (floor(ts/:b)::bigint * :b) AS t, avg(bitrate_bps ORDER BY ts), max(...), sum(loss_ts_packets ORDER BY ts), ... FROM samples_1s WHERE source_key=:k AND ts >= :since AND ts <= :until GROUP BY 1 ORDER BY 1` | same 19 output columns and order as `store.py:138-147`; `t` is `int` |
| `bitrate_series(sid, since, until, b)` | `t, avg(bitrate_bps ORDER BY ts) AS avg, min, max` grouped by `floor(ts/b)` | `round()` happens in the copied manager code |
| `pid_rows(sid, since, until, b)` | `floor(ts/b)::bigint*b AS ts, pid, avg(bitrate ORDER BY ts) ... GROUP BY 1, pid ORDER BY 1, pid` | PIDs ascending inside a bucket, as measured on SQLite 3.40.1 |
| `srt_history(sid, since, until, b)` | `sum(samples)::bigint AS seconds, sum(rtt_n)::bigint, sum(rtt_sum ORDER BY ts)/NULLIF(sum(rtt_n),0), min(rtt_min), max(rtt_max), sum(buffer_sum ORDER BY ts)/sum(samples), ..., sum(packets_unique)::bigint AS "packetsUnique", ...` with `ts >= floor(since/60)*60` | PG `sum(int8)` returns `numeric` (would serialise as a string via `default=str`), hence the casts; quoted camelCase aliases |
| `rows("metrics", sid, since, limit)` | with `sid`: index range, `ORDER BY ts DESC LIMIT n`; without: `sources CROSS JOIN LATERAL (... WHERE source_key=s.k AND ts >= :since ORDER BY ts DESC LIMIT n)` then `ORDER BY ts DESC LIMIT n` | column order `ts, stream_id, bitrate_bps, packets, cc_errors, tei_errors, sync_errors, rtp_loss, pcr_interval_max_ms, <16 NETWORK_COLUMNS>` (measured `PRAGMA table_info`) |

`floor(ts/b)` equals SQLite's `CAST(ts/b AS INTEGER)` for positive `ts`. Equal-`ts` ties within one stream do not occur (measured 0 in 24 h; the unique key forbids them).

### 1.3 Live adapters (the "workers" of the copied manager)

The copied code calls `worker.bitrate_history(seconds)`, `worker.pid_names()` and `worker.srt_report()`, and branches on `worker is None`. `HistoryManager.workers.get(id)` returns an adapter chosen by the source's **record owner**: `sources.record_origin` written by the writer (origin of the newest stored sample). Probe if the newest probe row is younger than 60 s, else legacy.

| Call | Legacy adapter (legacy-core Service, timeout 10 s) | Probe adapter (probe-gateway Service, timeout 10 s) |
|---|---|---|
| exists? | `/api/status` item with `enabled: true` (cached 5 s, single flight per pod) | probe-gateway does not answer 404/409 |
| `bitrate_history(s)` | `GET /api/streams/{id}/bitrates?since=<until-s>&until=<now>`; if `resolution_s != 1` legacy has no live data -> treat as no worker; else drop samples with `stored: true` and the keys `since`, `until`, `stored_samples` | `POST /v1/probe/{id}/bitrate_history {"args":{"seconds":s}}` -> `result` |
| `pid_names()` | `/api/status` item `pid_names` (cached), **keys converted back to `int`** in order | KV `SOURCE_STATE` value if present (cycle 13), else `POST /v1/probe/{id}/state`; keys to `int` |
| `srt_report()` | `GET /api/streams/{id}/srt?since&until` (same window); non-200 is relayed verbatim (status + body); 200 body is the report (its `history/since/until/resolution_s/window` keys are overwritten in place by the copied `update`, so key order equals legacy's) | `POST /v1/probe/{id}/srt_report`; 404/409 -> 400 `input is not running`; probe errors `{status, error}` relayed |

- `int` keys matter: `condense_pids` keeps a PID only if `pid in names`; JSON turns the keys into strings.
- The live branch uses the copied condition `since >= now - 3600` with this pod's clock. A window of exactly 1 hour (UI preset) is therefore already the stored branch in legacy (measured: 60-s resolution); windows within a few ms of the boundary can take different branches on the two sides (deviation P-D2, not gated).
- Unreachable owner: legacy-core down -> worker `None` (stored branch, `names {}`), counted in `live_adapter_errors_total`; `srt` answers 503 `{"error":"live source is unavailable; try again"}`.

### 1.4 Parity reference

As cycle 8: reference **R** = the baseline `ApiHandler` + `MonitorManager.bitrate_history/srt_report` + `Store` on a scratch SQLite loaded with exactly the in-scope rows (legacy rows with `ts >= window_start_ts`, plus probe-origin rows), with the same live answers injected. **P must equal R byte for byte** for every query; P must also equal **L** (legacy-core) for closed windows inside the legacy window. Live windows (ending at "now") are compared with tolerance on the newest 2 s of `series`/`bitrates` and the open minute of `srt`.

## 2. Data (database `metrics`)

### 2.1 Tables

```sql
CREATE TABLE sources (source_key int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, source_id text COLLATE "C" NOT NULL UNIQUE,
  first_seen float8 NOT NULL, record_origin smallint, record_ts float8, last_boot text);          -- 1 legacy, 2 probe
CREATE TABLE samples_1s (source_key int NOT NULL, ts float8 NOT NULL, origin smallint NOT NULL,
  bitrate_bps float8 NOT NULL, packets int8 NOT NULL, cc_errors int8 NOT NULL, tei_errors int8 NOT NULL,
  sync_errors int8 NOT NULL, rtp_loss int8 NOT NULL, pcr_interval_max_ms float8 NOT NULL,
  iat_jitter_ms float8, ... receiver_rss_bytes float8,            -- the 16 NETWORK_COLUMNS, nullable, legacy order
  PRIMARY KEY (source_key, ts)) PARTITION BY RANGE (ts);         -- hourly: samples_1s_pYYYYMMDDHH
CREATE TABLE samples_1m (source_key int, minute float8, n int, bitrate_sum float8, bitrate_min float8, bitrate_max float8,
  pcr_drift_sum float8, pcr_drift_n int, <max_* for the 15 MAX columns>, loss_ts_sum float8, socket_drops_sum float8,
  PRIMARY KEY (source_key, minute)) PARTITION BY RANGE (minute);  -- daily
CREATE TABLE pid_1m (source_key int, ts float8, pid int, bitrate float8 NOT NULL, origin smallint NOT NULL,
  PRIMARY KEY (source_key, ts, pid)) PARTITION BY RANGE (ts);    -- daily; legacy pid_metrics rows (already 1/min)
CREATE TABLE srt_1m (source_key int, ts float8, samples int, rtt_sum float8, rtt_n int, rtt_min float8, rtt_max float8,
  buffer_sum float8, latency_sum float8, rate_sum float8, packets_unique int8, packets_lost int8, packets_dropped int8,
  packets_retransmitted int8, packets_belated int8, origin smallint NOT NULL, last_t float8,
  PRIMARY KEY (source_key, ts)) PARTITION BY RANGE (ts);          -- daily; legacy srt_metrics
CREATE TABLE ingest_state (name text PRIMARY KEY, last_seq bigint NOT NULL);          -- 'TELEMETRY'
CREATE TABLE meta (key text PRIMARY KEY, value jsonb NOT NULL);  -- window_start_ts per table, rollup_watermark, raw_floor
CREATE TABLE rollup_dirty (source_key int, minute float8, PRIMARY KEY (source_key, minute));
```

- Unique keys include the partition key, as PG requires ([PG partitioning 5.12.2.3](https://www.postgresql.org/docs/17/ddl-partitioning.html)). No default partition (adding a partition would scan it).
- Types reproduce SQLite affinity on output: `REAL` columns -> `float8` (an integer value comes back as `0.0`, as SQLite's REAL affinity does); `INTEGER` columns -> `int8`. NaN in a probe row is stored as NULL (SQLite binds NaN as NULL, cycle 8); a NaN or missing value in a NOT NULL column rejects the row, as legacy's insert would fail (`rows_rejected_total{reason}`).
- `source_key` (int) instead of the text id saves about 10 bytes per row and keeps ids of any spelling.

### 2.2 Row sizes and footprint

Measured rates: 13 sources produce 46,746 sample rows, 7,669 pid rows and 420 srt rows per hour. Estimated sizes [unverified; gate G13 measures them]: `samples_1s` about 285 B/row with the primary key, `samples_1m` 300 B, `pid_1m` 70 B, `srt_1m` 150 B.

| Item | 13 sources (staging) | 2,000 sources (per day of retention) |
|---|---|---|
| `samples_1s`, 8 d | 9.0 M rows, **2.6 GB** | 173 M rows/day, **49 GB/day** |
| `samples_1m`, 30 d | 0.56 M rows, 170 MB | 2.9 M rows/day, 0.9 GB/day |
| `pid_1m`, 30 d | 5.5 M rows, 390 MB | about 30 M rows/day (10 PIDs), 2.1 GB/day |
| `srt_1m`, 30 d | 0.3 M rows, 45 MB | small |
| **Total with 1.3x bloat** | **about 4.2 GB** | raw must be kept to hours (plan 6.3: 6 h) |

Staging fits the 87 GB free on the root disk with a large margin (`local-path` has no quota, so the PVC size of 8Gi is nominal). At 2,000 sources the storage decision of plan 6.3/6.4 (data disk, 6 h raw, or TimescaleDB/ClickHouse past 5,000) applies; cycle 14 records it.

### 2.3 How each message is applied (writer)

One transaction per batch: `SELECT last_seq FROM ingest_state WHERE name='TELEMETRY' FOR UPDATE`; skip `seq <= last_seq`; apply; update `last_seq`; COMMIT.

| Message | Origin | Apply |
|---|---|---|
| any | `Si-Shadow: true` or `data.shadow` | skip, `shadow_skipped_total` |
| `si.v1.telemetry.sample.*` | probe, `active=false` | skip, `inactive_skipped_total` |
| `si.v1.telemetry.sample.*` | probe, `active=true` | insert `row` into `samples_1s` (`ON CONFLICT DO NOTHING`), unless it is from a `boot` other than `sources.last_boot` and `ts < last_stored_ts + 0.5` (`handover_overlap_dropped_total`). If `data.srt` is present: apply `Store.srt_metric` (below) |
| `si.v1.telemetry.sample.*` | legacy (bridge) | insert `row`; skip if `ts < window_start_ts` of `metrics` |
| `si.v1.telemetry.pid.*` | probe / legacy | one row per PID into `pid_1m`, `ON CONFLICT DO NOTHING` |
| `si.v1.telemetry.srt.*` | legacy (bridge) | upsert the whole row **replacing** values, `WHERE srt_1m.samples <= excluded.samples` (in-place updates of the open minute only grow) |
| `si.v1.telemetry.sync` | legacy (bridge) | per part: on part 1 `DELETE` origin-legacy rows of that table, stream and `[from_ts, to_ts)`; insert `rows`; mark `rollup_dirty` for the range |

**SRT for probe sources** reproduces `Store.srt_metric` exactly: skip unless `connected` and not `stale`; `stamp = int(t // 60) * 60`; add in arrival order (`rtt_sum = rtt_sum + rtt`, the `CASE` min/max rules, `rtt or 0`, `int(rtt is not None)`). Because float addition is not associative, the writer keeps the **open minute row per source in memory**, applies points one by one in Python, and upserts the full row state with `WHERE srt_1m.last_t < excluded.last_t`. On start it loads open-minute rows from the table. Redelivery is a no-op (`last_t` guard); one consumer gives per-source order.

**Late rows** (bridge catch-up, sync, writer backlog) that land in a minute below `rollup_watermark` add `(source_key, minute)` to `rollup_dirty`.

### 2.4 Rollup (CronJob `metrics-service-rollup`, `*/5 * * * *`, `concurrencyPolicy: Forbid`)

- Aggregates `samples_1s` into `samples_1m` for every complete minute from `rollup_watermark` to `now - 120 s`, plus the minutes in `rollup_dirty` (recomputed; a minute with no raw rows deletes its rollup row). `INSERT ... ON CONFLICT DO UPDATE` makes reruns idempotent. Then advances the watermark.
- A query uses `samples_1m` only for minutes older than `raw_floor` (the lower bound of the oldest raw partition). A bucket straddling the floor combines minute partials `(sum, n, min, max)` from both sides; buckets not a multiple of 60 s beyond the floor assign each minute to the bucket containing its start. Any response that used rollups carries `X-SI-Approximate: rollup-1m` (body shape unchanged).
- `pid_1m` and `srt_1m` are already per minute; no rollup.

### 2.5 Partitions and retention (CronJob `metrics-service-partitions`, `*/15 * * * *`)

- Creates partitions ahead: `samples_1s` hourly for the next 48 h, the daily tables for the next 7 days. The writer also creates the current and next partition at start and every hour (idempotent `CREATE TABLE IF NOT EXISTS ... PARTITION OF`), so a failed CronJob cannot stop ingest.
- Drops partitions whose upper bound is older than retention: raw `config.rawRetentionHours` (192), others `config.retentionDays` (30). `DROP TABLE` is the fast path; its `ACCESS EXCLUSIVE` lock on the parent is short ([PG partitioning](https://www.postgresql.org/docs/17/ddl-partitioning.html)); the job sets `lock_timeout = 5s` and retries next run. Updates `raw_floor`.
- A row whose `ts` has no partition (more than 48 h in the future, or older than retention) is rejected and counted (`rows_rejected_total{reason="out_of_range"}`); legacy would have stored it (deviation P-D3).
- `prune` parity: legacy deletes rows older than 30 d only at shutdown, so it may hold older rows. Windows older than 30 d are not compared.

## 3. How metrics arrive

### 3.1 Subjects and envelopes (all in TELEMETRY, `si.v1.telemetry.>`)

| Subject | Producer | `Nats-Msg-Id` | Rate (staging) |
|---|---|---|---|
| `si.v1.telemetry.sample.<id>` | probe (cycle 12 schema) | `probe/<cr>/<boot>/s/<seq>` | 13/s, all shadow today |
| `si.v1.telemetry.sample.<id>` | bridge: `data = {"origin":"legacy","shadow":false,"active":true,"row":{all 25 columns minus stream_id},"bridged_at":<f>}`, envelope `ts` = row `ts` | `legacy-core/metrics/<id>/<repr(ts)>` | 13/s |
| `si.v1.telemetry.pid.<id>` | probe / bridge (`data = {"origin":"legacy","ts":<f>,"rates":{"<pid>":<bps>}}`, one message per `(stream, ts)`) | `.../p/<seq>` / `legacy-core/pid/<id>/<repr(ts)>` | 0.22/s |
| `si.v1.telemetry.srt.<id>` | bridge only: the full `srt_metrics` row state | `legacy-core/srt/<id>/<ts>/<samples>` | about 7/s while minutes fill |
| `si.v1.telemetry.sync` | bridge only: `{table, stream_id, from_ts, to_ts, request_id, part, parts, rows}`; parts below 900 KB | `legacy-core/<table>/sync/<request_id>/<stream>/<from_ts>/<part>` | 0 in steady state |

- Token rule: `<id>` is the source id (cycle 11 forbids `.`, `*`, `>`, whitespace). A legacy id that breaks the rule is published under the token `_` with the real id in `source_id` (none of the 13 does).
- Consumer schema `services/metrics-service/api/events/telemetry.consumer.schema.json` is a `oneOf` of the probe shapes (`services/probe-worker/api/events/`) and the bridge shapes (`services/legacy-bridge/api/events/telemetry.*.schema.json`). Tolerant reader.
- TELEMETRY needs **no change**: the bridge adds about 13 x 0.9 KB/s = 85 MB per 2 h to the measured 118 MiB.

### 3.2 legacy-bridge 1.2.0 (`ts`-tail mode)

New `TsTableSpec` next to the rowid `TableSpec` (alarms and scte35 behaviour byte-for-byte unchanged, existing tests pinned). One process, `BRIDGE_TABLES=metrics,pid_metrics,srt_metrics`, KV keys `metrics`, `pid_metrics`, `srt_metrics` in `SI_LEGACY_BRIDGE`.

```
every pass (0.5 s), one ro connection, one read transaction:
  streams = loose index scan over metrics(stream_id)        # recursive CTE, 0.6 ms measured; same for the other two tables
  metrics:     per stream: SELECT * FROM metrics WHERE stream_id=? AND ts > :cursor[stream] ORDER BY ts LIMIT 2000
  pid_metrics: per stream: SELECT ts,pid,bitrate FROM pid_metrics WHERE stream_id=? AND ts > :cursor ORDER BY ts, rowid   -> grouped by ts
  srt_metrics: per stream: SELECT * FROM srt_metrics WHERE stream_id=? AND ts >= :closed_floor - 120 ORDER BY ts
               publish rows whose (ts, samples) changed since the last pass; advance closed_floor for minutes < floor(now/60)*60 - 60
  COMMIT; close; publish in order; await PubAcks; then KV CAS {window_start_ts, cursors{stream: ts}, ...}
```

- Rows with `ts < window_start_ts` are never published (no backfill). First start: `window_start_ts = now`, cursors = current max `ts` per stream.
- Per-stream inserts arrive in `ts` order (one child per stream writes sequentially), so `ts > cursor` loses nothing except after a backwards wall-clock step; anti-entropy covers that.
- Change from cycle 7 section 6: `srt_metrics` open minutes are published as state upserts (about 7 messages/s), so `/srt` live windows are complete.

### 3.3 Anti-entropy (legacy rows only)

Driven by the writer, as cycle 7 3.4, with `(stream, hour)` blocks instead of rowid blocks:
- Digest per table, origin legacy, `ts >= floor` where `floor = max(window_start_ts, raw_floor or now - 30 d)`: `count(DISTINCT ts)` and `sum(DISTINCT trunc(ts*1e6))` (`pid_1m`: over `(ts, pid)` pairs, plus `sum(pid)`; `srt_1m`: closed minutes only, plus `sum(samples)`). `DISTINCT` keeps a legacy duplicate `(stream, ts)` (never seen) from looping forever.
- **Recent** blocks (last 2 h) every 60 s; **all** blocks once per hour, one stream per bridge read transaction (an 8-day digest of one stream measured 0.35 s, so one stream per pass keeps every read under 0.5 s).
- Request: core NATS `si.v1.legacy.bridge.resync.metrics` `{request_id, table, floor_ts, upto_ts, digest}`; the bridge answers `accepted` and publishes `si.v1.telemetry.sync` parts for each differing block after its next pass's tail messages.
- Repairs: `DELETE /api/database` `scope=all|stream` (legacy deletes the three tables, `store.py:387,430`), rowid-free gaps, lost or evicted messages (TELEMETRY keeps only 2 h), clock steps. Convergence: about 2 min for recent rows, about 1 h for older ones.
- Probe-origin rows have no second source; a TELEMETRY gap loses them (`native_gap_messages_total`, log with the sequence range), as cycle 8 native rows.

## 4. `/v1` API (additive; `api/openapi.yaml`)

- `GET /v1/metrics/sources/{id}/series?since&until&step&fields=` -> `{source_id, step_s, fields, rows: [[t, ...]]}`; `step` default `max(1, window/900)`, at most 10,000 rows; raw or rollup chosen as 2.4; header `X-SI-Approximate` when rollups were used.
- `GET /v1/metrics/stats` -> `{ingest: {last_seq, lag_messages, lag_s, status}, window_start, raw_floor, rollup_watermark, sources, rows_by_table}`.
- `POST /v1/admin/purge {scope: "stream"|"all", stream_id?, confirmation: "DELETE"}`: deletes every tier and origin (cycle 11 owner contract with the confirmation field, cycle 8 F4). `POST /v1/admin/resync`: anti-entropy now.
- Errors `{"error": text}`; `/v1` never falls back to legacy.

## 5. Placement, resources, scaling and routes

| Object | Namespace | Spec |
|---|---|---|
| Deployment `metrics-service-api` | `streaminsight-staging` | 2 replicas, `maxUnavailable 0 / maxSurge 1`, preStop 5 s. Requests `200m/256Mi`, limit `1Gi` (a 30-day `/series` answer is about 0.4 MB of JSON; a 7-day raw `/series` aggregates 605 k rows in PG). PDB `minAvailable: 1`. DB pool 4 per pod |
| HPA `metrics-service-api` | | min 2, max 6, CPU 70 % ([HPA](https://kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale/)). Load: one `/bitrates` + one `/series` per open graph per refresh, `/srt` every few seconds per open SRT dialog |
| Deployment `metrics-service-writer` | `streaminsight-staging` | 1 replica, RollingUpdate `maxSurge 1 / maxUnavailable 0` (serialised by `FOR UPDATE`). Requests `200m/256Mi`, limit `1Gi`. No HPA, no KEDA. `/healthz` loop progress 30 s, `/readyz` DB + subscription |
| CronJob `metrics-service-rollup` | `streaminsight-staging` | `*/5`, Forbid, `activeDeadlineSeconds: 240`, `100m/128Mi` |
| CronJob `metrics-service-partitions` | `streaminsight-staging` | `*/15`, Forbid, `activeDeadlineSeconds: 300`, `50m/64Mi` |
| Job `metrics-service-migrate` | `streaminsight-staging` | pre-install/pre-upgrade hook, idempotent, expand-only |
| Deployment `legacy-bridge-metrics` + Service | `streaminsight-ingest` | legacy-bridge 1.2.0, as the alarm bridge: 1 replica, `Recreate`, `50m/128Mi`, limit `512Mi`, `legacy-core-data` PVC read-only, `mode=ro`, uid 10001, default AppArmor |
| Total requests | | about 0.8 CPU / 1.1 GiB |

All pods: uid 10001, drop ALL, read-only root, seccomp RuntimeDefault, no PVC except the bridge.

**Scaling signals**: API: CPU (HPA). Writer: `metrics_writer_lag_seconds` (alert at 5 s) and CPU; when one writer exceeds 70 % of a core at steady state (expected far beyond 2,000 sources [unverified; G9 extrapolates]), the next step is expand-only: a TELEMETRY subject transform adds a partition token, `si.v1.telemetry.*.*` -> `si.v1.telemetry.{{wildcard(1)}}.{{partition(P,2)}}.{{wildcard(2)}}`, and each writer replica owns partitions through PG advisory locks with its own `ingest_state` row. Stream subject transforms and `partition()` exist since NATS 2.10 ([NATS subject mapping](https://docs.nats.io/nats-concepts/subject_mapping), [ADR-30](https://github.com/nats-io/nats-architecture-and-design/blob/main/adr/ADR-30.md)); the platform runs 2.15.2. Not built in this cycle.

**Routes**:
- `/api/streams/{id}/bitrates|srt|series`: probe-gateway `config.historyUrl=http://metrics-service-api.streaminsight-staging.svc` (Helm value, reversible). These paths reach the UI only when the probe-gateway route is enabled (cycle 11, still OFF): open question 3.
- HTTPRoute `metrics-service` (`route.enabled`, default false): `Exact /api/metrics`, `PathPrefix /v1/metrics` (the series API is `/v1/metrics/sources/{id}/series`, because source-registry owns `PathPrefix /v1/sources`). Disjoint from all existing routes.
- **Rollback**: `historyUrl=""` (back to legacy-core) and `route.enabled=false`. Legacy never stopped storing; the UI sees its full history at once.
- **DB down**: with `config.legacyFallback=true` (default until cycle 16), legacy paths are forwarded to legacy-core with `X-SI-Upstream: legacy-core`; else 503 `{"error":"database unavailable"}`.

## 6. Failure modes

| Failure | Effect | Handling |
|---|---|---|
| PostgreSQL down or slow | writer stops applying | rollback, back off up to 30 s, resubscribe from `last_seq + 1`; TELEMETRY buffers 2 h (2 GiB); legacy rows beyond that are repaired by anti-entropy, probe rows are lost and counted; API falls back to legacy-core |
| NATS down | no new rows | bridge keeps its cursor (KV write fails, pass dropped); probes queue 120 samples then drop oldest (cycle 12 3.3); writer reconnects |
| Writer crash mid-batch | none | transaction rolled back; `last_seq` unchanged; SRT open rows reloaded from the table |
| Two writers (rollout) | none | `FOR UPDATE` serialises; second waits |
| Bridge restart / crash after PubAck | duplicates | `Nats-Msg-Id` (2 min) and `ON CONFLICT DO NOTHING`; srt state guarded by `samples` |
| Legacy deletes (`DELETE /api/database`) | stale rows | anti-entropy (2 min recent, 1 h old); purge fan-out for rollups |
| Legacy-core stopped | `-wal`/`-shm` gone, bridge waits (cycle 7); live adapter fails | stored branch, `names {}`; `/srt` 503 |
| Probe-gateway down | probe-owned live slices fail | as above for probe-owned sources |
| Partition CronJob not running | none for 48 h | writer creates current/next partitions; drop overdue alerts via `partitions_overdue` gauge |
| Rollup CronJob not running | windows older than raw lose rollup minutes | watermark gauge; raw covers 8 d |
| Make-before-break handover (cycle 13) | two active probes for a moment | `active` filter, `(source_key, ts)` key, 0.5 s boot overlap guard |
| Clock step on the legacy node | rows behind the cursor | anti-entropy |
| Disk full (local-path root disk) | PG stops | retention via partition drops; 80 % alert; open question 1 sizes it |

## 7. Capacity

| Load | Messages/s into the writer | Rows/s | Expected |
|---|---|---|---|
| Staging today | 13 legacy + 13 shadow (skipped) + 7 srt + 0.4 pid = about 33 | about 13 + 2 | writer < 30 m CPU; lag = bridge poll (0.5 s) + batch (0.1 s) + commit; p99 under 2 s |
| Synthetic 2,000 x 1 Hz (+ pid 1/min, srt on half) | about 3,035 | 2,000 + 330 + 1,000 srt upserts | one writer about 0.5-1 core [unverified], PG about 1-2 cores and 0.6 MB/s heap + WAL; lag p99 well under 5 s |

Per message the writer does a JSON decode (about 1.2 KB), a `COPY` row and, for SRT, one in-memory update; batches of 1,000 amortise the commit. The synthetic run (G9) uses a **scratch pipeline** so it neither evicts real data from TELEMETRY (2,000 x 1.2 KB/s would fill 2 GiB in about 15 minutes) nor needs a JetStream store change (TELEMETRY + EVENTS already reserve 2.77 of the 3 GiB): a test-only NATS pod (`emptyDir`, JetStream 1 GiB, stream `TELEMETRY` 10 min / 768 MiB), a scratch writer with `MS_DB_SCHEMA=msscratch` in database `metrics`, and the generator `services/si-loadgen` mode `telemetry` (probe-shaped messages, `shadow=false`, `active=true`, ids `synth-0000..1999`, spread evenly over each second). PG is the shared real one, which is the point of the test. Disk: about 2 GB per hour of raw; the schema is dropped afterwards.

## 8. Tester plan (`tests/cycle9/`, harness from `tests/cycle8/common.sh` and `scratch.sh`)

### 8.1 Spikes before coding (read-only on legacy)

- **S1 float order**: on a scratch PG (schema `msscratch`) load 24 h of one stream's rows copied read-only from staging SQLite (through the bridge pod, `mode=ro`), run the three `/series` and `/bitrates` queries for buckets 1, 4, 24, 96, 672, 2880 s and compare `json.dumps` with SQLite 3.40.1 running the baseline SQL on the same rows: identical bytes. If not, the coder switches the affected aggregates to Python accumulation in `ts` order.
- **S2 pid order**: same for `pid_rows` (PIDs ascending inside buckets).

### 8.2 Gates

| # | Gate | Pass |
|---|---|---|
| G1 | Platform | role/database `metrics`, migrate idempotent (run twice), partitions exist 48 h ahead, `streams.yaml` unchanged, bridge 1.2.0 `helm template` of the alarm and scte35 releases identical to 1.1.x except version/image |
| G2 | Float exactness | S1 and S2 pass on the deployed code path (StoreAdapter) |
| G3 | Ingest parity (legacy) | after 2 h and over the 24 h soak: per (stream, hour) row counts and `(ts)` sets of `samples_1s`, `(ts, pid)` of `pid_1m`, closed `srt_1m` rows **exactly equal** to SQLite for `ts >= window_start`; all column values bit-equal; 0 duplicates |
| G4 | `/series` parity | 15 min, 1 h, 6 h, 24 h windows (closed, inside the window, at 20 random offsets per stream, all 13 streams): P = L byte-identical; P = R for every query |
| G5 | `/bitrates` parity | same windows plus 5 min and 30 min live windows: closed windows P = L = R byte-identical; live windows: equal `resolution_s`, `names`, `other_pids`, sample `t` sets except the newest 2 s, values equal for common samples |
| G6 | `/srt` parity | 7 SRT/RIST streams, 15 min / 6 h / 24 h closed: P = L byte-identical; live: equal except the open minute |
| G7 | Receiver restart in window | windows spanning a receiver restart: (a) every `RECEIVER_RESTART` in the staging window found in alarms is replayed as a closed-window query (P = L); (b) scratch pipeline with R and a synthetic restart (fill from stored rows, `stored_samples`); (c) probe origin: delete the `c12-synth-srt` probe pod (allowed synthetic source) and compare P with R. Restarting legacy-core or a real input is **forbidden** |
| G8 | Shadow and active | 24 h with 13 shadow probes: 0 probe rows stored; scratch: inactive, duplicate (`seq` redelivery, Msg-Id beyond 2 min), handover overlap, out-of-range rows behave as 2.3 |
| G9 | Lag | real: `applied_at - ts` p99 < 5 s, max < 5 s over 24 h (13 sources). Synthetic: 2,000 x 1 Hz for 30 min after 5 min warm-up: p99 < 5 s, max < 5 s, 0 lost rows (count = 3.6 M), writer CPU and memory, PG CPU, `/series` 24 h p95 for one synthetic source during the load (< 2 s) |
| G10 | Retention | scratch with `rawRetentionHours=2`, `retentionDays=1` and fake old partitions: expired partitions dropped, `raw_floor` advances, queries switch to rollups with `X-SI-Approximate`, values within rounding of raw |
| G11 | Rollup | rollup rows equal an aggregate of raw for 1,000 random minutes; dirty minutes recomputed after a sync |
| G12 | Failures | scratch: PG down 60 s and 130 s, NATS restart, bridge kill -9 x3, writer kill during batch: 0 loss of legacy rows, 0 duplicates, backlog drained; anti-entropy repairs injected deletes/phantoms within 2 min (recent) / 1 h (old); DB-down fallback headers |
| G13 | Sizes | measured bytes per row per table (`pg_total_relation_size` / rows) vs 2.2; update the plan 6.4 table |
| G14 | Rollout / rollback | 5 rps loop through probe-gateway Service (`historyUrl` set) and the metrics Service: helm upgrade, rollout restart, `helm rollback` of api and writer: 0 non-2xx, 0 lost rows |
| G15 | HPA / PDB | api 2 -> more pods under load and back; PDB refuses the second eviction |
| G16 | Legacy impact | bridge `bridge_read_txn_seconds` max < 0.5 s; legacy `/api/health` p95 unchanged (bridge up vs down); no lock errors |
| G17 | `/api/metrics` | 20 queries (with/without `stream_id`, `since`, `limit` 1..5000, bad values): P = R byte-identical |

### 8.3 Forbidden (stop and ask)

Restart or reconfigure legacy-core or any input; `DELETE /api/database` on staging legacy; any write to legacy's SQLite or a read-write mount; `BRIDGE_START=earliest`/backfill; enabling routes or `historyUrl` before the soak; anything on production 192.0.2.159 other than GET; filling the root disk above 80 %.

## 9. Rollout order (deployer)

1. Platform (main session): role `metrics` (snippets file), then `DB=metrics ROLE=metrics APP_SECRET=metrics-service-db ... deploy/metrics-service/db-init.sh`.
2. Spikes S1/S2.
3. `helm upgrade --install metrics-service ... --set route.enabled=false` (migrate hook, writer starts at the first retained TELEMETRY sequence: probe shadow messages are skipped).
4. `helm upgrade --install legacy-bridge-metrics deploy/legacy-bridge --set nameOverride=legacy-bridge-metrics --set config.tables=metrics,pid_metrics,srt_metrics ...` (sets `window_start_ts`).
5. Gates G1-G17, 24 h soak (hourly CronJob `cycle9-soak` as cycle 7).
6. With the user's OK: probe-gateway `historyUrl`, metrics route on.

ECR repositories: `streaminsight/metrics-service`; `streaminsight/legacy-bridge` exists.

## 10. Risks

- **Float bit parity** rests on PG `avg`/`sum` doing a plain ordered running sum [unverified until S1]. Fallback: Python accumulation in the API pod for the affected columns (slower for 7-day windows).
- **Enabling history before 8 days** of window shows empty older ranges in 7 d / 30 d views (no backfill).
- **Disk**: raw at 30 d (if chosen) is about 12.5 GB at 13 sources; at scale raw must be hours.
- **Single writer** is a throughput ceiling; partitioning is designed but not built.
- **Live-branch boundary** (P-D2) and out-of-range rows (P-D3) are small, documented deviations.

## 11. Open questions for the user

1. **Raw retention**: 8 days (default; exact for every UI preset up to 7 d, 30 d preset from rollups "within rounding", about 4 GB) or 30 days (exact for everything, as legacy, about 12.5 GB on the root disk)?
2. **When to switch the UI**: after the 24 h soak (7 d / 30 d views show only the window), or after 8 days of window?
3. **probe-gateway route**: the history paths reach the UI only through the probe-gateway route (cycle 11, OFF). Enable it together with cycle 9's switch, or keep both off until cycle 11 is closed?
4. **Writer autoscaling**: accept "1 writer, no KEDA, partition token later" as a change to plan 4.2 (which says KEDA lag)?
5. **Synthetic test resources**: OK to run a test-only NATS pod and about 1-2 GB of scratch rows in the shared PostgreSQL for about 40 minutes (G9)?
6. **Bridge consolidation** (cycle 8 open question 5): keep three bridge releases (alarms, scte35, metrics) or fold alarms and scte35 into the metrics release later?

## 12. Findings for the main session

- **F1**: legacy prunes only at shutdown (`app.py:795` -> `store.prune`), so its tables grow past `retention_days` while it runs (production `metrics` 14.6 M rows).
- **F2**: a `/bitrates` window of exactly one hour (UI preset "1 hour") always takes the stored 60-s branch in legacy, because `since` is computed before `now` (`monitor.py:2130`); only windows shorter than 1 h show live 1 s samples with per-PID detail.
- **F3**: the node root disk is 107 GB with 87 GB free (plan 6.4 says 54/37 GB); the 22 GB PVC budget in 6.4 is out of date.
- **F4**: cycle 7 section 6 reserved closed-minute-only publishing for `srt_metrics`; this design publishes open-minute state too (3.2).
- **F5**: `chat.json` reads are blocked by a deny rule in this environment.
