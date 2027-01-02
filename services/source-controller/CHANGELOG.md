# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- A receiver lost after a failed replacement is recreated at once.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- Passes the saved expected content to the probe.

## 2.4.0
- A checked probe gets 256 MiB and 100m CPU more, in place; new values `contentCheck.limit` and `contentCheck.timezone`.

## 2.3.0
- Runs input tests as short probe pods (`inputTestImage`); may now create, not read, Secrets in the ingest namespace.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. No functional change.

## 1.2.0 (release 1.5)
- Cycle 16a. A changed `streaminsight.io/restart-at` annotation replaces the pod like a spec change (make-before-break; break-before-make for the listener class) and the new pod is promoted only after a fresh `SOURCE_STATE` entry; `status.restartHandledAt` echoes the active pod's token. Includes the 1.1.0 `config.testInputs` bench option (default false). No change without the annotation.

## 1.1.0
- Cycle 14 (scale benchmark). `config.testInputs` (bool, default **false**): with true, a LiveSource whose url is `file:///<absolute path>` is classified `cni` (no hostNetwork, no ports) so the bench can run probes on the gated loopback test input (probe-worker 1.2.0, `PROBE_TEST_INPUTS=1`); with false it is refused with `ConfigValid=False`, reason `TestInputDisabled`. Every other scheme behaves as in 1.0.5. `classify(spec, test_inputs=False)` and `PodBuilder(..., test_inputs=False)` carry the flag; `Refused` has a `reason`.
- New metrics: `si_reconcile_e2e_seconds` (histogram: a new LiveSource or a `metadata.generation` change -> the end of the reconcile pass that handled it; the operator's own status patches are not timed) and `si_watch_events_total{kind}` (kopf watch events by cr/pod/node/rollout).
- New gauges `si_rollout_in_flight`, `si_rollout_in_flight_peak` (`RolloutGate.peak`) and `si_rollout_sources`, set in the 15 s census (cycle 14 G7: never more than 5 % of the sources mid-replacement, read from the operator, not a pod poll).
- Kept: the 1.0.5 Lease release fix. No default behaviour change.

## 1.0.5
- F-10 follow-up (real cause of the 7-10 s standby delay after `lease.released`): `release()` wrote `renewTime = _stamp(0)` = epoch 0 exactly. The `kubernetes` client turns the MicroTime string into a datetime and back with `isoformat()`, which drops a zero fraction (`1970-01-01T00:00:00+00:00`); the API server answers 422 to a MicroTime without six fraction digits, and `except KubeError: pass` swallowed it, so the Lease kept the old holder until it expired. Same bug and fix as health-service 1.0.1.
- Fix: `_stamp` never emits a zero fraction; `acquireTime` is normalised the same way (it comes back from a read without fraction when the microsecond is 0, and a renewal would fail too); the release `renewTime` is now one hour in the past; a 409 (renewal in flight) is retried with a fresh read (3 attempts); `release()` returns a bool and logs `lease.released` or `lease.release_failed` with the HTTP status. The shutdown coordinator's own line is now `shutdown.release_done ok= seconds=` (it used to claim `lease.released` whatever happened).
- Tests: `tests/test_kube_lease.py` runs the REAL `KubeApi` against a tiny API server that validates MicroTime (422) and resourceVersion (409); 6 of its 7 tests fail on 1.0.4 code. FakeKube could not see this class of bug.

## 1.0.4
- F-10 (real cause): kopf's `operator()` calls `loop.add_signal_handler(SIGINT/SIGTERM, ...)` while it spawns its tasks, REPLACING the handler 1.0.3 installed; the old leader never saw the signal. New `shutdown.py`: the handler is installed again once kopf is ready (`ready_flag`), and the same path also runs when the kopf task ends. On SIGTERM it logs `signal.received`, stops the work and releases the Lease (holder cleared, duration 1 s) from its own thread, logs `lease.released` with the seconds taken, and the process waits (max 5 s) for the release. Tests use a REAL SIGTERM delivered to the test process: without the re-install the signal is swallowed (the 1.0.3 behaviour), with it the Lease is released in well under a second.
- Entrypoint checked: exec form (`ENTRYPOINT ["python", "-m", "source_controller"]`), so python is PID 1 and receives SIGTERM once a handler exists; no children to reap, so no tini; `terminationGracePeriodSeconds` 20 is ample. A test pins the exec form.
- F-13c: `si_sources_unschedulable{reason}` uses a fixed set (NoMulticastNode, InsufficientCPU, InsufficientMemory, Other, none); the scheduler message stays in the CR.

## 1.0.3
- F-9: Event `generateName` is `<cr>-` (the trailing dot made the generated name invalid, 422); the logged API detail is 1500 characters.
- F-10: on SIGTERM the Lease is released at once (holder cleared, duration 1 s, renew time in the past) from the signal handler, and the elector never renews or re-acquires afterwards; the standby takes over without waiting for the 15 s expiry.
- F-13: `ConfigValid=False NoMulticastNode` is computed on every reconcile (it was set only on the pass that creates the pod); `si_sources_unschedulable` is exported (series `reason="none"` 0 when nothing is unschedulable); metric label values are escaped.
- F-12/F-13: fleet gauges and `ProbeRollout.status` are refreshed every 15 s (they were on the 10 min resync); `startedAt` is set when a status is first written.
- F-14: every status patch is attributed (`si_status_patch_fields_total{field}`, log `status.patched fields=[...]`) so the churning field is visible on the next run. The cause of 1.04 writes per CR per 30 min was NOT identified from code: a unit test shows an idle CR writes nothing over an hour of fake time. Read the counter after the next steady-state run.
- G12 script: the mid-replacement sampler ignores Terminating (and Failed) pods.

## 1.0.2
- Fix (F-7, blocker): `/healthz` and `/readyz` no longer depend on a reconcile having run. New `health.py`: an independent ticker task, the last Lease renewal, per-reconcile in-flight age (a wedged worker thread) and liveness of the long-running tasks (kopf, KV watches, workers); an idle leader stays healthy, a stuck one does not. Responses list the problems.
- Fix (F-8): `settings.scanning.disabled = True` (no cluster-wide CRD / namespace scanning, which RBAC denies); the watched namespace stays the configured one. No cluster-wide RBAC was added.
- F-9: the Event body is covered by a validation test; `event.failed` now logs the API's detail text. The invalid field could not be identified without the API's answer: check the next `event.failed detail=...` line.
- Tests: T0 "KV bitrate follows the rate file" waits for KV `running` first, takes the median of 5 samples (8 %), and prints the generator log; `d_gen.py` logs its achieved rate every 10 s.

## 1.0.1
- Fix (cluster test F-1, blocker): `kopf.OperatorRegistry()` has no login handler, so kopf never authenticated and no watch event was delivered. `build_registry` registers `@kopf.on.login` (service account, then kubeconfig).
- Fix (F-2): a KV value of another shape (legacy bridge entries in `SOURCE_STATE`) raised TypeError and restarted the watch every 2 s; parsing is type-checked and a bad entry is logged and skipped.
- Fix (F-3): a CR whose pod name is taken by a foreign pod backs off 5 s doubling up to the resync interval instead of a 5 s loop.
- Chart (F-5): the operator pod is no longer AppArmor Unconfined by default (PodSecurity baseline rejects it); probe pods keep Unconfined through `config.apparmorUnconfined`.

## 1.0.0
- First release (migration cycle 13), design `docs/design/cycle13-source-controller.md`, implementation notes `archive/cycles-0-25:docs/cycle13-implementation-notes.md`.
- Reconciles `LiveSource` -> one probe Pod (classes `cni`, `multicast-host`, `listener-host`) from the cycle 12 template and variants, unchanged.
  kopf is used only to receive watch events (no finalizers, no diff-base annotations, nothing persisted); one level-triggered work queue keyed by CR
  name, 8 workers, at most one reconcile per CR in flight; informer caches, no GET per reconcile; resync every 10 min with jitter.
- Lease leader election (`source-controller`, 15 s / 10 s / 2 s), exit at once when the Lease is lost.
- Sizing model with the cycle 12 refit constants (CPU 75 m + 9 m x Mb/s, memory 75 Mi + 1.06 x ring + 10 Mi x tool, limit +512 Mi), 5 Mb/s buckets with 2 % slack,
  basis spec / measured / legacy / default, `modelVersion` stamped, a changed model re-sizes every pod in place at the resize rate limit.
- Proactive in-place resize through `pods/resize` (limit first, then requests; shrink: requests first): triggers model-grow, safety-grow (working set >= 80 %
  of the limit, from probe-worker 1.1.0 `cgroup` KV fields or metrics.k8s.io), oom (exit 137 or `oom_kill` increment). Intent is written on the pod
  (annotations) before touching resources, so a crash resumes. Shrink: REQUESTS only (limits only behind `sizing.shrinkLimits`), after the lower level
  held for the whole window (default 30 min), never within the quiet period after a grow, 1 per 6 h; a dip shorter than the window changes nothing.
- Deferred / Infeasible / Error handling per design 4.7, memory cap (8 GiB and 50 % of the node), flap pin, fallback to replacement when `pods/resize` is missing.
- Make-before-break (cni, multicast-host) with `set_active` over `si.v1.probe.ctl.<pod_uid>.set_active` (probe-worker 1.1.0), break-before-make for listener-host
  with operator-allocated ports (`streaminsight.io/listener=true` nodes, `containerPort`), `ProbeRollout` pacing (5 % `maxUnavailable`, canary, pause).
- `engine` never restarts a pod; `streaminsight.io/record=probe` (needs `engine=probe`) replaces the pod make-before-break with `PROBE_SHADOW=false`;
  `streaminsight.io/shadow` (default true) decides whether `engine=legacy` still runs a shadow pod; flip-back grace for shadow-off pods.
- Status written only when it differs (merge patch): phase, reason, pod/node/class/listenAddress/image, `sizing`, quantized `measured`, `restarts`, conditions
  Scheduled / Resized / MemoryHeadroom / ConfigValid. Prometheus metrics and rate-limited Events.
