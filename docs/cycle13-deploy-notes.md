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
