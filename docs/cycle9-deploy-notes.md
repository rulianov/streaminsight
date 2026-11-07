# Cycle 9 deploy notes (base deploy, 2026-11-07, user-approved; routes OFF)

Built from commit 90965a9 (main). Scope: base deploy only. Pending (not done): Q2 UI switch, Q3 probe-gateway route/historyUrl, Q5 2,000-source synthetic test (07b), any retention/purge, the 24 h soak (15-soak-install / 16-soak-final), gates G7, G8 (scratch parts), G9 synthetic, G10, G11, G12, G14, G15, G16 (13-legacy-impact scales our bridge to 0 for 3 min; not run), scratch-based parts of 05 (need 03-scratch-up).

## 1. Platform
- `kubectl diff -f deploy/platform/cnpg/cluster.yaml` against the live Cluster si-pg: the only semantic addition is role `metrics`. Side effect of applying the FILE: it would drop the `comment:` field of the 7 existing managed roles
  (live roles were added by the per-service db-init.sh with a comment; the file has none). So the file was NOT applied; the existing mechanism was used instead (it appends only the role).
- `DB=metrics ROLE=metrics APP_SECRET=metrics-service-db COMMENT=metrics-service ING_NS=streaminsight-staging deploy/metrics-service/db-init.sh` -> Secret streaminsight-data/metrics-db-credentials (random password, created by the script, never printed),
  role `metrics` appended (comment metrics-service), Database CR `metrics` applied, Secret streaminsight-staging/metrics-service-db (key uri). Cluster healthy, managed roles reconciled incl. metrics. Follow-up for the main session: add `comment:` fields to cluster.yaml so file and live agree.
- Schema after the migrate hook: tables sources, samples_1s, samples_1m, pid_1m, srt_1m, ingest_state, meta, rollup_dirty, schema_version; partitions samples_1s 51 (hourly, 48 h ahead), samples_1m / pid_1m / srt_1m 9 each (daily). Migrate idempotent (01 ran it twice).
- ECR: repository `streaminsight/metrics-service` created (IMMUTABLE; README 5.11 step). No other ECR change. NATS streams untouched.

## 2. Images (Kaniko, ns streaminsight-build, immutable tags)
| Service | Tag | Digest | Job |
|---|---|---|---|
| metrics-service 1.0.0 | 1.0.0-90965a9 | sha256:f4a698661c74955c5534704f92adcf47c481e18a283bdd19b138846086530780 | kaniko-metrics-service-1-0-0-90965a9-095617 |
| legacy-bridge 1.2.0 | 1.2.0-90965a9 | sha256:b122851c7aaaeb6516d4aac926e3d466cd91c96249c40b7306c1556c829adf77 | kaniko-legacy-bridge-1-2-0-90965a9-095720 |
Registry 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service>.

## 3. Releases
- `helm upgrade --install metrics-service deploy/metrics-service -n streaminsight-staging --set route.enabled=false --set image.repository=<reg>/metrics-service --set image.tag=1.0.0-90965a9 --wait` -> rev 1. api 2/2 Ready, writer 1/1, HPA 2..6, PDB, CronJobs */5 and */15 completed.
- `helm upgrade --install legacy-bridge-metrics deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-metrics --set config.tables='metrics\,pid_metrics\,srt_metrics' --set config.resyncSubject=si.v1.legacy.bridge.resync.metrics --set image.repository=<reg>/legacy-bridge --set image.tag=1.2.0-90965a9 --wait` -> rev 1 (chart 0.3.0).
- Unchanged: legacy-bridge rev 5 (1.0.0-6ac7878), legacy-bridge-scte35 rev 1, alarm-service rev 13, probe-gateway rev 14 (historyUrl empty), legacy-core pod (0 restarts, age 3d20h). No HTTPRoute for metrics-service.
- Bridge mounts PVC legacy-core-data readOnly, SQLite 3.40.1 mode=ro.

## 4. Verification
- 01-preconditions: 27 pass, 1 "fail" = the check ran while the first CronJob pods were still `ready=false`; both were Completed minutes later (test timing, not a defect). test_helm not run locally (no PyYAML).
- First start: window_start_ts set to install time (no backfill); srt_metrics had 0 streams at first start, 7 within a minute. Writer subscribed from stream start (seq 1 of retained TELEMETRY), 100k+ probe shadow messages skipped, 0 probe rows stored.
- Catch-up check: `kubectl rollout restart deploy/legacy-bridge-metrics` (our own Deployment only). Bridge logged `bridge.resume` for the 3 tables from the KV cursors, anti-entropy found 7 differing blocks, republished 7 messages, and 04-ingest-parity afterwards: key sets equal for metrics (9514 rows / 13 streams), pid_metrics (1559), srt_metrics (84 / 7 streams), 0 duplicates.
- 04-ingest-parity (G3, G8 real part): 8/8 pass. 07-lag (G9 real, short): p99 <= 1.0 s, max 1.21 s over 8,411 samples, writer 53m CPU / 190Mi. 10-sizes: samples_1s 297.6 B/row (est. 285); other tiers too few rows to judge. 14-v1-api 8/8. 19-final-state 3/3.
- 05-endpoint-parity real part with WINDOWS=5m (bridge window only about 15 min old): 104 closed-window queries equal to legacy-core byte for byte over 13 streams, live /bitrates equal except the newest 2 s, 20 /api/metrics queries equal. The 15 min / 1 h / 6 h / 24 h windows are NOT yet testable (no backfill): repeat after the window grows.
- S1/S2 (02-spikes, real rows, 24 h, read-only export through the si9-sqll pod): PASS (identical bytes) for NEWS1-SRT-DIRECT-MAIN, NEWS1-SRT-DIRECT-BACKUP, SPORTS2, RIST-TEST. 02-spikes.sh as written FAILED twice because its `kubectl exec cat` copy of the 14 MB export.db was cut by the API connection
  (websocket 1006 / connection reset), leaving a truncated SQLite ("database disk image is malformed"). Harness issue, not a service issue; the spikes were rerun with a chunked gzip+base64 copy. Suggest chunked copy in 02-spikes.sh. Schema msspike was removed by the spike (none left).
- OPEN: `bridge_read_txn_seconds_max` 0.585 s (gate G16 asks < 0.5 s). The counter covers the process life since the restart (includes start-up/resync block reads); re-measure over steady state before closing G16.
- Node root disk 24 GB used / 79 GB free (23 %). Database metrics 13 MB.
- Scratch tool pods left in place for the tester: si9-drv (streaminsight-staging), si9-sqll (streaminsight-ingest, PVC read-only). Remove with `kubectl delete pod si9-drv -n streaminsight-staging` / `si9-sqll -n streaminsight-ingest`.

## 5. Rollback
- `helm uninstall legacy-bridge-metrics -n streaminsight-ingest` (the KV keys metrics, pid_metrics, srt_metrics stay in SI_LEGACY_BRIDGE; a later install resumes from them, delete them for a fresh window).
- `helm uninstall metrics-service -n streaminsight-staging` (database `metrics`, role and Secrets stay; PVC untouched). Nothing else depends on it: route and historyUrl are off.
- Full removal of the database/role is a deletion of data and needs explicit approval.
