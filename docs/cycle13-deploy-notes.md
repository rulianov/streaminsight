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
  The script created and removed its own scratch generator/CR (c13-t0, c13-gen-t0); tools pod si13-drv was left running (the tester script reuses it).
- Unchanged, compared before/after: 13 LiveSource resourceVersions, 13 fixture pods (resourceVersion, restartCount 0), all ingest Deployments/HTTPRoutes, staging
  Deployments/HTTPRoutes/ConfigMaps (probe-gateway, scte35-service route ON, others as before); only new objects are the source-controller ones.
