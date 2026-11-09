# Cycle 13 deploy notes (step 1: builds only)

Built from commit e077ac8 (branch main). Nothing was installed, upgraded or rolled out on the cluster.

| Service | Version | Tag | Digest | Kaniko Job (ns streaminsight-build) |
|---|---|---|---|---|
| probe-worker | 1.1.0 | 1.1.0-e077ac8 | sha256:e2a8ebabc082fbc57577f2ad2836d9ee906308b50ec9cf2fab631445bb9c5f2a | kaniko-probe-worker-1-1-0-e077ac8-185821 |
| source-controller | 1.0.0 | 1.0.0-e077ac8 | sha256:d484dbb997a9368f0cb2b133d0c77c81e6b5caa0f3ac24ed8fe5c2b7780ef207 | kaniko-source-controller-1-0-0-e077ac8-185941 |

Registry: 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service> (immutable tags).
Digests were read from ECR by build.sh after the Job succeeded.

Contexts: services/probe-worker/prepare-context.sh (baseline 1eab3b9), services/source-controller/prepare-context.sh
(template rev 1eabf4374f55, copied unchanged from deploy/probe-worker). build-context/ is git-ignored.

## Unit tests inside the images (throwaway pods in streaminsight-build, deleted afterwards)
Neither image has pytest; tests were run with `python -m unittest discover -s tests -t .` from the image WORKDIR, uid 10001.
- source-controller: 132 tests, OK (5 skipped). Templates present in /opt/source-controller/templates.
- probe-worker: 140 tests, 137 pass, 2 skipped, 3 errors, all `PermissionError: [Errno 13]` from `os.kill` on a child process
  (test_cli ProcessTests.test_a_real_probe_process_..._sigterm, test_runtime InactiveAndOutageTests.test_inactive_probe_...,
  test_runtime CrashAndStopTests.test_receiver_crash_...). Same symptom as the containerd default AppArmor profile problem
  documented in build.sh (signalling child processes denied on k3s/Ubuntu 26.04); the build namespace pod ran with the default profile.
  Likely an environment effect, not a code failure, but not proven: re-run these 3 with `appArmorProfile: Unconfined` if it matters.
  Note the real probe pods signal their receiver child too (SIGKILL/SIGTERM paths), so check that in the cluster tests.

## Odd
- build.sh log streams end with "failed to create fsnotify watcher: too many open files" (node inotify limit); Job status and ECR digest decided the result, builds succeeded.

## Deploy (step 2, 2026-11-06, user-approved; operator HELD at 0 replicas)
- probe-worker: `helm upgrade probe-worker deploy/probe-worker -n streaminsight-ingest --reset-then-reuse-values --set image.tag=1.1.0-e077ac8` -> revision 2, DaemonSet probe-worker-node rolled out
  (only the node-prep pod was replaced). Rollback: `helm rollback probe-worker 1 -n streaminsight-ingest`.
- source-controller: `helm install source-controller deploy/source-controller -n streaminsight-staging` with image.repository/tag 1.0.0-e077ac8,
  probeImage probe-worker:1.1.0-e077ac8, **replicaCount=0** (chart has no pause/dry-run switch). Deployment 0/0, no operator pod, no Lease.
  Why held: the operator never adopts the fixture pods (name collision -> condition ForeignPod), so it would not create pods, but it would write status/conditions
  and events on all 13 CRs and race the handover. Chart warns: PodSecurity restricted would flag appArmor Unconfined (warn only, by design 7).
  To release: `helm upgrade source-controller ... --reuse-values --set replicaCount=2`, then the tester runs 01-handover-fixture.sh. Rollback: `helm uninstall source-controller -n streaminsight-staging` or scale to 0.
- T0 (00-t0-preconditions.sh): 11 pass, 6 fail. Expected failures while held: operator 2/2 Ready, Lease holder, si_leader, scratch CR Running, KV bitrate.
  UNEXPECTED: "CRD livesources has status.sizing/measured/restarts" fails although the CRD has all three (verified with jq); the check embeds the CRD JSON in
  `bash -c "echo '$crd' | ..."` and breaks on quoting. Test script bug for the coder/tester (read the CRD inside the command instead).
  The script created and removed its own scratch generator/CR (c13-t0, c13-gen-t0); the tools pod si13-drv is gone again.
- Unchanged, compared before/after: 13 LiveSource resourceVersions, 13 fixture pods (resourceVersion, restartCount 0), all ingest Deployments/HTTPRoutes, staging
  Deployments/HTTPRoutes/ConfigMaps (probe-gateway, scte35-service route ON, others as before); only new objects are the source-controller ones.

## Fix release 1.0.1 (step 3, 2026-11-07, user-approved; operator back to HELD at 0)
- Image: 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-controller:1.0.1-a081a01, digest sha256:1911ca1f74aad17c0f4c62ff91c1bbfa26bbbf98957dde2513f667531c2a9b2c
  (Kaniko Job kaniko-source-controller-1-0-1-a081a01-194614). Unit tests inside the image (throwaway pod, deleted): 137 tests OK (5 skipped). probe-worker unchanged (1.1.0-e077ac8).
- Helm rev 5: `helm upgrade source-controller deploy/source-controller -n streaminsight-staging --reset-then-reuse-values --set image.tag=1.0.1-a081a01 --set replicaCount=2`
  with the old `appArmorUnconfined=false` override dropped (chart default is false for the operator pod; probe pods keep config.apparmorUnconfined true). Both pods Ready at once, PSA accepted them.
- Smoke result:
  - F-1 fixed at runtime: no "Initial authentication has failed" / LoginError. T0 (00-t0-preconditions.sh) 16 pass, 1 fail: "scratch CR reached Running" PASSES now
    (pod.created for c13-t0 logged; the scratch pod was gone after the script cleanup); only "KV bitrate follows the generator rate file within 5 %" failed (not analysed).
  - F-2 fixed: SOURCE_STATE and SOURCE_STATE_SHADOW both `kv.watching`, no TypeError, no restart, 0 "bad entry" lines in 6 min (no legacy-shaped entries seen, so the shape handling was not exercised).
  - F-3 fixed: reconcile count 176 -> 177 in 2 min after the first 3 min (about 0.5 per min for 13 ForeignPod CRs; queue depth 13-14 = delayed items).
  - 13 LiveSource specs and annotations identical; resourceVersion changed on 4 CRs (operator status writes, expected). 13 fixture pods and all ingest pods identical
    (resourceVersion, restartCount); no new pod in streaminsight-ingest apart from the scratch pod.
- NEW FINDINGS (operator then held at 0, Helm rev 6, no restart happened):
  - F-7 (blocker for a steady release): `/healthz` and `/readyz` both report "stalled" (503) after 90 s without a heartbeat. In `operator.run` the heartbeat `beat[0]` is
    refreshed only in the standby loop and in `handle()` (when a reconcile runs). An idle leader (all CRs ForeignPod, backed off up to the resync) goes silent for more than 90 s:
    the leader pod went 0/1 Ready at about 4 min and the liveness probe was failing (kubelet would restart it after 6 failures). Fix: refresh the heartbeat from a timer task
    (e.g. in `renew()` after a successful lease renewal).
  - F-8 (medium): kopf in `clusterwide=False` mode still lists CRDs and Namespaces cluster-wide: RBAC denied ("cannot list resource customresourcedefinitions ... / namespaces ... at the cluster scope"),
    9 retries each (about 1 min of log noise), then "Not enough permissions to list namespaces. Falling back ... {'streaminsight-ingest'}" and "Not enough permissions to watch for resources: changes ... will not be noticed".
    CR events still arrived (the scratch CR got its pod). Fix options for coder/architect: disable the kopf CRD/namespace scanning (settings.scanning.disabled = True in kopf >= 1.37) or grant list/watch on namespaces and CRDs (an RBAC change, not made).
  - F-9 (low): `event.failed reason=Created error=Invalid` when recording the pod-created Event.
  - Not seen: scratch pod deletion log line; the pod was removed after the CR delete (0 c13 pods afterwards), timing within 10 s not measured separately from T0.
- Release again after fixes: `helm upgrade source-controller deploy/source-controller -n streaminsight-staging --reuse-values --set image.tag=<new> --set replicaCount=2`. Rollback / hold: `--set replicaCount=0`.

## Fix release 1.0.2 (step 4, 2026-11-06 evening, user-approved; operator LEFT RUNNING, 2 replicas, for the tester)
- Image: 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-controller:1.0.2-994eac5, digest sha256:b9b5fd7dada3e6eca7c79b71695db536d50fb7a52a90cb31766bb0063dfdc8bf
  (Kaniko Job kaniko-source-controller-1-0-2-994eac5-200153; context from prepare-context.sh, template rev 1eabf4374f55). Unit tests inside the image (throwaway pod sc-ut-102, deleted): 143 tests OK (5 skipped).
  probe-worker unchanged (1.1.0-e077ac8).
- Helm rev 7: `helm upgrade source-controller deploy/source-controller -n streaminsight-staging --reset-then-reuse-values --set image.tag=1.0.2-994eac5 --set replicaCount=2`.
  Rollout succeeded, both pods Ready. Rollback: `helm rollback source-controller 6 -n streaminsight-staging` (rev 6 = 1.0.1, 0 replicas) or `--set replicaCount=0`.
- Smoke (pods started 20:04 PST, sampled every ~55 s until 20:18):
  - F-7 fixed: both pods 1/1 Ready, 0 restarts for 14+ minutes (previous release went 0/1 at about 4 min); /readyz on the leader `{"status": "ok", "problems": []}`.
  - Lease holder = source-controller-79df96f7f4-bxrkt (si_leader 1); the other pod standby.
  - No LoginError / authentication failure. SOURCE_STATE and SOURCE_STATE_SHADOW both `kv.watching`.
  - F-8 fixed: 0 lines matching denied/forbidden/cannot list/Not enough permissions in the leader log (the whole log has only 8 lines).
  - Reconcile rate: si_reconcile_duration_seconds_count 961 -> 976 in 2 min (about 7 per min for 13 ForeignPod CRs, queue depth 12); the 960 at 15 min include the start-up burst and the T0 scratch CR.
  - 13 LiveSource specs and annotations identical; resourceVersion changed on 12 of 13 CRs (operator status writes, expected). 13 cycle 12 fixture pods unchanged
    (the only diff in streaminsight-ingest is the cycle12-shadow cron pod rotating); no c13 pod left in streaminsight-ingest after T0 cleanup.
  - F-9, the logged event.failed line (detail is cut at 300 characters by the code, so the end of the message is missing):
    `{"ts": 1794024293.161, "level": "warning", "event": "event.failed", "reason": "Created", "error": "Invalid", "detail": "422 {\"kind\":\"Status\",\"apiVersion\":\"v1\",\"metadata\":{},\"status\":\"Failure\",\"message\":\"Event \\\"c13-t0.jh2sj\\\" is invalid: metadata.generateName: Invalid value: \\\"c13-t0.\\\": a lowercase RFC 1123 subdomain must consist of lower case alphanumeric characters, '-' or '.', and must start and end with an alpha"}`
    Cause: the Event's generateName is `<cr>.` (trailing dot); the API requires a name that ends alphanumeric. Fix for the coder: avoid the trailing dot (e.g. `<cr>-` or an explicit name) and check with a dry-run create. Still open (low).
  - T0 (00-t0-preconditions.sh), run once: 16 pass, 2 fail. Failures: "probe never reported running" (the KV read of SOURCE_STATE_SHADOW for c13-t0 returned nothing within 120 s;
    the pod was created at 20:04:53 by the operator and reached Running) and, as a consequence, "KV bitrate follows the generator rate file" (no samples). The generator itself reported 12.00 Mb/s achieved.
    Not analysed further (the 1.0.1 run failed only the bitrate check; the earlier step "probe reports running" was not reached then). The scratch CR/generator were cleaned by the script.
- Nothing else touched: no legacy-core change, no CR edit/delete, no handover, no gates, VAP not installed.

## Fix release 1.0.3 (step 5, 2026-11-07 morning; operator LEFT RUNNING, 2 replicas)
- Image: 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-controller:1.0.3-4b57360, digest sha256:b354e77f06206b25dc160e8d446bf298cdf08907a88d943a92378d622276356d
  (Kaniko Job kaniko-source-controller-1-0-3-4b57360-055408; context from prepare-context.sh, template rev 1eabf4374f55). No in-image unit test run this time (local tests were run by the coder). probe-worker unchanged (1.1.0-e077ac8).
- Helm rev 16: `helm upgrade source-controller deploy/source-controller -n streaminsight-staging --reset-then-reuse-values --set image.tag=1.0.3-4b57360 --set replicaCount=2`.
  Rollout succeeded. Rollback: `helm rollback source-controller 15 -n streaminsight-staging` (rev 15 = 1.0.2-994eac5).
- Verification (pods started 05:55 PST, checked at 10 min):
  - Both pods 1/1 Ready, 0 restarts at 10 min. Leader = source-controller-6cdffd4fd8-c9t68 (si_leader 1); primed 13 CRs / 13 pods; kv.watching on SOURCE_STATE and SOURCE_STATE_SHADOW.
  - 0 log lines matching denied/forbidden/cannot list/Not enough permissions/LoginError/authentication/422/event.failed in the leader log.
  - Metrics: `si_sources_unschedulable{reason="none"} 0` present. `si_status_patch_fields_total` is NOT yet exposed: the counter is created lazily on the first status patch
    (reconciler.py:721) and the operator wrote no status in the first 10 min (all 13 CRs steady ForeignPod). Not a failure, but the metric is unverified until a status patch happens.
  - F-9 (Event 422): no event.failed seen, but no Event was created either (no pod create/delete since start), so the fix is unconfirmed at runtime; the tester should confirm with a scratch CR.
  - Lease handover: the old (1.0.2) leader did not release the Lease on SIGTERM (old code); the new leader acquired it about 22 s after start (lease duration 15 s). F-10 (release on SIGTERM) is only testable on the next rollout or a pod delete.
- 13 operator probe/fixture pods: unchanged (uid, resourceVersion, restartCount 0); the upgrade does not touch them. Only diff in streaminsight-ingest is the cycle12-shadow cron pod rotating.
- legacy-bridge (rev 5) and alarm-service (rev 13) unchanged; no LiveSource edit/delete, no route change, no cluster-scoped change.

## Fix release 1.0.4 (step 6, 2026-11-07; operator LEFT RUNNING, 2 replicas)
- Image: 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-controller:1.0.4-24e0679, digest sha256:3f1a990d81cd1304aa465e7ee7a7c293a4487b0978e8c35cf6e80e9e2c757e4b
  (Kaniko Job kaniko-source-controller-1-0-4-24e0679-072501; context from prepare-context.sh, template rev 1eabf4374f55). Only ECR write: this tag (repo is IMMUTABLE).
- Helm rev 17: `helm upgrade source-controller deploy/source-controller -n streaminsight-staging --reset-then-reuse-values --set image.tag=1.0.4-24e0679 --set replicaCount=2`.
  Rollout succeeded. Rollback: `helm rollback source-controller 16 -n streaminsight-staging` (rev 16 = 1.0.3-4b57360).
- Verification at ~6 min: both pods 1/1 Ready, 0 restarts, leader elected, 0 log lines matching denied/forbidden/cannot list/Not enough permissions/LoginError/authentication/422/event.failed/error.
  The 13 probe pods in streaminsight-ingest (+ probe-worker-node): uid and restartCount identical before/after (diff empty).
- si_sources_unschedulable: only `reason="none"` 0 exposed on the leader; the code's fixed set is none/NoMulticastNode/InsufficientCPU/InsufficientMemory/Other (reconciler.py unschedulable_class).
- F-10 failover check (delete the leader pod, poll lease every ~1.5 s incl. kubectl latency, follow leader log):
  - Run 1: leader ...-tckv8 deleted; new holder ...-jhl4m (the replacement pod) after 11.6 s; log: signal.received (SIGTERM) and lease.released (0.01 s).
  - Run 2: leader ...-jhl4m deleted; new holder ...-2qh7x (the standby) after 8.5 s; log: signal.received and lease.released (0.005 s).
  - Both within the 20 s target. Caveat: lease.released is logged within milliseconds of SIGTERM, yet holderIdentity still showed the old pod for 7-10 s, and in run 1 the replacement pod won over
    the already-running standby. So the release is logged, but the handover is not instantaneous (probably bounded by the standby's retry period, or the release does not clear holderIdentity). Worth a look by the coder; not a failure against the 20 s gate.
  - Afterwards: 2 pods Ready (2qh7x, ks759), lease holder 2qh7x, leaseTransitions 28.
- legacy-bridge, alarm-service and other releases untouched; no LiveSource edit/delete, no route change, no cluster-scoped change.

## Fix release 1.0.5 (2026-11-09; operator LEFT RUNNING, 2 replicas)
- Image: 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-controller:1.0.5-9cf1043, digest sha256:84ffebf5a19ae2ba1c3e46cbc99ab5f04ced358f818dfdcdbc5edeb822d211d9
  (Kaniko Job kaniko-source-controller-1-0-5-9cf1043-140835 Complete; ECR describe-images confirms tag and digest; repo IMMUTABLE; context from prepare-context.sh, template rev 1eabf4374f55).
- In-image unit tests (throwaway pod sc-ut-105, deleted, run as uid 10001): 163 tests, 3 errors, 5 skipped. tests/test_kube_lease.py 7/7 OK (the new Lease test). The 3 errors are environmental, not code:
  test_shutdown EntrypointTests (needs the Dockerfile, absent from the image) and the two RealSignalTests (`os.kill(getpid(), SIGTERM)` gives PermissionError in the container). The real SIGTERM path is covered by the failover runs below.
- Pre-checks: 13 LiveSources Running, 2 operator replicas Ready, ProbeRollout default Complete 13/13.
- Helm rev 18: `helm upgrade source-controller deploy/source-controller -n streaminsight-staging --reset-then-reuse-values --set image.tag=1.0.5-9cf1043 --set replicaCount=2`.
  Server-side dry-run diff vs rev 17 manifest: only the image tag, app.kubernetes.io/version 1.0.4 -> 1.0.5 labels and the derived checksum/config pod annotation. Rollout succeeded.
  Rollback: `helm rollback source-controller 17 -n streaminsight-staging` (rev 17 = 1.0.4-24e0679).
- Verification: both pods 1/1 Ready, 0 error/denied/422/event.failed lines; 13 probe pods (uid, restartCount) and 13 LiveSource (generation, resourceVersion) identical before/after; 13 Running.
- F-10 failover (delete the leader pod, poll the Lease object; poll resolution about 1 s because each poll spawns python for the timestamp):
  - Run 1: holder moved to the standby by the first poll, +1.04 s. Log: signal.received, lease.released attempt 1, shutdown.release_done ok=true 0.009 s.
  - Run 2: Lease observed with holderIdentity empty, leaseDurationSeconds 1, renewTime in the past at +1.02 s; standby holds it at +2.56 s. Log: release_done ok=true 0.015 s.
  - Run 3: holder moved to the standby by the first poll, +1.03 s. Log: release_done ok=true 0.010 s.
  - Previous (1.0.4): 8.5-11.6 s. The Lease object itself was verified, not only the log. Final: 2 pods Ready, holder ...-2sl74, leaseTransitions 32.
- tests/cycle13 had no grep for `lease.released seconds=`, so no harness change was needed. No LiveSource edit/delete, no route change, no cluster-scoped change, other releases untouched.
