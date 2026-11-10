# Cycle 14 deploy notes (2026-11-10, deployer, BUILD ONLY)

Scope: image builds and pushes only (user approval A1 incl. bench ECR repos). No deploy, no helm, no namespace or cluster-scoped object, nothing in si-c14-*. Built from commit b16dc45 (clean tree). Kaniko Jobs in streaminsight-build, one at a time, via `deploy/kaniko/build.sh`; success = Job status + ECR digest. Registry 123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<svc>, immutable tags.

## Images
| Image | Tag | Digest |
|---|---|---|
| si-loadgen 0.1.0 | 0.1.0-b16dc45 | sha256:ebd7be59059d86141210f31cda4c5f86484c1446ab8bb9863d61ef9e50215f9e |
| probe-worker 1.2.0 | 1.2.0-b16dc45 | sha256:02e0f0c8651ac0cd4d8936de581b25aae052fb00aca50f70b4e012bb35a11a72 |
| probe-worker 1.2.0 bench | 1.2.0-b16dc45-bench | sha256:eee5db7f101bc17e825ea116ff012e008645f3c3ccdf5288ccc998296783e16a |
| source-controller 1.1.0 | 1.1.0-b16dc45 | sha256:e64a5778177ab9236659d99b6a78849794460704b7a42f2e21df63a189800c08 |
| alarm-service 1.1.0 | 1.1.0-b16dc45 | sha256:15e5a3102aed02490d69672e4b5167e21aa124b9fea72f72172701ec47710159 |
| metrics-service 1.1.0 | 1.1.0-b16dc45 | sha256:c10fa9e565c80d4d1bc065d506829d29a4af721d92abe13ce719f92d56934977 |

- The ECR repo streaminsight/si-loadgen was created by build.sh (IMMUTABLE); the others existed.
- The -bench image was built after the production image (`prepare-context.sh --bench`, `--build-arg PROD_IMAGE=...probe-worker:1.2.0-b16dc45`). It is for the bench operator only; the real probe release is NOT upgraded.
- si-loadgen: the ffmpeg asset build (`si_loadgen assets --profiles 5,20,50`, CBR check within 3 %) and `pace --self-test` ran inside the Dockerfile RUN chain and PASSED (first real run). The -bench image's own asset build and self-test passed too.
- The "failed to create fsnotify watcher: too many open files" line at the end of the Kaniko log is the known harmless message.

## In-image unit tests (throwaway pods in streaminsight-build, Python 3.12.16, `cd /opt/<svc> && python -m unittest discover -s tests -t .`; pods removed)
| Image | Result |
|---|---|
| si-loadgen | 123 tests, OK |
| probe-worker | 148 tests, errors=3, skipped=2: all 3 are `PermissionError` from `os.kill`/`send_signal` (AppArmor, known environmental); skips: probe-gateway / source-registry source trees absent in image |
| source-controller | 174 tests, errors=3, skipped=5: 2 `PermissionError` (RealSignalTests, real SIGTERM, known AppArmor) and 1 FileNotFoundError `/opt/source-controller/Dockerfile` (EntrypointTests reads the Dockerfile; not copied into the image, known); skips: cycle 12 fixture absent |
| alarm-service | 81 tests, OK (72 skipped: AL_TEST_DB_URL unset, PostgreSQL needed) |
| metrics-service | 85 tests, failures=1, skipped=71 (MS_TEST_DB_URL unset). The failure is NOT in the known list: `test_contract_files.Contracts.test_bridge_schemas_exist_for_every_message_kind` asserts `services/legacy-bridge/api/events/telemetry.<kind>.schema.json` exists under the repo root; the image has no `services/legacy-bridge` tree. Same class as the "source tree not present" cases (packaging/environment, not a code defect), but this test lacks the skip guard the others have. Not run against a DB. Report to the coder. |
Not run: the DB-backed tests of alarm-service and metrics-service (need PostgreSQL), -bench image tests.

## CPU impact
Node CPU (kubectl top) was 5 % before, 6-10 % of 88-100 core-equivalents... i.e. 4.9 to 9.1 cores of the node during/after builds; builds took 10 to 70 s each. No gate was running. No lasting effect.

## Side effects
ECR repo created (si-loadgen), 6 image tags pushed, 6 completed Kaniko Jobs in streaminsight-build (TTL as per template), local gitignored `build-context/`. Nothing deployed, nothing else touched.

## Rollback
Nothing to roll back (no deploy). Tags are immutable; to retire an image delete the tag in ECR with approval.
