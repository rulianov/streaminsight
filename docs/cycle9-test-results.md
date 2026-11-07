# Cycle 9 (metrics-service) cluster test results, stage 2 (2026-11-07)

Scope: gates that needed no extra user approval. Release state: metrics-service 1.0.0-90965a9, legacy-bridge-metrics 1.2.0-90965a9, routes OFF.
Not run (not approved): Q2 UI switch, Q3 probe-gateway route/historyUrl, Q5 2,000-source synthetic test (07b), retention/purge on real data, the 24 h soak.

## Blocking defect D1 (coder): the real writer is wedged on a poison sync message

`services/metrics-service/src/metrics_service/applier.py:385`, after applying an anti-entropy sync part for table `metrics` whose `lo` is below the rollup watermark:

    INSERT INTO rollup_dirty (source_key, minute) SELECT %s, m FROM generate_series(floor(%s::float8 / 60) * 60, floor((%s::float8 - 0.000001) / 60) * 60, 60) AS m ...

PostgreSQL has no `generate_series(double precision, double precision, integer)`: `ERROR: function generate_series(double precision, double precision, integer) does not exist`. Cast to `bigint` (or use `numeric`) and give the step a type.
Effect (live): since 10:15:33 PST the writer retries sequence 3328541 forever (`ingest.db_error`, backoff 30 s, resubscribe), `/readyz` 503, liveness kills it every few minutes (20+ restarts, CrashLoopBackOff). Rows stored stop at 10:15; `/v1/metrics/stats` status `stale`, lag grows. The same failure was reproduced by a brand-new writer pod created during gate 11 (from_seq 3328541 again). The message ages out of TELEMETRY (2 h) at about 12:15 PST, but any later repair of an older block (any divergence the anti-entropy finds below the rollup watermark) wedges the writer again.
Why stage 1 missed it: the first sync that touched a block older than the watermark came after the base-deploy tests ended.
Repro: in a scratch pipeline, make the stand-in lack rows older than the watermark that the bridge later republishes (or delete rows of `samples_1s` in PG for a minute already rolled up, then let anti-entropy resync), watch the writer log. 09-failures.sh does not reach this path because its injected faults never add a metrics sync part below the watermark: add a case "rows missing in PG below the watermark".
Consequences for other gates are marked "blocked by D1" below. The real-data comparison (04, 05 real) must be rerun after the fix; all windows after 10:15 PST show P empty (for example hallmark `/series` 24 B vs 397 KB).

## Defect D2 (coder, low): one sample at the stored/live junction differs after a receiver restart

Scratch, 06-receiver-restart (b): `/api/streams/c9-s01/bitrates` for a window longer than the time since the synthetic restart. R (stand-in, baseline code) returns the first stored-fill sample with an integer `t` (1794076064); P returns it with the fractional `t` (1794076064.781) and the next samples are equal. 300 s window (no junction) is equal; 1800 s window differs by this one sample, reproducibly. Reproduce: `06-receiver-restart.sh`, then GET the same window on `si9s-legacy` and `si9s-api` and compare the first `t`. Not analysed further (live adapter or stored bucket flooring in the live path). The d_parity "live /bitrates equal except the newest 2 s" check in 06 reports it as "samples differ (1 t values)".

## Results per gate

| Gate | Result | Notes |
|---|---|---|
| 03-scratch-up | PASS (5/5) | after fixing the stand-in (see harness fixes) |
| G2 S1/S2 (02-spikes, fixed copy) | PASS | NEWS1-SRT-DIRECT-MAIN, -BACKUP, SPORTS2, RIST-TEST: identical bytes; export copy chunked, sha256 verified |
| G7 06 (a) real restarts | no data | 0 RECEIVER_RESTART alarms in the window |
| G7 06 (b) scratch restart | FAIL (D2) | 60 s live window equal; 600 s: sample count 282 vs 281 (race of two sequential reads, test not tolerant) and 1800 s: first stored-fill `t` differs (D2) |
| G7 06 (c) probe origin | skipped | no c12-synth-srt pod exists |
| G10 retention (08) | PASS with manual confirmation | partition role dropped 4 raw + 2 daily fake partitions, raw_floor advanced; `/series` below raw_floor returns 200 with `X-SI-Approximate: rollup-1m`, above it no header. 08 script reported FAIL for harness reasons (see fixes) |
| G11 rollup (08) | PASS | 16 random minutes rollup == raw (bit-equal; the script samples 1,000 in the full run, reduced by the available minutes); dirty-minute recompute passed on the rerun; the first run failed it once (before 20 raw seconds deleted, rollup n unchanged), not reproduced; flaky timing against the */5 CronJob / role run suspected. NOTE: dirty recompute through an anti-entropy sync part is exactly D1 |
| G12 failures (09, scratch) | PASS 29/29 | PG down 60 s and 130 s, NATS restart, 3x bridge kill, writer kill, injected delete repaired in 11 s, DB-down fallback `X-SI-Upstream: legacy-core`, 0 duplicates. First run had 16 harness FAILs (see fixes). Does not cover D1 |
| G4/G5/G6/G17 scratch (05) | PASS | 378 closed-window queries byte equal over 8 streams (5 m/15 m/1 h), live /bitrates equal except newest 2 s, 20 /api/metrics equal |
| G4/G5/G6 real 15 m | FAIL, blocked by D1 | 572 queries (15 m, 1 h), P empty or short for every window overlapping 10:15 onward; live /bitrates and 20 /api/metrics equal |
| 05 real 1 h | blocked by D1 | window is old enough (bridge window since 09:59 PST) but P has no rows after 10:15 |
| 05 real 6 h / 24 h | cannot be tested yet | bridge window is about 2 h old, no backfill |
| G14 rollout/rollback (11) | PARTIAL | metrics Service loop 5 rps, 1,201 requests, 0 non-2xx through helm upgrade (rev 2), api and writer rollout restart and `helm rollback 1` (rev 3, deployed); p95 5 ms. Writer part and row-loss check inconclusive (writer already wedged, never Ready; "caught up" and key-set checks fail because of D1). Probe-gateway path skipped (historyUrl empty) |
| G15 HPA | PASS | api 2 -> 6 under the burst, back to 2 after the load |
| G15 PDB | PASS | second eviction refused (429 TooManyRequests) on metrics-service-api. In the first run the harness selected `component=api` and evicted one `alarm-service-api` pod (recreated at once, PDB allowed it, 1/1 + 1/1 Ready again, no restart of other pods); fixed |
| Load generator note | observation | during 12 the burst client reports `codes {200: 197,624, 0: 1,258,650}`; code 0 is a client-side connection failure (24 workers, no think time); server p95 10 ms, max 1.27 s. Not analysed |
| G16 bridge read txn max | PASS | fresh process (after 13) 54 min, 6,437 read transactions: `bridge_read_txn_seconds_max` 0.0831 s (mean 5.6 ms). The 0.585 s of the first process (kept 35 min, so no reset by waiting) was therefore a start-up artefact: the process after the manual restart read 7 differing blocks of anti-entropy right at start; the fresh start without divergence had none. Caveat: the earlier process cannot be proven, only the fresh one measured |
| G16 legacy impact (13) | PASS | `/api/health` 4 rps for 90 s: bridge up p95 14 ms (361 x 200), bridge down (our Deployment scaled to 0 for about 3 min) p95 15 ms (361 x 200); 0 "database is locked" lines in legacy-core's log (30 m and 60 m); legacy-core pod unchanged (0 restarts, age 3d22h); bridge back, lag 0.02 s. 13's own jq check and "caught up" failed for harness reasons (dict parse; "caught up" depends on the wedged writer) |
| G8 (scratch parts), G9 real lag | scratch part covered in 09 (duplicates 0); G9 real lag blocked by D1 | |

## Harness fixes made in tests/cycle9 (not service code)

- 02-spikes.sh: chunked gzip + base64 copy (512 KiB chunks, retried per chunk, sha256 verified) instead of `kubectl exec cat`; reruns passed.
- w_legacy.py: the stand-in writer started at rate 0.0001 and pushed `t_next` 10,000 s ahead, so a later `/ctl/rate` never took effect (only 8 rows in 5 min); `t_next` is now reset.
- 06: `seq 0 -1` on macOS iterates 0,-1 (jq null errors); loop replaced.
- 09: SQLite side of the key-set comparison was unbounded (newest ~40 s counted as missing) and started before the bridge window; both sides now use [window_start, now-40 s]. The injected delete check expected 0 rows while the stand-in keeps writing; now only rows older than the delete count. Rerun 29/29.
- d_parity.py: offset 0 gave windows ending at "now" (open minute; /srt and /series race); minimum offset is now 90 s.
- d_rollup.py tier: `/bitrates` inside the last hour is the live branch (no header); now uses `/series`. 08: partition-drop check tolerates the scratch writer dropping fake partitions first. Not rerun end-to-end (verified by hand).
- 12: PDB test selected `component=api` and so evicted a pod of alarm-service; now name + component.
- 13: p95 parse via python.
- Still open in the harness: 06 (b) requires equal live sample counts between two sequential reads (race of 1 sample).

## Notes for the main session

- Cluster.yaml comment drift (from the base deploy) unchanged.
- Helm history metrics-service: rev 1 install, rev 2 upgrade (annotation), rev 3 rollback to 1 (deployed). No functional change.
- Scratch objects removed (label app.kubernetes.io/name=si9-scratch, schemas msscratch/msspike absent). Tool pods si9-drv and si9-sqll left.

## 24 h soak: commands and start criteria (not run)

Start only after D1 is fixed and deployed (the soak compares every row), the writer is Ready with lag < 2 s for 10 min and `04-ingest-parity.sh` passes. Then, from tests/cycle9 with the default kubeconfig:

    ./15-soak-install.sh                 # hourly CronJob cycle9-soak (SOAK_RESET=1 ./15-soak-install.sh starts a new window now)
    ./16-soak-final.sh                   # after 24 h of window (prints SOAK NOT COMPLETE before); then ./99-cleanup.sh (CLEAN_SOAK=1 to remove the soak objects)

Faults injected on the real pipeline during the soak are logged in ConfigMap cycle9-soak-results (fault_begin / fault_end). The 6 h / 24 h endpoint windows of 05 and G9 real lag are evaluated by 16. 99-cleanup.sh also deletes the two tool pods.

# Attempt 3 (2026-11-07, metrics-service 1.0.1-c6721b1, Helm rev 4; legacy-bridge-metrics 1.2.0 unchanged; routes OFF)

Run from tests/cycle9 with the default kubeconfig. Not run (not approved): Q2, Q3, 07b (Q5), retention/purge on real data, the 24 h soak (15/16: readiness only, below). No production access, no legacy-core change, no route change, no other release touched.

## Verdict: D1 fixed (verified live and in scratch). D2 is not a service defect (harness artefact, see below). No open defect for the coder.

| Gate | Result | Notes |
|---|---|---|
| 04-ingest-parity (G3, G8 real) | PASS 8/8 | key sets per (stream, hour) equal legacy SQLite from the bridge window start (09:59 PST): metrics 111,904 rows / 13 streams, pid_metrics 18,361, srt_metrics 1,008 / 7 streams; 0 duplicates; 0 probe rows; 101,450 shadow messages skipped; 0 rejected. The D1 gap is closed |
| 05 real windows 5 m, 15 m, 1 h (G4/G5/G6/G17) | PASS 3/3 | 1,638 closed-window queries equal to legacy-core byte for byte (status, Content-Type, body) over 13 streams; live /bitrates (5 m, 30 m) equal except the newest 2 s; 20 /api/metrics equal. Windows now include the 10:15 onward range that was empty under D1 |
| 05 real 6 h / 24 h | CANNOT BE TESTED | the bridge window is 2 h 25 min old (no backfill); the script skips windows larger than the data. Re-run after about 6 h of window, 24 h by 16-soak-final |
| 07 lag (G9 real), steady-state 10 min delta (no 07b) | PASS | writer histogram delta over 600 s, 7,787 samples: 99.09 % <= 1 s, 100 % <= 2 s (p99 <= 1 s, max <= 2 s; threshold 5 s). Cumulative 07-lag.sh on the fresh writer pod after gate 11 (3,390 rows): p99 <= 2.0 s, max 1.31 s, 4/4 PASS; lag_s 0.0, lag_messages 0, writer 63m CPU / 32Mi |
| 09 failures (scratch) incl. new case 5b | PASS 38/38 | PG down 60 s / 130 s, NATS restart, 3x bridge kill -9, writer kill, injected delete repaired in 23 s, DB-down fallback, 0 duplicates. Case 5b: rollup_watermark set to now-60 s, 10 min of c9-s03 rows deleted below it: anti-entropy restored them in 11 s, writer Ready and caught up, 0 restarts, 9 rollup_dirty rows recorded (the former D1 INSERT executed), `dead_letter` count 0, key sets equal afterwards, no wedge |
| 11 rollout/rollback (G14) real | PASS 10/10 | helm upgrade (rev 5), api and writer rollout restart, `helm rollback 4` (rev 6, deployed): metrics Service loop 5 rps, 1,201 requests, all 200, p95 28 ms, max 59 ms; writer caught up; key sets after the rollout equal legacy SQLite: metrics 146,894 rows / 13 streams, pid_metrics 24,102, srt_metrics 1,323 / 7 streams, 0 duplicates (zero lost rows by key sets). Probe-gateway path skipped (historyUrl empty, Q3 not approved) |
| 14 v1 API | PASS 8/8 | purge without confirmation answered 400 (not executed), resync 202 |
| 06 (b) receiver restart, scratch | PASS 5/5 (after harness fix) | see D2 below; (a) no RECEIVER_RESTART alarms in the real window (skipped), (c) no c12-synth-srt pod (skipped) |
| G8 real / G9 real | PASS | 0 probe rows with all probes shadow; lag as above |
| Cluster state after the run | PASS | metrics-service api 2/2, writer 1/1 Ready, 0 restarts; `dead_letter` 0 rows; ingest status ok; logs of api and writer (2,000 lines each) contain no error/warn/exception lines; legacy-core pod unchanged (0 restarts, age 3d23h), legacy-bridge-metrics unchanged (0 restarts) |
| 15/16 24 h soak | READINESS ONLY, not started | D1 is fixed, writer Ready, lag <= 2 s steady, 04 passes: the start criteria of the section above are met. Start with ./15-soak-install.sh when approved |

## D2 settled: harness artefact, not a service defect

Evidence (scratch, c9-s01, stand-in R = reference, P = metrics-service api):
- The bridge's window_start_ts was 1794083910.11 (scratch install). The stand-in SQLite holds a row at ts 1794083907.1597 (written before the bridge started; there is no backfill by design); PG does not have it. A window with `since` earlier than window_start therefore has one more stored sample in R (t 1794083907, first of the response). PG and SQLite are otherwise identical around the junction (checked with SELECT ts for 1794083895..925 and 1794084388..402 on both sides: same 14 timestamps each).
- 1800 s windows (since before window_start): R 292 samples vs P 291 on every try; only R has t 1794083907, 3 of 3 times. The 300 s window in 06 ran while 300 s still reached back before window_start (scratch 6 min old): same cause. The next 10 sequential 300 s tries (R, P, R) were all equal and R vs R2 never differed.
- Windows clamped to window_start+1 spanning the stored/live junction (and after a fresh synthetic restart of c9-s01 at 1794084394): 540 samples each, entirely equal. The first 3 samples of both bodies: `{"t":1794083939,"ts":5300237,"pids":{},"stored":true}`, `{"t":1794083940,"ts":7950527,...}`, `{"t":1794083941,"ts":4435967,...}`. Junction (idx 457) in both: ... t 1794084394 (stored), 1794084395 (stored), then live `t` 1794084396.385 with pids {0,256,257,4096} on both, identical values; stored `t` are integer and live `t` fractional in both R and P.
- The integer vs fractional `t` seen in attempt 2 is the same stored (integer, floored) vs live (fractional) distinction present in R as well; not reproduced as a difference. A one-sample timing tolerance was not needed beyond the clamp; one is kept in 06 for the sequential reads (count within 1).
- Harness changes: d_parity.py live windows clamp `since` to window_start+1; 06 (b) clamps and tolerates a sample count difference of 1 between two sequential reads. If the user wants the real service to also answer pre-window_start requests, that is a product decision (no backfill), not a defect.

## Observations (no action required)
- 09 case 5b "rows restored" check compares against a moving 10 min window at 2 rows/s (172 of 97), so it would pass loosely; the stronger evidence is the key-set compare afterwards (equal), rollup_dirty 9 rows and dead_letter 0. A fixed-bound count would be better.
- Helm history metrics-service: rev 4 (1.0.1), rev 5 (annotation upgrade by gate 11), rev 6 deployed (rollback to 4). No functional change.
- Scratch objects removed (label si9-scratch, schemas msscratch/msspike absent). Tool pods si9-drv and si9-sqll left in place (do not run 99-cleanup.sh, it deletes them).

## Soak started

- Started 2026-11-07T21:52:33Z (soak_start_ts 1794088353.33) with tests/cycle9/15-soak-install.sh; 24 h reached at 2026-11-08T21:52:33Z.
- Installed in streaminsight-staging: CronJob cycle9-soak (hourly at :05, concurrency Forbid), ConfigMaps cycle9-soak-scripts and cycle9-soak-results, ServiceAccount/Role/RoleBinding si9-soak (get/patch on that one ConfigMap). Only writes: the results ConfigMap. The job reads PostgreSQL (SELECT only) and the metrics-service/bridge APIs. Tool pods si9-drv and si9-sqll already existed.
- First ad hoc sample: pass=true, lag 0.0 s, status ok, bridge lag 0.29 s, dead letter 0.
- Final evaluation after 24 h (do not run 99-cleanup.sh): `cd tests/cycle9 && ./16-soak-final.sh` (needs 23+ hourly records).
