# Cycle 22: live-stream health reports (design)

Status: **design only** (architect, 2026-11-21). Nothing here is implemented. Baseline: `main` at `54ce6cf` (release 1.1, monolith
`streamscope` 0.15.0, notification-service 1.1.0). Request from the user: "make an option to generate reports for live streams health
using a specific time frame, like service availability, health, status and so on".

Related designs: `docs/design/email-notification-design.md` (cycle 17, the email channel this cycle sends through; its item 10.2 deferred the
"scheduled daily or weekly digest" to its own cycle: this one), `docs/design/cycle9-metrics-service.md`, `archive/cycles-0-25:docs/cycle10-implementation.md`
("Timezone for the UI"), `docs/migration-plan.md` sections 4.2, 4.4, 6 and Appendix A. Cycle 20 (PQ report builder) is designed in
parallel; section 8 proposes the shared rendering layer both use.

---

## 0. Findings that shape the design

All lab numbers were read **read-only** on 2026-11-21 22:24 EST (`sqlite3` opened with `mode=ro` through Python, `nice 19`; no writes,
no restarts). The lab runs streamscope 0.15.0, Rocky Linux 9.8, Python 3.11.13, 20 cores, 31 GiB RAM, time zone America/New_York.

### 0.1 What history exists today

| Data | Monolith (SQLite) | Resolution | Retention | Cluster owner and table | Cluster retention |
|---|---|---|---|---|---|
| Per-second samples (bitrate, packets, cumulative `cc_errors`/`tei_errors`/`sync_errors`, `rtp_loss`, `loss_ts_packets`, MDI DF/MLR, PCR OJ/AC/drift, IAT, socket drops, receiver CPU/RSS) | `metrics` (`store.py:43`, 25 columns) | 1 s (written also while an SRT/RIST input reconnects: `_idle_sample`, 0 b/s, `monitor.py:541`) | `retention_days` = 30 | metrics-service `samples_1s` | `MS_RAW_RETENTION_HOURS` = 192 h (8 days) |
| Minute rollup of the above | none (computed on the fly by `metric_series`) | 1 min | – | metrics-service `samples_1m` (`n`, bitrate sum/min/max, max/sum of the network columns; **no error counters, no zero-bitrate count**) | `MS_RETENTION_DAYS` = 30 |
| Per-PID bitrate | `pid_metrics` | 1 min | 30 d | `pid_1m` | 30 d |
| SRT/RIST link stats (RTT, buffer, latency, rate, unique/lost/dropped/retransmitted/belated) | `srt_metrics` | 1 min | 30 d | `srt_1m` | 30 d |
| Alarms (priority 1-3, code, PID, value, message) | `alarms` | event; **rate-limited to one row per (code, PID) per 10 s** (`monitor.py:1229`) | 30 d | alarm-service `alarms` | `AL_RETENTION_DAYS` = 30 |
| SCTE-35 events | `scte35` | event | 30 d | scte35-service | `SC_RETENTION_DAYS` = 30 |
| Host CPU/memory/swap/load | `host_metrics` | sampler | 30 d | health-service `host_samples` (per node) | service default |
| Health events (SERVICE_START/STOP, HIGH_CPU, NIC_*, OOM, reboot) | `events` | event | 30 d | health-service `events` | service default |
| Input down / restored | **not stored**: the notifier derives it in memory (`notify.py:1502` `_watch_inputs`, 3 s signal loss, `input_down_after_s` 15 s, 5 s restore) and only while notifications are enabled (`notify.py:1394`) | – | – | notification-service, in memory | – |
| Input enable/disable/rename history | **not stored** (only current `config.json`) | – | – | `LiveSource` CRs (current only) + event `si.v1.source.changed` | – |
| TR 101 290 counts per code | **not stored exactly**: cumulative counters live in the analyzer (`analyzer.py:701`); only alarms persist, and those are rate-limited, so a burst of 50 CC errors in 3 s is one row | – | – | probe-worker telemetry carries the `metrics` row only (`telemetry.consumer.schema.json`) | – |

### 0.2 How much history the lab has

| Table | Rows | Oldest | Note |
|---|---|---|---|
| `metrics` | 35,700,614 | 33.3 days | 16 inputs x about 1 row/s |
| `pid_metrics` | 5,820,323 | 33.3 days | |
| `srt_metrics` | 264,828 | 24.9 days | |
| `alarms` | 286,847 | 33.3 days | 220,896 are `PTS_ERROR` (P2), 225,496 belong to input `la` |
| `scte35` | 21,176 | 33.3 days | 3 inputs (hallmark, hallmark-source, hallmark-161) |
| `host_metrics` | 523,220 | 30.4 days | |
| `events` | 52 | 30.4 days | 20 SERVICE_START, 19 SERVICE_STOP, 11 NIC_RX_DROPS |

* The database file is **6.25 GB** (2.6 GB on 2026-11-01). **Finding F1: `Store.prune()` runs only at clean shutdown**
  (`app.py:809` is its only caller), so "30 days" is really "30 days before the last restart" (2026-11-18) and the file grows between
  restarts. Reports must not depend on this; the new tables prune themselves (section 4.4). Fixing the old tables is a separate,
  behaviour-changing decision (question Q6).
* 16 inputs: 6 UDP multicast (`sports1`, `hbo`, `tsn`, `SPORTS2`, `euronews`, `la`), 9 SRT, 1 RIST. Alarms also exist for removed inputs
  (`ION`, `hallmark-161`): reports must show inputs that existed in the period, not only current ones.
* **There is no input group concept** anywhere (`StreamConfig` `monitor.py:37`, `LiveSource` CRD): "per group" needs a new notion
  (section 2.2).
* **There are no maintenance windows** anywhere.
* The monolith has **no runtime time-zone setting**: it formats in the process zone (EST on the lab). The cluster has one:
  notification-service `runtime_settings.timezone` (`utc` | `server` | `zone:<IANA>`), read by health-service `tz.py` through
  `GET /v1/notifications/settings` -> `timezone.effective`.

### 0.3 What the raw data says about "down" (validation of the definition below)

From the 1 s samples of the last 30 days (`bitrate_bps = 0` runs and timestamp gaps):

| Input | Rows | No-packet runs | Runs >= 15 s | No-packet seconds | Longest run | Gaps > 5 s (monitor not running) | Gap seconds |
|---|---|---|---|---|---|---|---|
| sports1 (UDP) | 2,590,230 | 2 | 2 | 51,577 | 50,757 s (14.1 h) | 16 | 136 |
| hallmark (SRT) | 2,589,260 | 20 | 3 | 7,175 | 7,030 s | 20 | 203 |
| RIST-TEST | 1,895,604 | 7 | 2 | 19,384 | 18,548 s | 2 | 40 |
| SPORTS1-VVC (SRT) | 1,897,498 | 5 | 2 | 19,394 | 18,552 s | 7 | 75 |

* The monitor writes a row every second also while a UDP input receives nothing (`bitrate_bps` 0) and while SRT/RIST reconnects, so a
  no-packet second is **observable** in both runtimes. A missing row means the monitor itself was not running (restarts: max gap 34 s).
* Cross-check: each UDP input has about 5,145 `NO_SIGNAL` alarms in 30 days; x 10 s rate limit = about 51,450 s, matching sports1's
  51,577 no-packet seconds. All six UDP inputs had the same 14 h outage: a **common-cause** event a report should show as one incident.
* Rows are slightly fewer than seconds (sample jitter), so seconds must be computed from timestamps (`min(delta_ts, 2 s)`), not from row
  counts.
* **Query cost without new aggregates**: one input over 30 days scans 2.6 M rows in 3.75 s; all inputs over 7 days took 18.4 s; a
  30-day all-inputs report from raw rows would take about 60-90 s on the lab and is impossible at 1,000 sources. In the cluster the
  raw rows only last 8 days. **Pre-aggregation is required** (section 4).

### 0.4 Data gaps that need new collection, and when it must start

| Gap | Needed for | New aggregate | Can it be backfilled? |
|---|---|---|---|
| G1 Exact up/down/unknown time per input | availability, outages, MTBF/MTTR | `rpt_intervals` (state intervals) + `rpt_15m` seconds columns | **yes**, from the 1 s rows still on disk (lab: about 30 days; cluster: 8 days) |
| G2 Errored seconds | health % | `rpt_15m.errored_s` | yes, same source (cumulative counters via `LAG`) |
| G3 Exact TR 101 290 counts per code | TR 101 290 P1/P2/P3 table | `rpt_tr101290_15m` written by the monitor | **no**: before deployment the report shows alarm-row counts marked "approximate (rate-limited alarms)" |
| G4 History beyond 30 days | monthly/quarterly reports, month-over-month | all `rpt_*` tables keep **400 days** | only what is on disk at deployment |
| G5 Enable/disable/rename/delete history | "not monitored" vs "down", names of removed inputs | `rpt_source_history` | no (start at deployment; earlier periods use names from data) |
| G6 Maintenance windows | excluding planned work | `rpt_maintenance` (user-entered) | windows can be entered for past dates |

"Starting now": because G1, G2 and G4 backfill from the 1 s rows, nothing is lost as long as 0.16.0 is deployed while the raw rows of
the wanted period still exist. On the lab the next restart prunes to 30 days (F1), so a report covering October needs the upgrade
before roughly 2026-11-30. Only G3 and G5 are truly forward-only.

---

## 1. Scope and non-goals

In scope: on-demand and scheduled reports over a chosen time frame for one input, a set of inputs, or all inputs; HTML view in the UI,
PDF, CSV and XLSX; email delivery through the cycle 17 email destinations; the aggregates that make months of data fast; both runtimes.

Not in scope: changing how alarms are raised; SLA penalty calculations; a general BI tool; per-PID reports (PID bitrate stays in the
existing graphs); PQ reports (cycle 20, shared renderer only); migrating SQLite history into the cluster (user decision of cycle 0
stands).

---

## 2. Report definition

### 2.1 Object (stored, JSON; same shape in both runtimes)

```json
{
  "id": "r7k2m9qa", "name": "Daily NOC availability", "version": 1,
  "scope": {"inputs": ["sports1", "hbo"], "sets": ["ussports"], "all": false},
  "range": {"preset": "yesterday", "from": null, "to": null},
  "timezone": "settings",
  "sections": ["summary", "availability", "outages", "incidents", "alarms", "tr101290", "bitrate", "transport", "scte35", "monitoring"],
  "options": {"outage_min_s": 10, "merge_gap_s": 5, "unknown_as": "excluded", "maintenance": "exclude",
              "sla_target_pct": 99.9, "top_n": 10, "detail": "summary"},
  "formats": ["pdf", "xlsx"],
  "schedule": {"enabled": true, "freq": "daily", "at": "07:00", "weekday": 1, "monthday": 1,
               "destinations": ["<email channel id>"], "attach": ["pdf"], "subject": ""},
  "created": 0, "updated": 0, "revision": "..."
}
```

* **Range presets**: `last_1h`, `last_24h`, `today`, `yesterday`, `last_7d`, `this_week`, `last_week`, `last_30d`, `this_month`,
  `last_month`, `custom` (`from`/`to` as local wall time `YYYY-MM-DDTHH:MM` in the report zone, or epoch seconds via the API).
  Calendar presets are evaluated in the report zone at run time; weeks start Monday (ISO 8601). A scheduled run always reports a
  **closed** period (daily -> `yesterday`, weekly -> `last_week`, monthly -> `last_month`), never a partial one.
* **Time zone**: `settings` (default) = the effective zone of the runtime (monolith: process zone, America/New_York on the lab;
  cluster: notification-service `timezone.effective`), or `utc`, or `zone:<IANA>` (validated with `zoneinfo`, same parser as
  `services/notification-service/src/notification_service/timezone.py`). A day is local midnight to local midnight, so DST days are
  23 h or 25 h (America/New_York: 2026-03-08 and 2026-11-01); the report states the zone, offset(s) and the period length in hours.
  All APIs keep UTC epoch seconds; only formatting and period boundaries follow the zone.
* **Scope**: explicit inputs, named input sets (2.2), or all. "All" means every input with data or history in the period, including
  removed ones (shown with "(removed)").
* **Limits**: 50 report definitions, 20 maintenance windows active at once, custom range at most 400 days, at most 5,000 inputs per run.

### 2.2 Input sets (the "group" notion)

There are no groups today. Options:

| Option | Change | Trade-off |
|---|---|---|
| A. **Named input sets owned by the report feature** (recommended for this cycle) | `rpt_sets(id, name, inputs[])` | zero change to input config, xlsx import/export, `LiveSource` CRD; a set can contain removed inputs; but sets do not appear elsewhere in the UI |
| B. `group`/`tags` field on each input | `StreamConfig`, `config.json`, spreadsheets, source-registry, CRD, Overview filters | the right long-term model, but it touches the input editor, which the parallel Admin page design may also change |

Recommendation: **A now**, and if the Admin page cycle adds input tags, a set may later be defined as "tag = X" (additive field
`selector`). Question Q2.

### 2.3 Maintenance windows

`rpt_maintenance(id, name, inputs|sets|all, start, end, recurrence)`; recurrence `none` or `weekly` (weekday + local start time +
duration, in a stated zone). Down time inside a window is **planned**: excluded from the availability denominator and listed as
"planned" in the outage table. Windows may be entered for past periods (so an operator can fix last night's report). Default
`options.maintenance = "exclude"`; `"ignore"` treats windows as normal time. Question Q3.

---

## 3. Metrics and their exact definitions

Every report prints these definitions in a "Definitions" block (PDF last page, XLSX sheet `Definitions`).

### 3.1 Per-second state (one implementation, `streamscope/reporting/state.py`, vendored into metrics-service)

For each input and each second `t` in the period:

| State | Condition |
|---|---|
| `disabled` | the input was disabled (from `rpt_source_history`) |
| `unknown` | enabled, but no sample: the monitor/probe was not running (gap > 5 s between samples, or before the first sample) |
| `no_signal` | a sample exists and it carried no TS packets (`packets` delta 0, i.e. `bitrate_bps = 0`): UDP silence, SRT/RIST reconnecting, input failed |
| `up` | a sample with TS packets |

`errored` (a flag on `up` seconds): `loss_ts_packets > 0` or a positive delta of `cc_errors`, `tei_errors`, `sync_errors` (deltas via
`LAG`, a negative delta is a counter reset and counts 0), or, once G3 exists, a positive P1 TR 101 290 delta in that second.

**Monitor change needed for `no_signal` to be complete**: today an SRT/RIST input that never connected, and an input whose thread
failed (`INPUT_FAILED`, `monitor.py:452`), write no rows, so they would read as `unknown`. Change: `Monitor._idle_sample()` gets a
zero template when `last_sample` is empty, and the manager's 1 s tick calls it for enabled inputs in `failed`/`starting`/`connecting`.
This is the same policy the code already states for reconnects ("the outage is a drop rather than a gap in graphs", `monitor.py:539`).
Graphs therefore show 0 b/s instead of a gap for these states; this is the only visible side effect.

### 3.2 Outages, glitches, incidents

* **Outage** = a maximal run of `no_signal` seconds lasting **>= `outage_min_s` (default 10 s)**. Runs separated by fewer than
  `merge_gap_s` (default 5 s, = the notifier's `RESTORE_AFTER_S`) of `up` are merged into one outage (flapping counts once); the merged
  `up` seconds count as up. The 10 s threshold follows the ITU-T G.826 convention that unavailable time starts after 10 consecutive
  severely errored seconds ([ITU-T G.826, edition 12/02](https://www.itu.int/rec/T-REC-G.826), single source for this choice).
  It is configurable per report (1-300 s) so a team can align it with its notification `input_down_after_s` (15 s by default).
* **Glitch** = a `no_signal` run shorter than `outage_min_s`. Counted (number and seconds) and charged to health (errored seconds),
  not to availability.
* **Incident** (common cause) = outages of >= 2 inputs in scope that start within 60 s of each other: shown once with the list of
  inputs (the lab's 14 h outage of all six UDP inputs is one incident). Display only; it does not change any number.
* Each outage row: input, start, end (or "ongoing"), duration, planned (in a maintenance window) yes/no, reason (from the state at
  the start: "no packets", "SRT/RIST reconnecting", "input failed: <error>", "monitor not running" is never an outage, it is unknown).

### 3.3 Figures per input (and aggregated per set and for the whole report)

| Figure | Definition |
|---|---|
| Period | report range clipped to the input's existence (created/removed) |
| Monitored time `M` | seconds in state `up` or `no_signal` |
| Planned `P` | monitored seconds inside maintenance windows (when `maintenance = exclude`) |
| Down `D` | seconds inside unplanned outages |
| Unknown `U` | seconds in state `unknown` |
| **Availability %** | `(M - P - D) / (M - P) x 100`. With `unknown_as = down`: `D += U` and `M += U` (stricter, for SLA use) |
| Monitoring coverage % | `M / (period - disabled) x 100` (how much of the period the system could see) |
| Health (error-free) % | `(up - errored) / up x 100` |
| Errored seconds, glitches | counts |
| Outages | count of unplanned outages; longest outage |
| **MTBF** | `(M - P - D) / outages` (mean up time between failures); "> period" when there were none |
| **MTTR** | `D / outages` (mean outage duration); "–" when none |
| SLA | met / missed against `sla_target_pct` (default 99.9) |
| Status now | current state at generation (running, down since ..., disabled, removed): only in on-demand reports whose period ends now |
| Aggregate (set, all) | time-weighted: sums of seconds over inputs, then the same formulas; plus "inputs meeting SLA n/m" and the worst input |

Alarm-based figures:

| Figure | Definition |
|---|---|
| Alarm counts by severity and code | rows in the alarm store in the period, by priority (P1 critical, P2 warning, P3 info) and code. Labelled **"alarm events"**: rows are rate-limited to one per code+PID per 10 s, so they measure how long a condition persisted, not how many errors occurred |
| TR 101 290 P1/P2/P3 error counts | from `rpt_tr101290_15m` (exact counter deltas) where it covers the period; for earlier periods the alarm-event counts of TR 101 290 codes, marked "approximate" |
| Top offenders | top `top_n` inputs by down time, by outage count, by errored seconds, by P1 alarm events |
| Bitrate | min / average / max of the 1 s values (exact from the 15 min aggregates), and **p95 of 1-minute averages** (from 1-minute data while it exists, 30 days; beyond that p95 of 15-minute averages, marked) and the expected bitrate if configured |
| Transport (SRT/RIST inputs) | packets unique/lost/retransmitted/dropped (not recovered)/belated, loss % = lost / (unique + lost), unrecovered % = dropped / unique, RTT avg/min/max, from `srt_metrics` / `srt_1m` |
| Network (UDP/RTP) | lost TS packets, MDI DF max, MLR max, PCR OJ max, socket drops (monitor-side) |
| SCTE-35 | events by command (`splice_insert`, `time_signal`, ...) per input; the event list is in CSV/XLSX only |
| Monitoring health | monitor restarts (SERVICE_START/STOP, unclean starts), host CPU p95 and max, memory max, kernel/NIC drop events. In the cluster: per node from health-service. Separates "the stream was down" from "we could not see it" |

---

## 4. Data layer: new aggregates

### 4.1 Tables (monolith SQLite; the cluster equivalents in 4.3)

```
rpt_intervals(stream_id, state, start, end, reason, name)      -- state: no_signal | unknown | disabled ; end NULL = open
              PRIMARY KEY(stream_id, start, state); INDEX(start)
rpt_15m(stream_id, bucket,                                      -- bucket = epoch of a UTC quarter hour
        up_s, no_signal_s, unknown_s, errored_s, glitches, glitch_s,
        br_n, br_sum, br_min, br_max, loss_ts, cc, tei, sync, socket_drops,
        df_max, mlr_max, pcr_oj_max,
        srt_unique, srt_lost, srt_dropped, srt_retx, srt_belated, rtt_sum, rtt_n, rtt_min, rtt_max,
        alarms_p1, alarms_p2, alarms_p3, scte35_n,
        PRIMARY KEY(stream_id, bucket))
rpt_codes_15m(stream_id, bucket, kind, code, priority, n)      -- kind: alarm | scte35 | tr101290
rpt_tr101290_15m  -> folded into rpt_codes_15m with kind='tr101290' (exact counter deltas)
rpt_source_history(ts, stream_id, name, enabled, removed)       -- one row per change
rpt_sets, rpt_maintenance, rpt_definitions, rpt_runs           -- configuration and run log
rpt_meta(key, value)                                            -- rollup watermark, backfill progress, schema version
```

Why 15 minutes: every IANA zone offset is a multiple of 15 minutes, so local day/week/month boundaries always fall on a bucket edge
(an hourly bucket breaks India +05:30 and Nepal +05:45). Outage and unknown time come from `rpt_intervals` and are exact to the
second for any custom range; the counters in `rpt_15m` are exact for ranges on quarter-hour edges, and custom edges are rounded to the
nearest quarter hour (stated in the report).

Volume: 16 inputs -> 1,536 `rpt_15m` rows/day, 615 k rows in 400 days (about 150 MB with codes). 1,000 sources -> 96 k rows/day,
38 M in 400 days (cluster, PostgreSQL, monthly partitions).

### 4.2 Monolith rollup (`streamscope/reporting/rollup.py`, a daemon thread started by `MonitorManager`)

* Every 60 s: for each input, read the 1 s rows from the watermark to `now - 90 s` (at most one quarter hour per input per
  transaction), run them through `state.py`, upsert `rpt_15m`, extend/close `rpt_intervals`, count alarm and SCTE-35 rows into
  `rpt_codes_15m`, fold `srt_metrics` minutes. Idempotent (recomputes whole buckets, `INSERT ... ON CONFLICT DO UPDATE`).
* Also every 60 s: compare the input configuration with the last `rpt_source_history` row per input and append changes.
* **Own read connection**: a second SQLite connection (`mode=ro`, WAL readers do not block the writer) for the scans; only the small
  upserts take `Store.lock`, so telemetry writes (`Store.metric`, every second per input under the same lock) are never blocked by a
  long scan. Upserts are batched per input per quarter hour (< 5 ms).
* **Backfill** at first start: walk from the oldest raw row to the watermark, one input-hour per step, sleeping 50 ms between steps,
  progress in `rpt_meta` (resumable after restart). Estimate on the lab: 35.7 M rows, about 10-15 min of one core at low priority
  (scan rate measured 0.7 M rows/s). Reports for not yet backfilled periods say "being prepared (n %)".
* **TR 101 290 exact counts (G3)**: `Monitor._check_alarms` already computes per-code deltas every second (`monitor.py:1166-1171`);
  add a per-minute accumulator flushed with `pid_metrics` (`monitor.py:995-1005`) through a new `Store.tr101290_minute(stream_id, ts,
  {code: (priority, n)})` into `rpt_codes_15m`. `ProbeStore` (probe-worker) inherits from the monolith `Store` interface: it needs a
  no-op default so probe-worker keeps working until it publishes the data (4.3).
* **Retention**: `rpt_*` data 400 days (`report_retention_days`, new key in `config.json`, default 400), pruned hourly by the rollup
  thread in 5,000-row batches. Definitions, sets and windows are never pruned. Generated files in `<db dir>/reports/` 90 days
  (`report_file_days`).
* `clean_database` (`DELETE /api/database`, scope `all`) also clears `rpt_15m`, `rpt_codes_15m`, `rpt_intervals`, `rpt_runs` (not the
  definitions); `delete_stream_history` (scope `stream`) clears that input's `rpt_*` rows. Both stay additive in their JSON result.

### 4.3 Cluster: who owns which part

| Data | Owner | Change |
|---|---|---|
| `rpt_15m` (state, bitrate, network, SRT columns), `rpt_intervals` | **metrics-service** (it owns telemetry and already runs the rollup CronJob `metrics-service-rollup`) | new tables `report_15m`, `report_intervals` (schema step 2, expand only), computed by the rollup job from `samples_1s` with the vendored `state.py`; backfill from the 8 days of raw rows; retention `MS_REPORT_RETENTION_DAYS` = 400; new read API (5) |
| alarm counts per 15 min | **alarm-service** | new table `alarm_counts_15m` maintained on insert (same transaction as the alarm row) + backfill from `alarms`; retention 400 d; `GET /v1/alarms/counts` |
| SCTE-35 counts | **scte35-service** | `GET /v1/scte35/counts` from its events (30 d), plus `counts_15m` with 400 d retention |
| TR 101 290 exact counts | **metrics-service** stores; **probe-worker** publishes `si.telemetry.tr101290` (additive schema in `telemetry.consumer.schema.json`) | phase 2 (work stream W6). While the monolith runs inside the cluster as legacy-core, its `rpt_codes_15m` rows reach metrics-service through a **new** legacy-bridge release `legacy-bridge-tr101290` (table spec, like cycles 8-10 added theirs; soaked releases are not touched) |
| source history | **report-service** consumes `si.v1.source.changed` | `report.source_history` |
| host/node coverage | **health-service** | `GET /v1/health/coverage?from&to` (events and host stats aggregated); additive |
| definitions, sets, windows, runs, schedules, files | **report-service** (new) | database `report`; files on the blob store (`si-storage`, fs backend on the NFS RWX PVC, root `reports/`) |
| email sending and its secrets | **notification-service** | new internal `POST /v1/notifications/deliver` (5.3) |

---

## 5. APIs

### 5.1 Monolith (`app.py`; JSON-only guard on every POST, same as `/api/notifications/test`)

| Method and path | Purpose |
|---|---|
| `GET /api/reports/capabilities` | `{pdf: bool, xlsx: true, timezone: {effective, mode}, data_from: <oldest rollup ts>, backfill: {done, pct}, tr101290_exact_from, destinations: [{id, name}] (email only, no secrets)}` |
| `GET /api/reports/definitions`, `POST /api/reports/definitions` (create or update, `revision` for optimistic concurrency), `DELETE /api/reports/definitions/{id}` | definitions |
| `GET|POST /api/reports/sets`, `DELETE /api/reports/sets/{id}` | input sets |
| `GET|POST /api/reports/maintenance`, `DELETE /api/reports/maintenance/{id}` | maintenance windows |
| `POST /api/reports/run` body `{definition | id, overrides}` | runs synchronously and returns the **report JSON** (5.4) for the HTML view; budget 10 s, else `202 {run_id}` |
| `POST /api/reports/export` body `{definition | id, format: pdf|xlsx|csv|html}` | creates a run, returns `{run_id}`; files are produced in a worker thread (one at a time) |
| `GET /api/reports/runs?limit=`, `GET /api/reports/runs/{id}` | run log: status, period, who/what triggered (UI, schedule), sizes, delivery result |
| `GET /api/reports/runs/{id}/file?format=` | download (`Content-Disposition: attachment`) |
| `POST /api/reports/definitions/{id}/send` body `{to?}` | send now to the schedule's destinations (or a test address, like the email test) |

Monolith modules: `src/streamscope/reporting/` (new package): `state.py` (pure), `rollup.py`, `store.py` (rpt tables), `compute.py`
(report JSON from aggregates, pure), `periods.py` (presets, zones, DST), `schedule.py`, and the shared renderer (8). `app.py` gains
the routes above; `monitor.py` gains the idle-sample change (3.1), the TR 101 290 minute accumulator (4.2) and starts the rollup and
scheduler threads; `store.py` gains `tr101290_minute` and the clean/delete hooks; `notify.py` gains attachments (6).

### 5.2 Cluster (report-service `/v1/reports/*`, legacy `/api/reports/*` routed to it by an HTTPRoute)

Same resources under `/v1/reports/...`, plus upstream reads (cluster-internal, not exposed by the Gateway):

* metrics-service `GET /v1/reports/states?sources=a,b&from=&to=` -> intervals; `GET /v1/reports/aggregates?sources=&from=&to=&step=900`
  -> `report_15m` rows (step may be 900, 3600, 86400 aligned to a zone: `tz=America/New_York`); `GET /v1/reports/bitrate-p95?...`
  (from `samples_1m`).
* alarm-service `GET /v1/alarms/counts?sources=&from=&to=&step=&by=source,code,priority`.
* scte35-service `GET /v1/scte35/counts?...`.
* health-service `GET /v1/health/coverage?from=&to=`.
* source-registry `GET /v1/sources` (names, enabled) and the `si.v1.source.changed` stream.
* notification-service `GET /v1/notifications/settings` (`timezone.effective`, email destinations without secrets),
  `POST /v1/notifications/deliver`.

Requests for many sources are paged (500 sources per call) and run in parallel (4). Rule 4.4 of the migration plan applies: additive
only, tolerant readers, N-1 compatible. A report-service that finds an upstream without the new endpoint (older version) renders the
section as "not available from <service> <version>" instead of failing.

### 5.3 Email delivery

* The report email body is a **summary** (period, zone, the KPI table per input up to 50 rows, top offenders, link to the full report
  when `public_url` is set), rendered with the cycle 17 email styles (tables, inline CSS, no images, under 90 KB). PDF/XLSX/CSV are
  **attachments**.
* `notify.py`: `build_message(channel, payload, include_bcc=False, attachments=())` (additive: list of `(filename, mime, bytes)`),
  `send_email(...)` unchanged signature plus the payload carrying attachments; Graph path sends the same MIME. **Attachment budget:
  3 MB total**; Graph needs an upload session above 3 MB per attachment
  ([Microsoft Graph, large attachments](https://learn.microsoft.com/en-us/graph/outlook-large-attachments), single source), and many
  SMTP relays reject large mail. If the files exceed it, the mail carries the summary plus a link (needs `public_url`) and says so.
* Pacing: report mails bypass the per-alarm grouping but respect the per-destination "one mail per minute" limit
  (`min_interval_s`); they queue behind alarm mails, never replace them. Failures appear in the existing delivery status/dead letter
  with type `report`.
* Cluster: report-service never holds SMTP/Graph secrets; it calls `POST /v1/notifications/deliver {destinations, subject, text, html,
  attachments[base64]}` (cluster-internal Service, NetworkPolicy allows report-service only; body limit 5 MB). notification-service
  renders nothing, it only sends.

### 5.4 Report JSON (the single intermediate format)

`compute.py` produces one JSON document; HTML, PDF, CSV and XLSX are all rendered from it, so all formats agree:
`{meta: {name, period: {from, to, zone, offsets, hours, rounded}, generated, instance, version, definitions, data_notes[]},
summary: {...}, inputs: [{id, name, removed, figures..., sla}], sets: [...], outages: [...], incidents: [...],
alarms: {by_severity, by_code, top}, tr101290: {exact_from, rows}, bitrate: [...], transport: [...], scte35: [...],
monitoring: {...}}`. `data_notes` lists every caveat that applies (approximate TR 101 290, rounded custom edges, backfill pending,
unknown time present, p95 from 15-minute data).

---

## 6. Scheduling

* Frequencies: daily (at HH:MM local), weekly (weekday + time), monthly (day 1-28 + time; "last day" via `monthday = -1`). Times are
  in the definition's zone; a time that does not exist on a DST day runs at the next valid minute, a repeated one runs once.
* Monolith: a scheduler thread (`reporting/schedule.py`) wakes every 30 s, computes due runs from the definitions and `rpt_runs`
  (last scheduled period), so a restart neither loses nor duplicates a run: after downtime it runs missed periods once (at most the
  last 7 per definition). One run at a time; generation runs at `os.nice(10)` in a thread (WeasyPrint is CPU-bound but short).
* Cluster: report-service Deployment with 2 replicas; the scheduler runs only in the Lease holder (same pattern as
  notification-service); the run is claimed in PostgreSQL (`INSERT ... ON CONFLICT DO NOTHING` on `(definition_id, period_start)`), so
  a leader change cannot send twice. Rendering runs in a bounded in-process pool (2 per replica). KEDA is **not** needed: scheduled
  load is a few runs per day; HPA on CPU (2-4) covers on-demand peaks.
* "Send now" and "test" use the same path with `trigger = manual`.

---

## 7. Where it runs and why (cluster)

**Decision: a new `report-service`** (API + scheduler + renderer), not an extension of alarm- or metrics-service.

| Option | For | Against |
|---|---|---|
| **New report-service** (chosen) | composes data owned by five services without taking ownership of any; the PDF engine (Pango, fonts, about 60-80 MB) and bursty CPU stay out of the hot ingest paths; independent rollout/rollback; the natural home for cycle 20's PQ report runs as well | one more deployable and database |
| Extend alarm-service | already has a spreadsheet report (`/v1/alarms/report`) | would read metrics, SCTE-35 and health data it does not own; mixes a latency-sensitive ingest with rendering |
| Extend metrics-service | owns most of the volume | same ownership problem; its query Deployment scales on CPU for UI graphs; rendering spikes would hurt graphs |

Aggregation stays with the data owners (metrics-service computes availability from its own samples; alarm-service counts its own
alarms). report-service only composes, renders, schedules and stores runs. At 1,000 sources a 30-day all-inputs report reads about
2.9 M `report_15m` rows (one indexed range scan per monthly partition, expected under 3 s on the cluster PostgreSQL, to be measured in
the cluster tests), the alarm counts (about 100 k rows) and renders a PDF whose per-input table is paged (about 20 pages); per-input
detail sections are limited to `top_n` inputs plus any input that missed its SLA, while CSV/XLSX contain every input.

Scaling signals: report-service HPA CPU (min 2, max 4); metrics-service rollup CronJob duration (alert if a run exceeds 50 % of its
interval); no new NATS stream (report-service consumes the existing `si.v1.source.changed`).

---

## 8. Shared report rendering (with cycle 20, PQ report builder)

### 8.1 PDF engine decision

| Engine | Footprint | Verdict |
|---|---|---|
| **WeasyPrint** (HTML + CSS paged media -> PDF, BSD licence) | pure Python wheel + system **Pango >= 1.44**; Python >= 3.10 ([WeasyPrint docs, first steps](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html)). Rocky 9 AppStream ships pango 1.48.7 (checked read-only on the lab with `dnf --cacheonly list`, not installed there today); Debian-based service images get it with `apt-get install libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core` | **chosen**: one HTML template serves screen, email preview and PDF; SVG charts render natively; no browser process |
| Headless Chromium (print to PDF) | 300+ MB, not in Rocky base repos (EPEL), a browser process per render, sandbox flags in containers | rejected: heavy, security surface |
| wkhtmltopdf | archived upstream, old QtWebKit | rejected: unmaintained |
| ReportLab | no HTML; a second layout implementation | rejected: two templates to keep in sync |
| Browser "Print / Save as PDF" | nothing to install | kept as the **fallback** for on-demand PDF when WeasyPrint is absent (print stylesheet), not usable for scheduled mail |

WeasyPrint is an **optional** dependency in the monolith (`pip install streamscope[pdf]`, extra `pdf = ["weasyprint>=66,<80"]`;
exact pin chosen by the coder from the then-current release): `capabilities.pdf` is false without it, the UI then offers
"Print / Save as PDF" and scheduled mails attach XLSX/HTML instead of PDF. On the lab, enabling PDF needs `dnf install pango` plus a
font package (`dejavu-sans-fonts`): an install on the production host, so it needs the user's approval (Q4).

### 8.2 Package `streamscope/reporting/render/` (shared)

* `html.py`: a tiny element builder (`h(tag, attrs, *children)` with `html.escape`), page skeleton, `table(columns, rows)`,
  `kpi_tiles()`, `definitions()`. No Jinja2 (no new dependency; the email renderer in `notify.py` already works this way).
* `svg.py`: server-side inline SVG charts: horizontal availability bar per input, outage timeline (lanes per input, like the alarm
  timeline), daily availability bars, bitrate min/avg/max band. Colours from a report palette with light-paper values (PDF and email
  are always light); the in-app HTML view uses the app's CSS variables instead, so it follows the light/dark theme.
* `report.css`: print CSS (`@page` A4/Letter by locale of the zone: Letter for America/*, A4 otherwise; header/footer with page
  numbers, period, zone, instance).
* `pdf.py`: `available() -> bool`, `to_pdf(html) -> bytes` (WeasyPrint, `base_url=None`, no network fetches: a `url_fetcher` that only
  serves inline data, so a report can never make an outbound request).
* `tables.py`: CSV (one file per section, zipped as `report-<name>-<period>.zip`, UTF-8 with BOM for Excel, ISO local times with
  offset plus an epoch column) and XLSX via **openpyxl** (already a monolith dependency): sheets Summary, Inputs, Outages, Incidents,
  Alarms, TR101290, Bitrate, Transport, SCTE35, Monitoring, Definitions; frozen header and auto-filter like `spreadsheets.write_inputs`;
  durations as Excel time values, percentages as numbers with a % format.

Cycle 20 uses the same package for PQ reports (its own `compute`, same `render`). Whichever cycle merges first creates
`reporting/render/`; the other only adds. The services vendor `streamscope/reporting` through their existing `prepare-context.sh`
mechanism (as notification-service vendors `notify.py`), so there is one renderer in both runtimes.

---

## 9. UI

To keep conflicts with the parallel UI designs small, almost all new code goes into **new files**.

| File | Change |
|---|---|
| `static/index.html` | one tab button `<button class="tab" data-view="reports">Reports</button>` placed after `Health` (line 34) and one `<section id="reports" class="view">` placed after `#health`; one `<script src="/reports.js" defer>` after `app.js` |
| `static/reports.js` (**new**, about 900 lines) | `RP` state; `loadReports()`, `renderReportList()`, `editReport(def)`, `saveReport()`, `deleteReport(id)`, `runReport()`, `renderReport(json)` (KPI tiles, inputs table sortable, outages table, incidents, alarms by severity/code, TR 101 290, bitrate, transport, SCTE-35, monitoring, definitions), `exportReport(fmt)` (polls the run, then downloads), `printReport()` (fallback), `loadRuns()`, `editSchedule()`, `sendReportNow(id)`, `loadSets()/saveSet()`, `loadMaintenance()/saveMaintenance()`, `rangeFromPreset(preset, zone)`; it registers itself with `window.siViews.reports = {show: loadReports}` |
| `static/app.js` | **two lines only**: `show()` (line 156) calls `window.siViews?.[view]?.show?.()` for unknown views; `openFromHash()` (line 6656) adds `'reports'` to its list and forwards `#reports/<run_id>` (deep link used in report mails) |
| `static/styles.css` | a `/* Reports */` block at the end: `.report-*` classes using only the theme variables (`docs/ui-theme.md`), and an `@media print` block that hides the header, tabs and controls and prints `#reports .report-doc` only |
| `static/reports-guide.html` (optional, **new**) | definitions and how-to, linked from the view (like `notifications-guide.html`) |

Layout of the Reports view: left column "Reports" (saved definitions, "New report", recent runs); main area: editor (name, scope
picker with inputs and sets, range preset or custom from/to, zone select with "Settings (America/New_York)", UTC and a zone search,
sections checkboxes, options, schedule card with email destinations from the notification settings) and below it the rendered report
with buttons **Run**, **PDF**, **XLSX**, **CSV**, **Print**, **Send now**. Maintenance windows and input sets are two small cards in
the same view. Times in the rendered report are shown in the report zone (not the browser zone) with the zone named in the header.

web-ui chart: add `/reports.js` (and `/reports-guide.html`) to `route.exactPaths` in `deploy/web-ui/values.yaml` (an upgrade with
`--reuse-values` keeps the old list: same note as release 1.0.1).

---

## 10. Work streams and file ownership

| WS | Content | Files (only these) | Depends on |
|---|---|---|---|
| W0 | shared renderer (with cycle 20) | `src/streamscope/reporting/render/*`, `tests/cycle22/test_render_*.py` | – |
| W1 | monolith data layer: `state.py`, `rollup.py`, `store.py` (rpt tables), backfill, retention; `monitor.py` idle-sample and TR 101 290 accumulator; `store.py` hooks | `src/streamscope/reporting/{state,rollup,store}.py`, `src/streamscope/monitor.py` (3 places), `src/streamscope/store.py` (3 places), `tests/cycle22/test_state.py`, `test_rollup.py` | – |
| W2 | monolith compute, periods, API, scheduler, email attachments | `src/streamscope/reporting/{compute,periods,schedule,api}.py`, `src/streamscope/app.py` (routes), `src/streamscope/notify.py` (`build_message` attachments, `send_report`), `pyproject.toml` (0.16.0, extra `pdf`) | W0, W1 |
| W3 | UI | `static/index.html` (3 lines), `static/reports.js`, `static/app.js` (2 lines), `static/styles.css` (append), `static/reports-guide.html`, `tests/cycle22/ui/*` | W2 API contract |
| W4 | metrics-service 1.2.0: `report_15m`, `report_intervals`, rollup extension, report read API | `services/metrics-service/**`, `deploy/metrics-service/**` | W1 (`state.py` vendored) |
| W5 | report-service 1.0.0 (new), alarm-service 1.2.0 counts, scte35-service 1.1.0 counts, health-service 1.1.0 coverage, notification-service 1.2.0 deliver | `services/report-service/**`, `deploy/report-service/**`, the named services' `src`, `api/openapi.yaml`, charts | W0, W2 (compute vendored), W4 |
| W6 (phase 2) | exact TR 101 290 in the cluster: probe-worker 1.3.0 publishes `si.telemetry.tr101290`; metrics-service stores; legacy-bridge 1.4.0 table spec + new release `legacy-bridge-tr101290` | `services/probe-worker/**`, `services/legacy-bridge/**`, `deploy/legacy-bridge/values-tr101290.yaml` | W4 |

Shared files edited only by the main session at merge: `docs/migration-plan.md` (catalogue row 15 `report-service`, Appendix A
`/api/reports/*` -> report-service), `deploy/README.md`, `deploy/platform/*` (CNPG role and database `report`), release notes.

Ordering against the other parallel UI designs: W3 touches `index.html` in two places (tab bar, sections) and `app.js` in two lines; it
can merge in any order after the Admin and Health page designs as long as the tab order is agreed (Reports after Health).

### Version bumps

| Component | From | To |
|---|---|---|
| monolith `streamscope` / legacy-core image | 0.15.0 | **0.16.0** (main session renumbers if another cycle lands first) |
| web-ui | 1.2.0 | **1.3.0** (chart 0.3.0: exactPaths) |
| metrics-service | 1.1.2 | **1.2.0** (chart 0.3.0; schema step 2, expand only) |
| alarm-service | 1.1.2 | **1.2.0** |
| scte35-service | 1.0.2 | **1.1.0** |
| health-service | 1.0.1 | **1.1.0** |
| notification-service | 1.1.0 | **1.2.0** (internal deliver endpoint; vendored `notify.py` with attachments) |
| report-service | – | **1.0.0** (chart 0.1.0) |
| probe-worker, legacy-bridge (W6) | 1.2.0 (HEAD), 1.3.0 | 1.3.0, 1.4.0 |

Rollback: every change is additive. Monolith 0.15.0 ignores the `rpt_*` tables and the new `config.json` keys; rolling back loses only
reports and schedules. metrics-service 1.1.x ignores the new tables (expand-only migration). An old notification-service without
`/deliver` makes report-service mark the delivery as failed, not crash.

---

## 11. Test plan

### 11.1 Offline unit tests (monolith, `tests/cycle22/`, stdlib `unittest`, no network)

* `test_state.py`: synthetic 1 s sequences -> states, outages (threshold, merge gap, flapping), glitches, unknown gaps from timestamp
  gaps, counter resets, errored seconds; property test: `up + no_signal + unknown + disabled = period` for random sequences.
* `test_periods.py`: every preset in America/New_York, UTC, Asia/Kolkata (+05:30), Asia/Kathmandu (+05:45), Australia/Lord_Howe
  (30-minute DST); DST days 2026-03-08 (23 h) and 2026-11-01 (25 h); weeks start Monday; monthly `-1`.
* `test_rollup.py`: rollup on a temporary SQLite with generated rows equals a brute-force computation from raw rows; idempotent
  re-run; backfill resumes after interruption; retention prunes in batches; `clean_database` and `delete_stream_history` include the
  new tables; rollup never holds `Store.lock` longer than 20 ms (instrumented lock).
* `test_compute.py`: availability, MTBF, MTTR, maintenance exclusion, `unknown_as`, aggregates per set, top offenders, incidents;
  golden report JSON for a fixed dataset.
* `test_render_*.py`: golden HTML, CSV (zip contents), XLSX (openpyxl reads back values and number formats); PDF smoke test (skipped
  without WeasyPrint): page count, text extraction of the KPI table, no external URL fetched (fetcher counts calls).
* `test_api_reports.py`: validation errors (unknown zone, range > 400 days, too many definitions), JSON-only guard, revision conflict,
  `capabilities.pdf` false without WeasyPrint.
* `test_email_report.py`: `build_message` with attachments (MIME structure, filenames, base64), size budget fallback to link,
  `test_webhooks_unchanged.py` from cycle 17 still green (Teams/Slack/Telegram bytes unchanged).
* `test_schedule.py`: due computation across DST, missed runs after downtime (max 7), no duplicate after restart.
* Performance test: 16 inputs x 35 days of generated 1 s rows (about 48 M rows, built once in a temp dir) -> backfill time, then a
  30-day all-inputs report under **2 s** and a 400-day report from `rpt_15m` under **3 s**.

### 11.2 UI screenshot tests (`tests/cycle22/ui/`, same method as `tests/ui-theme`)

The real monolith run locally with a seeded database plus a headless browser: Reports view empty state, editor, rendered report,
schedule card, maintenance card, at 1280 px and 390 px, **light and dark**; contrast check of the new `.report-*` colours with
`tests/ui-theme/contrast.py`; the print stylesheet rendered to PDF by the browser (fallback path) shows only the report.

### 11.3 Service tests (offline, per service)

metrics-service: rollup parity with the monolith `state.py` on the same rows (vendored module hash check), schema migration expand
test, API contract (`openapi.yaml`). alarm-service: counts table consistent with `alarms` after inserts and retention. report-service:
compose with fake upstreams, upstream missing endpoint -> section note, leader-only scheduler, run claim uniqueness, deliver call
shape. notification-service: `/deliver` sends through SMTP fake and Graph fake, size limit, not reachable from the Gateway route.

### 11.4 Lab verification (needs the user's approval: upgrade of the production host)

Read-only before upgrade (already done, section 0.3 numbers are the reference). After installing 0.16.0 (wheel, backup of
`/tsanalyser/lib/streamscope/streamscope.db` is **not** needed for an additive schema but a copy of `config.json` is taken, as in the
1.1 upgrade):
1. `GET /api/reports/capabilities` until `backfill.done`; record backfill duration and that no `RECEIVER_BACKLOG` / `telemetry_drops`
   increase occurred during backfill (compare 1 h before and during).
2. Report "sports1, last 30 days": outage of 50,757 s on the date found in 0.3, availability consistent with 51,577 no-signal seconds
   (two outages), and the six UDP inputs grouped as one incident.
3. Same numbers in HTML, CSV, XLSX and PDF (PDF only if pango is approved).
4. A scheduled daily report to a test address through the Mailpit tunnel method of cycle 17 (temporary, removed afterwards), with
   PDF attachment; no email destination saved permanently unless the user asks.
5. Response time of `POST /api/reports/run` for all 16 inputs over 30 days (target under 2 s).
No POST is sent to the lab before the upgrade is approved.

### 11.5 Cluster (one cycle at a time, per CLAUDE.md)

Install the bumped services, seed 1,000 sources with `si-loadgen` for 24 h, check rollup job duration, the 30-day report time
(target under 10 s for 1,000 sources), the scheduler single-send across a leader kill, and rollback of report-service and
metrics-service individually (N-1).

---

## 12. Trade-offs of the major decisions

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Source of availability | per-second samples (what the monitor saw) | alarm rows (`NO_SIGNAL`, `INPUT_RECONNECT`) | alarms are rate-limited and point events with no end; samples give exact intervals and work for backfill |
| Down threshold | 10 s, configurable, merge 5 s | the notifier's 15 s | a recognised convention (G.826) and close to the notifier; reports state their thresholds, so both views are explainable |
| Unknown time | excluded by default, shown as coverage | counted as down | the monitor being down is not the stream being down; SLA users can switch to strict |
| Aggregation grain | 15 min + exact intervals | 1 h or 1 min | 15 min fits all zone offsets; 1 min is 15x the rows for no reporting gain; intervals keep outage precision to the second |
| Long retention | 400 days for aggregates only | raise raw retention | raw 1 s for 400 days is about 500 M rows on the lab; aggregates are about 0.6 M |
| Cluster ownership | new report-service composing owners' aggregates | extend alarm/metrics service | data ownership rule and isolation of the PDF engine |
| PDF | WeasyPrint, optional | Chromium; ReportLab | small, one HTML template; optional so no install is forced |
| Groups | report-owned input sets | tags on inputs | no change to input config now; tags can come later as a selector |
| TR 101 290 counts | new exact per-minute counts, alarm-based fallback marked approximate | alarms only | alarm rows undercount bursts; exactness matters for P1 reporting |
| Email | summary body + attachments <= 3 MB, else link | full report in the body | Gmail clipping at about 102 KB (cycle 17 2.2) and Graph's 3 MB single-request attachment limit |

---

## 13. Sources

* ITU-T G.826 (12/02), availability and unavailable-time convention: https://www.itu.int/rec/T-REC-G.826 (single source for the 10 s
  default).
* WeasyPrint installation and requirements (Python >= 3.10, Pango >= 1.44): https://doc.courtbouillon.org/weasyprint/stable/first_steps.html
  (single source; Rocky 9 pango 1.48.7 verified on the lab package index).
* Microsoft Graph large attachments (3 MB single-request limit): https://learn.microsoft.com/en-us/graph/outlook-large-attachments
  (single source).
* Repository: `src/streamscope/store.py`, `monitor.py`, `notify.py`, `app.py`; `services/metrics-service/src/metrics_service/{schema,rollup,config}.py`;
  `services/alarm-service/src/alarm_service/{config,report}.py`; `services/health-service/src/health_service/tz.py`;
  `services/notification-service/src/notification_service/timezone.py`; `docs/design/email-notification-design.md`; `docs/release-1.0.md`.

---

## 14. Questions for the user (recommended default in bold)

1. **Q1 Definition of "down"**: an outage is >= **10 s** without TS packets, flaps closer than 5 s merged, monitor-down time
   **excluded** (shown as coverage) rather than counted as down. Accept?
2. **Q2 Groups**: **report-owned named input sets now**; tags on inputs later (possibly with the Admin page work)?
3. **Q3 Maintenance windows**: include **one-off and weekly windows, excluded from availability** by default?
4. **Q4 PDF on the lab**: approve installing `pango` and `dejavu-sans-fonts` (Rocky AppStream) with the 0.16.0 upgrade? **Yes**; without
   it PDF falls back to browser print and scheduled mails attach XLSX.
5. **Q5 Cluster ownership**: **new report-service** (plus small additive endpoints in metrics, alarm, scte35, health, notification
   services), with the exact TR 101 290 counts in the cluster as **phase 2**?
6. **Q6 Existing retention bug (F1)**: the monolith prunes its old tables only at shutdown (DB grew from 2.6 to 6.25 GB). **Add an
   hourly batched prune in 0.16.0** (behaviour change: the database stops growing past 30 days between restarts)?
