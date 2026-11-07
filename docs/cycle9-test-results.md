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
