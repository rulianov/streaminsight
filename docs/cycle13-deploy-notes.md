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
