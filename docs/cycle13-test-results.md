# Cycle 13 cluster test results (source-controller 1.0.0-e077ac8, probe-worker 1.1.0-e077ac8)

Tester run 2026-11-07 03:31-03:50 UTC. **Verdict: BLOCKED. The operator cannot see any CR, pod or node change (kopf has no login handler), so handover and gates G1-G14 were not run. Operator is back to the held state (replicaCount 0).**

## Results

| Gate | Result | Evidence |
|---|---|---|
| T0 preconditions | 14 PASS / 3 FAIL | k8s 1.36, pods/resize, CRDs, PriorityClass, probe image 1.1.0, RBAC (resize yes; Secrets no; LiveSource write no), metrics-server, tools pod, generator all pass. Fail: "scratch CR reached Running" (120 s, operator creates no pod for a CR created after its start, see F-1) and "KV bitrate follows rate file" (follows from it). "si_leader 1" failed only through a script bug (F-4); metrics show `si_leader 1`. |
| Handover (13 fixture pods) | NOT RUN | needs F-1 fixed. The 13 cycle 12 fixture pods are untouched (0 restarts, 36 h). |
| G1-G10, G12-G14 | NOT RUN | blocked by F-1 (every gate creates or edits CRs/pods and expects the operator to react). |
| G11 record flip | NOT RUN | bucket SOURCE_STATE now exists (main session), but the operator's watch on it fails (F-2) and F-1 blocks the flow. |
| G15 part 1 (ConfigMap constants) | PASS | model: cpuBase 75, cpuPerMbps 9, memBase 75, ring 1.06, tool 10, headroom 512, version `c13-1`. Part 2 (live fleet) NOT RUN: needs `status.sizing` from operator-managed pods. |
| probe-worker unit tests, 3 PermissionError failures | PASS (explained) | same image in a pod with `appArmorProfile: Unconfined`: 140 tests OK (2 skipped), 70 s. The 3 errors are the containerd default AppArmor profile denying signal on a child (F-T9 of cycle 12). Probe pods are Unconfined. Real receiver-child signalling on a 1.1.0 PROBE pod not tested (no operator-made pod exists). |

## Findings

| ID | Sev | Finding | Reproduction |
|---|---|---|---|
| F-1 | **Blocker** | kopf never authenticates. `operator.build_registry` uses `kopf.OperatorRegistry()`, which has no login handlers (only `kopf.SmartOperatorRegistry()` registers `login_via_client` / `login_with_service_account`). Log: `Initial authentication has failed: no credentials were retrieved from the login handlers` / `LoginError: Ran out of valid credentials`. Consequence: the caches are filled only by `prime()` at start; CR/pod/node events never arrive, so a new CR, an edit, a pod deletion or a node change is not seen (only status is rewritten from stale cache). Scratch CR `c13-t0` stayed pod-less for 120 s while the generator was up. Fix idea for coder: use `kopf.SmartOperatorRegistry()` or add `@kopf.on.login` returning `kopf.login_with_service_account`; add a startup check that fails readiness when kopf has no credentials. | `kubectl -n streaminsight-staging logs <leader>` right after start; create any LiveSource and watch no pod appear |
| F-2 | High | After the KV bucket `SOURCE_STATE` was created, `kv.watch_failed bucket=SOURCE_STATE error=TypeError` every 2 s (before creation: BucketNotFoundError, then TimeoutError). The SOURCE_STATE_SHADOW watch works (`kv.watching`). | operator logs at 03:42 UTC and later |
| F-3 | Medium | With 13 CRs all in `ForeignPod` the leader reconciles about 3 per second (1,300 reconciles in 7 min, queue depth 7-9, CPU 17 m). Foreign-pod CRs should be re-queued at the resync interval, not in a loop. Status writes stayed 13 (no write churn). | metrics `si_reconcile_duration_seconds_count` |
| F-4 | Test bug (fixed in repo) | `00-t0-preconditions.sh`: CRD check (JSON embedded in quotes) fixed; `si_leader` check called the shell function `KS` inside `bash -c` (fixed to `kubectl -n $STG_NS`). Same pattern remains in `10-g9-leader-failover.sh` line 10 and `09-g8-crash-idempotence.sh` line 9 (`KS` inside `bash -c`; also check `metric` uses with `\{`). | |
| F-5 | High (deploy) | Namespace `streaminsight-staging` enforces PodSecurity `baseline`, which rejects the chart default `appArmorUnconfined: true` (ReplicaSet FailedCreate, 0/2). I upgraded with `--set appArmorUnconfined=false` (Helm rev 3; operator runs with the default AppArmor profile and started). Either set the value false in the chart default or relax the namespace (platform change, not done). | `kubectl -n streaminsight-staging describe rs` |
| F-6 | Info | Releasing the operator wrote `status` (phase Pending, `ForeignPod`, `NoPod`) on all 13 CRs (13 status patches). Specs, annotations and routes are unchanged (diff identical); only status and resourceVersion differ. Status is stale while held. | |

## State left behind

- source-controller Helm rev 4: replicaCount 0 (held), appArmorUnconfined=false (needed, F-5). Rollback of values: `--set appArmorUnconfined=true` would block admission again.
- 13 fixture pods unchanged (cycle 12 shadow on all 13 inputs); 13 LiveSource specs/annotations and all HTTPRoutes identical to before (diffed); legacy-core, alarm and legacy-bridge not touched; no flips, no placeholders, no load, production 192.0.2.159 not contacted.
- Scratch objects removed with `99-cleanup.sh` (0 c13 CRs/pods). The cleanup also removed tools pod `si13-drv`.
- Repo: `tests/cycle13/00-t0-preconditions.sh` fixes only; logs in `tests/cycle13/.local/` (not committed).
