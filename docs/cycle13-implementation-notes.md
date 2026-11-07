# Cycle 13: source-controller, implementation notes

Design: `docs/cycle13-source-controller.md` (with the user decisions of 14.1). Code: `services/source-controller/` (1.0.0), `services/probe-worker/` (1.1.0). Chart: `deploy/source-controller/`.
Gates: `tests/cycle13/`. Shared-file edits: `docs/cycle13-shared-snippets.md`. Status: CODED, unit tests pass, nothing deployed, no cluster test run.

## 1. Module map

| Module | Job | Pure? |
|---|---|---|
| `model.py`, `quantity.py` | refit constants, 5 Mb/s buckets, `desired_resources` (floor, cap, min request), quantity parsing | yes |
| `sizer.py` | per-source tracks (fast EWMA tau 5 s, slow tau 60 s, 10 min peak), triggers and decision tables, shrink cool-down, flap pin, OOM | clock injected |
| `podspec.py` | classify, pod names, template hash, rendering on top of the UNCHANGED cycle 12 `pod-template.yaml` / `pod-variants.yaml` | yes |
| `reconciler.py` | the reconcile function: create / delete / replace (make-before-break, break-before-make), position patch, intent writing, resize actuation, status | against `Kube` interface |
| `statusbuild.py` | conditions with stable `lastTransitionTime`, quantized `measured`, merge-patch diff | yes |
| `workqueue.py`, `limiter.py` | one level-triggered queue (dedupe, dirty re-queue, delayed adds), token buckets, Event limiter | clock injected |
| `leader.py` | Lease CAS election | `Kube` interface |
| `ports.py`, `rollout.py`, `caches.py`, `kvcache.py`, `events.py` | listener ports, ProbeRollout pacing, informer caches, KV cache, Events | yes / thread safe |
| `kube.py`, `natshub.py`, `ingest.py`, `operator.py`, `httpd.py`, `__main__.py` | real API client, NATS (KV watch, `set_active`), process wiring, kopf handlers, /metrics | wiring: not unit tested |

kopf is imported in ONE place (`operator.build_registry`): `@kopf.on.event` handlers copy objects into `Caches` and add the CR name to the queue. No kopf finalizers, no diff-base annotations, `posting.enabled = False`.
Reconciles run on a thread pool (the official client blocks); the per-CR serialisation is the queue's, the shared structures (`Caches`, `Sizer`, `KvCache`, `PortAllocator`, `RolloutGate`) take locks.

## 2. Where state lives (restart safety)

| State | Where | Why |
|---|---|---|
| desired size | pod annotations `sized-bitrate-bps`, `limit-floor-bytes`, `model-version` (written BEFORE the resource patch) | the next reconcile (any leader) derives `desired = f(annotations)`; a crash mid-resize continues |
| resize history | `last-resize` (`<unix>:<reason>`), `last-grow`, `last-shrink`, `pinned-until`, `restarts-handled` | spacing, cool-down gates and OOM de-duplication survive an operator restart |
| active flag | pod annotation `active` (plus the verb) | the durable intent of a make-before-break promotion |
| measured peak | `LiveSource.status.measured` | basis of a replacement pod, survives pod replacement |
| shrink window, EWMA, grow timer, flap counter | memory only | a restart restarts the cool-down: never an early shrink |
| infeasible hold, error counters, replace back-off | memory only | a restart retries once more; harmless |

## 3. Decisions of the user, as implemented

| Decision | Implementation |
|---|---|
| 1 probe-worker may change | 1.1.0: `cgroup` KV fields, `si.v1.probe.ctl.<pod_uid>.set_active`, `active` annotation file |
| 5 shrink requests only, with a cool-down | `sizing.shrinkLimits=false`; shrink needs the level below 75 % for the WHOLE window (default 1800 s, `max(fast, slow)` so a burst in progress blocks it), no grow in `shrinkQuietAfterGrowS` (default 6 h, never less than the window), 1 per 6 h; a grow resets the timer (`reset_timers`) and the timer restarts whenever the rate comes back above the line. Tests: `test_sizer.ShrinkTests`, `test_resize.ShrinkTests.test_G5_*`; G5 script part 1 |
| 6 keep the supervisor | `memoryBaseMiB` 75 contains it; no inline mode |
| 7 8 GiB cap | `maxMemoryLimit` 8Gi and 50 % of the node's allocatable; above it `Resized=False CapReached` ("MemoryCapReached" in the message), Event, `si_resize_cap_reached_total`; the reason text recommends `ringBuffer: disk` |
| 2 / 3 / 4 | G6b placeholder pods, real-source flips (`REAL=1`), shadow on all 13: in the gate scripts and `shadowDefault: true` |

## 4. Deviations from the design text (all deliberate, each with the reason)

1. **Two EWMAs.** The design has one (tau 60 s) with a 60 s hold; that sizes a 20 -> 40 Mb/s step to 35 (the EWMA is at 34 after the hold) and then needs a second resize 10 min later, so G4 ("40 Mb/s within 90 s") could not pass. Grow trigger and target use a fast EWMA (tau 5 s, `sizing.growTauS`) held above sized x 1.10 for 60 s; the shrink side and `measured.bitrateBps` use the slow one (60 s). `measured.peakBitrateBps` is the 10 min peak of the fast rate.
2. **Shrink target** = bucket of the 10 min peak of the fast rate (not the maximum since the timer started, which includes the decay out of the old level and would size a 40 -> 18 Mb/s drop to 30).
3. **Flapping** counts direction reversals of the measured bucket (a monotone decay through five buckets is one move); more than 3 per hour pins the highest bucket for 24 h and blocks shrink.
4. **`set_active` subject** is `si.v1.probe.ctl.<pod_uid>.set_active`, not `cmd.<source>.set_active` (see snippets 4).
5. **Pod names**: `probe-<cr>` and `probe-<cr>-b` alternate in a make-before-break (the deterministic-name idempotence needs two slots); the 62 character limit is checked (`ConfigValid=False Unsupported` otherwise).
6. **Template hash** covers the spec without `position`, the class and the record flag only. The image and the template files (`template-rev`) are compared separately, so a template or image change is paced by ProbeRollout and never counts as a spec edit.
7. **`PROBE_ACTIVE` is also set as pod env** (not only through the annotation file), because the environment is available before any file and the explicit env wins over `envFrom`; the annotation file is the backstop that probe-worker re-reads until the first control message.
8. **listener-host**: the allocated port is written into the pod-local copy of the spec (`url` port) and as a UDP `containerPort`; the CR is never modified. A node must carry `streaminsight.io/listener=true` (platform change, README 2.2 item 5).
9. **VAP**: Secret volumes by name prefix `ls-` (snippets 3).
10. **Limit-only first**: the limit step is sent alone; if it is `Deferred` too (the design marks "limit-only increase never deferred" as unverified) the status shows it and the same Deferred path applies.

## 5. Behaviour tables

Resize actuation (`reconciler._actuate`, first matching row):

| Pod state | Action | Status |
|---|---|---|
| `PodResizePending` Deferred | wait, keep desired; relocate after 15 min only if `relocate.enabled` | `Resized=False Deferred`, Event, `si_resize_pending` |
| `PodResizePending` Infeasible | revert the request part to the applied value, keep the limit, hold 30 min | `Resized=False Infeasible`, Event |
| `PodResizeInProgress` Error | report, re-check every 5 min | `Resized=False Error` + kubelet message |
| spec != applied | wait 5 s; a LIMIT DECREASE still in progress after 5 min is restored, floor annotation set, no retry for 6 h | `InProgress`, then `Error` |
| spec == desired | done; Event `Resized` once per intent | `Applied` (`Error` while a shrink hold is active) |
| spec != desired | grow: limit, then requests; shrink: requests, then limit; urgent lane for safety / oom | |
| `pods/resize` missing (404) | `resize_unsupported`, replace make-before-break at the new size | `Unsupported` |

Triggers (`sizer.decide`): oom (exit 137 / `oom_kill` increase, limit = max(model, 1.5 x)), safety-grow (working set >= 80 % of the limit for 2 samples or one metrics.k8s.io reading, limit = max(model, ws / 0.6), cooldown 60 s),
model-grow (fast rate > sized x 1.10 for 60 s, pod older than 10 min, 1 / 10 min and 3 / h), shrink, pin, refit (model version differs: paced by the resize limiter, never a replacement).

## 6. Status and conditions

`phase` Pending / Running / Restarting / Unschedulable / Disabled (a CR that is enabled but has no pod because `engine=legacy` and `shadow=false` is `Disabled` with that reason; a CR the operator cannot run is `Pending` with `ConfigValid=False`).
Conditions: `Scheduled` (Scheduled, Unschedulable, Pending, NoPod), `Resized` (Applied, InProgress, Deferred, Infeasible, Error, CapReached, Unsupported), `MemoryHeadroom` (Ok, Above80, OOMRecent for 1 h),
`ConfigValid` (Valid, RecordNeedsEngineProbe, Unsupported, NoMulticastNode, NoListenerNode, SecretMissing, ForeignPod, PodRejected). `restarts` is the CURRENT pod's count.
Writes are merge patches of the difference only (nulls for removed keys); a resync with nothing changed makes 0 API writes (`test_reconciler.StatusTests.test_no_second_write_when_nothing_changed`).

## 7. Tests

| Suite | Count | Where |
|---|---|---|
| source-controller unit (model, sizer tables, infra, podspec incl. parity with the cycle 12 fixture, reconciler and resize against a fake API + kubelet) | 132 | `services/source-controller/tests` |
| probe-worker (baseline 130 + 10 new: cgroup, control subject on the real Bus + fake NATS, active file) | 140 | `services/probe-worker/tests` |
| cycle 13 helpers and charts (generator, G15 evaluator, helm lint/template, RBAC, config parse) | 16 | `tests/cycle13/test_*.py` |

Run: `tests/cycle13/run-local.sh` (see its header for the venv). The fake kubelet implements apply / defer / infeasible / inprogress / error / unsupported modes; mutation checks (reordered resize steps, promotion without waiting, always-write status,
skipped activation, no timer reset) each fail at least one test.

## 8. Not verified (needs the cluster or is outside the unit tests)

- kopf at 5,000 CRs (cycle 14); kopf RBAC (discovery, `namespaces`): the first deploy shows whether it logs forbidden calls.
- The CEL of the VAP (could not be compiled locally).
- Whether the kubelet defers a LIMIT-only increase on a full node (G6b answers it); whether `memory.max` follows a resize for this workload (G4); whether the receiver RSS falls after a bitrate drop (G5 part 3).
- `patch_namespaced_pod_resize` with `application/strategic-merge-patch+json` against k3s 1.36 (the client method exists in kubernetes 37.0.1; the content type is the one kubectl uses for `--subresource=resize`).
- The stepped generator `d_gen.py` assumes the probe's bitrate counts null packets (T0 checks the KV against the rate file).
- Python 3.12 in the image (unit tests ran on 3.15).
- `status.restarts.lastTime` for an OOM uses the kubelet's `finishedAt`.

## 9. Open issues for the main session

1. Apply the snippets; build probe-worker 1.1.0 before the operator (the operator works without the `cgroup` fields via metrics.k8s.io, but make-before-break of RECORD pods needs `set_active`).
2. The cycle 12 fixture pods keep their names: run the handover per source, or delete them all in one maintenance step.
3. `shadow` pods answer no commands when inactive; during a promotion both briefly answer (new first, then the old is told to stand down), as in the design; `d_responders.py` measures the overlap in G11.
4. Memory request of the operator pod (384Mi / 1Gi) is a guess until cycle 14.

## 10. Round 2 of the cluster feedback (1.0.2)

- F-7: `health.py` (ticker, Lease renewal, in-flight reconcile age, task liveness). F-8: kopf `scanning.disabled`, no new RBAC. F-9: body test added, the API's detail is now logged; the offending field is not identified.
- T0 "KV bitrate follows the rate file": analysed from code, not from cluster data. The probe's analyzer counts every TS packet byte including null packets (`analyzer.feed_packet`: `self.bytes += len(packet)`, `monitor`: `bitrate_bps = delta bytes * 8 / elapsed`),
  so null padding IS counted. `d_gen.py` paced locally at its target within the measurement error (the receiver saw 13.4 Mb/s for a 12 Mb/s target including a one-second socket backlog). The most likely cause is the script: it sampled once 20 s after the step,
  and "CR Running" only means the pod is Running, not that the receiver had connected and reported `running`. The check now waits for KV `running`, uses the median of 5 samples within 8 %, and prints the generator's own achieved rate (new log line every 10 s) so a
  generator problem and a probe problem can be told apart on the next run. If it still fails, compare `gen target/achieved` in `kubectl logs deploy/c13-gen-t0` with the KV samples.
