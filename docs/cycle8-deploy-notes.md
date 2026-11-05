# Cycle 8: deploy notes (deployer, 2026-11-04)

Images (ECR 123456789012, us-east-1), all built with Kaniko from HEAD dd0a9a2:
- streaminsight/scte35-service:1.0.0-dd0a9a2 @ sha256:e33fe110f795ff5eb566c0b7f8f574adb39c1a680b460a5c2c2bb58974d47761 (new IMMUTABLE repo)
- streaminsight/legacy-bridge:1.1.0-dd0a9a2 @ sha256:fa82993a4daa327210d10af983571d10a299df11489236211533aab601c9e2f8
- streaminsight/ts-analysis:1.1.0-dd0a9a2 @ sha256:875ac4019a8aceaf2735010f534e3b8781514e660e91fe37457f4dabdb7184ae

Helm: scte35-service rev 1 (staging, route OFF); legacy-bridge-scte35 rev 1 (ingest); ts-analysis rev 24 (1.1.0, config.dbOwners -> scte35-service).
The alarm `legacy-bridge` (rev 5) and `alarm-service` (rev 13) were not touched.

Findings:
- `deploy/scte35-service/db-init.sh` required `KUBECONFIG`; it now falls back to kubectl's default config when unset.
- `deploy/kaniko/build.sh` still requires the `KUBECONFIG` env var (path only); it was set to the default path for the build.
- The ingest replayed retained EVENTS from seq 1; 2 old messages (seq 2037, 2038, `si.v1.scte35.event`) are not JSON and were skipped (`ingest.bad_event`), cursor not stalled.
- The first anti-entropy request failed (`no responders`) because the bridge was not installed yet; the next one (60 s later) succeeded with 0 mismatched blocks.
- `helm --wait` returned before the HPA's second API pod; it was Ready about 15 s later.

## Fix release (deployer, 2026-11-05)

Images (ECR 123456789012, us-east-1), built with Kaniko from HEAD 33b9201:
- streaminsight/scte35-service:1.0.1-33b9201 @ sha256:d7c2596d76b840ebba01a1bde02ca55eb57de43633fc64e762f365ea5ea34114
- streaminsight/ts-analysis:1.1.1-33b9201 @ sha256:4f2b71197cec1d169620204482ae0e83c25818667ddcae03bd782d9882de987a
- streaminsight/legacy-bridge:1.1.1-33b9201 @ sha256:f3a212c4a96ebea3c5ecaffe5390791473891ce662c389108fb1544597cb7415

Helm (all `--reset-then-reuse-values --wait`, image.tag only changed; route stays off for scte35-service; ts-analysis dbOwners, legacy.claimName, route, dbRoute kept):
- scte35-service rev 3 -> 4 (chart 0.1.1, staging)
- ts-analysis rev 24 -> 25 (chart 0.2.1, ingest)
- legacy-bridge-scte35 rev 1 -> 2 (chart 0.2.1, ingest)
The alarm `legacy-bridge` (rev 5) and `alarm-service` (rev 13) were not touched.

Verification: scte35-service API pods 2/2 Ready with readiness path /healthz (SC_LEGACY_FALLBACK=true); ingest Running (subscribed from_seq 19194);
bridge `bridge.resume` cursor_id 2791 (no first_start/backfill), /status tail_resets_total 0, lag_s 0, version 1.1.1; ts-analysis-api 2/2, /healthz 200;
in-cluster GET /api/scte35?limit=2 returned 200 JSON.

Notes: `deploy/kaniko/build.sh` log streaming ends with "failed to create fsnotify watcher: too many open files" (node inotify limit) and the script then reports
"timed out waiting for the condition" for the first two builds; the Jobs actually completed (Complete 1/1) and the images are in ECR, so check job status and ECR instead of trusting the script exit.
Rollback: `helm rollback legacy-bridge-scte35 1 -n streaminsight-ingest`, `helm rollback ts-analysis 24 -n streaminsight-ingest`, `helm rollback scte35-service 3 -n streaminsight-staging`.

## Latency release 1.0.2 (deployer, 2026-11-05)

Image (ECR 123456789012, us-east-1), built with Kaniko from HEAD af4ae8c:
- streaminsight/scte35-service:1.0.2-af4ae8c @ sha256:65ae103a06c2d99341ed74946ccc7ce93892c35327787e652499da1a69c06b57

Build note: the Kaniko context must be assembled first with `services/scte35-service/prepare-context.sh` (puts `baseline/` into `build-context/scte35-service`, git-ignored).
The first attempt with `services/scte35-service` as context failed (`lstat /workspace/baseline`, Job kaniko-scte35-service-1-0-2-af4ae8c-153531 Failed, nothing pushed). The second Job (...-153632) completed; the script again printed the fsnotify/"timed out" message, so completion was checked with `kubectl wait` and ECR.

Helm: scte35-service rev 6 -> 7 (chart 0.1.2, app 1.0.2, `--reset-then-reuse-values --wait`, only image.tag set; route OFF; dbPool 4 and encodeCacheMb 16 are chart defaults). Rev 6 was the earlier "Rollback to 4" (1.0.1-33b9201).

Verification:
- API pods scte35-service-api-76999549d7-{8crmx,lqmfj} 1/1 Running on 1.0.2-af4ae8c, readiness path /healthz; old pods terminated.
- Ingest scte35-service-ingest-86cc967bc6-l9ccd Running, `ingest.subscribed` from_seq 23298 (stream 1..23359), anti-entropy requested normally, no replay problem.
- In-cluster GET http://scte35-service-api/api/scte35?limit=2 -> 200 application/json (4917 B); /api/scte35/facets -> 200 application/json (627 B). Both ~23 ms in the pod log (first requests, cold).
- Pod logs: no errors.
- PostgreSQL (si-pg-1, read-only pg_stat_activity): role scte35 has 2 connections (both idle); 10 client backends in total vs max_connections 100. Pool bound is 4 idle per API pod.

Rollback: `helm rollback scte35-service 6 -n streaminsight-staging` (1.0.1-33b9201, chart 0.1.1).
