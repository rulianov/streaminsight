# Cycle 13: source-controller (LiveSource operator), design

**Status: DRAFT (2026-11-05).** Cycle 12 is still in its 24 h shadow window (ends 2026-11-06 17:00 UTC). Every resource constant here is the cycle 12
model, which the window data will refit (findings F-T1..F-T14 in `archive/cycles-0-25:docs/cycle12-test-results.md`). Parts that depend on the refit carry **[refit]**. Do not
hand this to the coder before section 11 gate G15 has numbers.

Parent plan: `docs/migration-plan.md` sections 5.2-5.9, 8.3-8.4, 10.3-10.5 and the cycle 13 entry. Reused unchanged: `deploy/probe-worker/pod-template.yaml`
and `pod-variants.yaml` (cycle 12), the fixture's `classify` / `choose_mbps` / `resources` as the reference implementation, the cycle 11 CRD, the
`streaminsight.io/engine` annotation and the probe-gateway contract.

Inputs checked (read-only, 2026-11-05): the docs above; `deploy/platform/crds/livesources.streaminsight.io.yaml`; `deploy/probe-worker/*`;
`tests/cycle12/fixture/fixture.py`; `services/probe-worker/api/events/state.kv.schema.json`; the cluster (`kubectl get/top/describe` only): k3s
`v1.36.5+k3s1`, one node `tsanalyzer` 88 CPU / 64320868Ki / 250 pods, 12.6 CPU and 18.8 GiB requested; metrics-server available; 13 fixture probe pods
Burstable, 0 restarts, requests 100-380m / 230-515Mi, limits request+512Mi, no explicit `resizePolicy`; usage 97-483m / 109-458Mi.
In-place resize was verified on this cluster by the main session (scratch pod 50m/64Mi/128Mi -> 200m/256Mi/512Mi, `resizePolicy: NotRequired`, 0 restarts).
Not tested here: memory shrink, node-full, resize of a probe pod under load.

## 0. Decisions at a glance

| Topic | Decision | Why / source |
|---|---|---|
| Shape | One operator (`source-controller`, Python + kopf, `services/source-controller/`), 2 replicas, one leader. It owns probe **Pods** (bare, ownerReference controller=true to the CR), listener port allocation, `ProbeRollout`, `LiveSource.status`. | Plan 5.2 (CR + Pod = 2 objects per source). kopf scale is **[unverified]**; cycle 14 decides the Go controller-runtime fallback (same CRD, same contract). |
| Watch model | kopf used only for watching and event dispatch (`@kopf.on.event` for LiveSource, Pod, Node; indexes). A single in-process, level-triggered work queue keyed by CR name does the reconcile. **No kopf finalizers, no kopf diff-base annotations** (event handlers persist nothing). Deletion uses ownerReference GC. | No write to the CR per handled event (API load proportional to churn, plan 5.8). Level-triggered + deterministic names = idempotent after a crash. [kopf event handlers: [kopf handlers](https://docs.kopf.dev/en/stable/handlers/)] |
| Leader election | **coordination.k8s.io Lease** `source-controller` in `streaminsight-staging` (15 s duration, renew 10 s, retry 2 s). Only the holder starts kopf (`--standalone`, namespace `streaminsight-ingest`). Lease lost -> process exits at once. | kopf's own peering uses a `KopfPeering` CRD with priorities and a 60 s keep-alive, and equal priorities freeze all instances ([kopf peering](https://docs.kopf.dev/en/stable/peering/), single source). A Lease is standard everywhere and is what cycle 11 already uses (follower, writer). |
| Sizing at create | `spec.expectedBitrateBps` > 0, else `status.measured` from a previous pod, else legacy's measured bitrate, else default 20 Mb/s; bucketed to 5 Mb/s with 2 % slack. | F12-1: all 13 CRs have `expectedBitrateBps: 0`. F-T5: plain round-up turns 20.0015 Mb/s into 25. |
| Growth | **Proactive in-place resize** through the `pods/resize` subresource, `resizePolicy: NotRequired` for cpu and memory. Two triggers: model (measured bitrate above the sized bucket) and safety (working set >= 80 % of the memory limit). **Limit first, then requests** (section 4.4). | In-place resize is stable since v1.35 ([K8s blog, v1.35 GA](https://kubernetes.io/blog/2025/12/19/kubernetes-v1-35-in-place-pod-resize-ga/); [resize task](https://kubernetes.io/docs/tasks/configure-pod-container/resize-container-resources/)). Verified on this cluster (above). A restart costs reception (section 5). |
| Restart fallback | OOM kill (kubelet `reason: Error`, exit code 137, **not** `OOMKilled`, F-T4) or KV `oom_kill` increment -> raise the limit in place at once; the kubelet has already restarted the container. Clusters without `pods/resize` (< 1.33): replace the pod make-before-break. | F-T4 (`memory.oom.group` kills tini too). |
| Shrink | Requests shrink after 30 min below 75 % of the bucket; the limit shrinks only when the working set is below 70 % of the new limit. **Not tested here.** | The kubelet allows a memory-limit decrease only if usage is below the new limit, best-effort; otherwise the resize stays in progress ([K8s blog](https://kubernetes.io/blog/2025/12/19/kubernetes-v1-35-in-place-pod-resize-ga/), [resize task](https://kubernetes.io/docs/tasks/configure-pod-container/resize-container-resources/)). |
| Status | Phase/reason/conditions as in cycle 11, plus `sizing` and a **quantized** `measured` block (written only when the 5 Mb/s bucket or the sizing changes). Never live telemetry. | Plan 5.2: status write load proportional to churn. |
| Engine flip | `engine` (who answers commands, who owns config) never restarts a pod. A new annotation `streaminsight.io/record` (who is the system of record = `PROBE_SHADOW`) does, make-before-break. | Cycle 12 8.4 keeps shadow and engine independent; cycle 11 4.6 needs a per-source cutover. |

## 1. Scope

In: reconcile `LiveSource` -> probe Pod for classes `cni`, `multicast-host`, `listener-host`; sizing and in-place resize; restart/OOM handling; listener port
allocation; `ProbeRollout` (paced make-before-break / break-before-make, canary, rollback); creation, deletion, resize and status rate limits; status phases
and reasons; Lease leadership; metrics and Events; engine/record flip semantics; CRD status additions (snippet, section 12).
Out: changes to legacy-core (never); per-source cutover tooling against legacy (cycle 16); health-service (cycle 15); `packing: shared` (built behind a flag,
off, not tested in this cycle; plan 5.7); scheduler preemption for resizes (alpha `InPlacePodVerticalScalingSchedulerPreemption`, off by default, not used).

Placement: operator Deployment in `streaminsight-staging`; probe pods in `streaminsight-ingest` (PSA privileged, AppArmor Unconfined, plan 10.5).

## 2. CRD and status schema (`v1alpha1`, additive)

Spec is unchanged (cycle 11 + `ringBuffer`, `bindGroupAddress`). Annotations read by the operator (all on the CR, none in `spec`, removed at cycle 16):

| Annotation | Values (absent =) | Meaning |
|---|---|---|
| `streaminsight.io/engine` | `legacy` \| `probe` (`legacy`) | who answers commands (probe-gateway routes on it) and owns the config (follower skips `probe`). Cycle 11 semantics. |
| `streaminsight.io/record` (new) | `legacy` \| `probe` (`legacy`) | system of record for telemetry/alarms. `probe` -> pod env `PROBE_SHADOW=false`, KV `SOURCE_STATE`. Valid only with `engine=probe`. |
| `streaminsight.io/shadow` (new) | `true` \| `false` (operator config `shadowDefault`, default `true` in staging) | run a shadow pod while `engine=legacy` |

Status (written only by the operator, field manager `source-controller`, only when the computed value differs):

```yaml
status:
  phase: Pending|Running|Restarting|Unschedulable|Disabled      # unchanged enum
  reason: "..."                                                  # human text, e.g. "resize deferred: node tsanalyzer has 0.2 GiB unrequested memory"
  podName, nodeName, probeClass, listenAddress, image, observedGeneration   # unchanged
  sizing:                                                        # new: what the running pod is sized for
    bitrateBps: 40000000                                         # the bucket
    basis: spec|measured|legacy|default
    cpu: "346m"; memoryRequest: "455Mi"; memoryLimit: "967Mi"    # desired (pod spec)
    applied: true                                                # pod status.containerStatuses[0].resources == desired
    lastResizeTime: "2026-..."; lastResizeReason: model-grow|safety-grow|oom|shrink|refit
    modelVersion: "c12-1"                                        # constants set used [refit]
  measured:                                                      # new, quantized: rewritten only when bucket or peak bucket changes
    bitrateBps: 38200000          # EWMA tau 60 s, at the time of writing
    peakBitrateBps: 41000000      # max of the EWMA over the last 10 min
    workingSetBytes: 402653184    # at the time of writing (not live)
    observedTime: "2026-..."
  restarts: {count: 0, lastReason: "OOM (exit 137)", lastTime: "..."}   # new: container restarts seen by the operator
  conditions:                                                    # map by type; lastTransitionTime only on status change
    - Scheduled     True|False   (Unschedulable reason from the scheduler message)
    - Resized       True|False   reason Applied|InProgress|Deferred|Infeasible|Error|CapReached|Unsupported
    - MemoryHeadroom True|False  reason Ok|Above80|OOMRecent
    - ConfigValid   True|False   reason e.g. RecordNeedsEngineProbe, SecretMissing, NoMulticastNode
```

Printer columns added: `Mbps` (`.status.sizing.bitrateBps`), `Mem` (`.status.sizing.memoryLimit`). Write budget: measured is a bucket crossing, not a
sample; with hysteresis (4.5) a steady source writes status a few times per day. Live bitrate stays in KV/TELEMETRY.

New CRD `ProbeRollout` (namespaced, `streaminsight-ingest`, one object `default`): `spec {image, maxUnavailablePercent: 5, strategy: auto, canarySelector,
paused}`, `status {phase, updated, total, failed, startedAt}`. The image of a new pod is `ProbeRollout.spec.image`; without the object, the operator's
configured default image.

## 3. Reconcile loop

Triggers (all enqueue the CR name; the queue dedupes): CR add/update/delete; owned Pod add/update/delete; Node label/allocatable change (re-check
`Unschedulable` CRs of that class); KV watch of `SOURCE_STATE_SHADOW` and `SOURCE_STATE` (feeds the in-memory sizer; enqueues only when a sizing trigger
fires); `ProbeRollout` change; resync every 10 min with jitter. Workers: 8 coroutines, at most one in flight per CR.

Per CR, from the informer caches only (no GET per reconcile):
1. **Desired pod?** `want = spec.enabled && (engine == probe || shadow)`. `record=probe` with `engine=legacy` -> `ConfigValid=False`, treated as `record=legacy`.
2. **Class**: as `fixture.classify` (udp/rtp Class D + interface -> `multicast-host`; srt/rist caller -> `cni`; srt/rist listener and unicast UDP ->
   `listener-host`). `interface` is a nodeSelector **only** for `multicast-host` (F12-2).
3. **Render** the cycle 12 template + variants. Add `resizePolicy: [{cpu, NotRequired}, {memory, NotRequired}]`, label
   `app.kubernetes.io/managed-by: source-controller` (replaces `fixture: cycle12`), ownerReference `controller: true, blockOwnerDeletion: true`, and
   annotations `streaminsight.io/template-hash` (hash of the rendered pod **excluding** resources and `position`), `streaminsight.io/sized-bitrate-bps`,
   `streaminsight.io/last-resize` (`<unix>:<reason>`), `streaminsight.io/active`. Hysteresis memory lives on the pod, so a restarted operator keeps it.
4. **Act** (first matching row):

| State | Action |
|---|---|
| no pod, want | allocate listener port if needed; create (create limiter); phase `Pending` |
| pod, !want | delete gracefully (delete limiter). Shadow-off after a flip back: wait up to `flipBackGrace` (10 min) and while KV shows a recording |
| pod `Failed`/evicted/terminated by node loss | recreate (create limiter) |
| `template-hash` differs, cause spec edit | replace now (make-before-break for `cni`/`multicast-host`, break-before-make for `listener-host`); not paced by the rollout |
| `template-hash` differs, cause image | replace when `ProbeRollout` grants a slot |
| only `position` differs | patch the pod annotation `streaminsight.io/spec` in place (the probe reads the spec once; no restart) |
| resources differ from the sizer's decision | resize (section 4) |
| more than one pod, replacement done | delete the old (inactive) one |

5. **Status**: compute, compare with the cached status, patch the status subresource only if different.

Make-before-break: create the new pod with `streaminsight.io/active: "false"`; wait for KV `status == running` from the new pod uid (timeout 60 s ->
delete it, keep the old, reason); send `set_active` to the new pod, then to the old (`false`), then delete the old. Only the active pod subscribes to command
subjects (otherwise both would answer and a recording would start twice). **Dependency: probe-worker 1.1.0** (section 10).

## 4. Resources: default, growth, shrink

### 4.1 Model (cycle 12 constants) [refit]

`mbps = bucket(bitrate)`, `bucket(x) = 5 x max(1, ceil(x / 5 Mb/s - 0.02))`.
- CPU request `30m + 7m x mbps`, no CPU limit (plan 5.4). Cycle 12 fit (first 1.5 h, F-T3): `66m + 7.9m x mbps`.
- Memory request `100 + captureSeconds x mbps / 8 + 15 (SRT/RIST) + 40 (supervisor)` MiB; disk ring keeps `ring / 13.6`. F-T3 fit:
  `54 + 1.06 x ring + 8 (tool)`; F-T2: supervisor + `resource_tracker` = 48 MiB, decision pending (inline mode or no tracker).
- Memory limit `request + 512 MiB` (256 kernel receive queue + 256 thumbnail decode). These two bursts are seconds long, so proactive resize cannot replace
  this headroom; cycle 14 measures `memory.stat sock` and may lower it.

The constants live in the operator ConfigMap (`model.*`, same keys as `deploy/probe-worker/values.yaml` `podTemplate`) with `modelVersion`. Changing
them triggers a **paced re-size of all pods** (`lastResizeReason: refit`, resize limiter), never a replacement.

### 4.2 New LiveSource

Bitrate basis, first that applies: (1) `spec.expectedBitrateBps > 0`; (2) `status.measured.peakBitrateBps` (survives pod replacement and operator
restart); (3) legacy's current `metrics.bitrate_bps` for the same source id from KV `SOURCE_STATE` (bridge-fed, cycle 10) when present; (4)
`defaultBitrateMbps` (20). `status.sizing.basis` records which. After 10 min of `running` data, the measured value governs both ways (4.3, 4.5); the spec
value is not a floor.

### 4.3 Growth without losing reception

Inputs, per source, in memory: from KV every 2 s, `metrics.bitrate_bps` (EWMA, tau 60 s; frozen while `status != running` so an outage never looks like
a drop) and the container working set. **Working set comes from probe-worker 1.1.0** KV fields `cgroup.memory_current`, `inactive_file`, `memory_max`,
`oom_kill` (read from `/sys/fs/cgroup`, cgroup v2); working set = current - inactive_file (the kubelet's definition). Fallback when the fields are absent:
`metrics.k8s.io` PodMetrics, one namespace list every 15 s.

| Trigger | Condition | New size |
|---|---|---|
| model-grow | EWMA > `sized x 1.10` for 60 s | `bucket(peak EWMA)` model values |
| safety-grow | working set >= 80 % of the current limit (2 samples) | limit = `max(model limit, working set / 0.6)`, requests from the model; cooldown 60 s, may repeat |
| oom | container restart with exit 137 / `oom_kill` increment | limit = `max(model limit, 1.5 x old limit)`; condition `MemoryHeadroom=False OOMRecent` for 1 h |

Why it works for the 20 -> 40 Mb/s case: the ring needs `60 s x 20 Mb/s / 8` = 150 MiB more and fills over 60 s; the model trigger fires at about 60 s and
the limit already has 512 MiB headroom, so the resize lands long before the limit. The safety trigger covers jumps the headroom cannot (for example
20 -> 100 Mb/s: +600 MiB ring). The in-place resize changes `memory.max` of the running cgroup; the CPython receiver does not size anything from the limit,
so nothing restarts. (The v1.35 blog says Python and Java runtimes do not support memory resize without restart; that is about runtimes that size a heap at
start, which CPython does not [single source, gate G4 proves it for this workload].)

### 4.4 Actuation order (limit first)

1. `PATCH pods/<name>/resize`: memory **limit** only (requests unchanged). A limit-only change does not need scheduler capacity [unverified that the kubelet
   never defers a limit-only increase; gate G6b checks], so reception is protected even on a full node.
2. Next reconcile: requests (cpu, memory) to the model. These may be `Deferred` on a full node.
3. Done when `status.containerStatuses[0].resources` equals the spec and no `PodResizePending`/`PodResizeInProgress` condition is left; then the pod
   annotations and `status.sizing` are updated.

The QoS class never changes (Burstable: no CPU limit, memory limit > request), so the API never rejects the resize for QoS. Not resizable: static CPU or
Memory Manager nodes, swap-using pods (memory) ([K8s blog](https://kubernetes.io/blog/2025/12/19/kubernetes-v1-35-in-place-pod-resize-ga/)) ->
`Resized=False Unsupported` -> replacement fallback (4.7).

### 4.5 Hysteresis, anti-flap, caps

- Bucket width 5 Mb/s; grow band +10 % for 60 s; shrink band below 75 % of the bucket for 30 min, and no grow in the last 6 h.
- Per pod: at most 1 model resize per 10 min, 3 per hour, 1 shrink per 6 h; safety and oom triggers bypass the model limits but not their own cooldown.
- No sizing decision while KV is older than 10 s, the source is not `running`, or the pod was started less than 10 min ago (ring not yet full), except
  safety/oom.
- Cap `maxMemoryLimit` (default 8 GiB) and 50 % of the node's allocatable; above -> `Resized=False CapReached`, Warning Event, metric.
- A flapping source (more than 3 bucket changes per hour) is pinned at its highest bucket for 24 h (`reason: flapping, pinned`).

### 4.6 Shrink (NOT yet tested here)

Requests go down to the model value, but never below 1.1 x the current working set. The limit goes down to `max(model limit, working set / 0.7)`. If the
kubelet keeps the resize `InProgress` (usage above the new limit) for 5 min, the operator restores the previous limit, sets `Resized=False Error` with the
kubelet's message and does not retry for 6 h. Risk [unverified]: the receiver's RSS may not fall after a bitrate drop (1316-byte datagrams freed back to the
glibc heap are not always returned to the OS), so the working-set rule may block limit shrinks and only requests shrink. Gate G5 measures it. Shrink is
enabled by default for requests and limits; open question 5 can make it requests-only.

### 4.7 Node full and relocation (NOT yet tested here)

| Kubelet answer | Operator behaviour | Status |
|---|---|---|
| `PodResizePending` `Deferred` | keep the desired spec; the kubelet retries (higher PriorityClass first: `si-probe` is above batch) ([resize task](https://kubernetes.io/docs/tasks/configure-pod-container/resize-container-resources/)); the limit from step 1 is already applied | `Resized=False Deferred`, reason with the kubelet message, `si_resize_pending{reason="Deferred"}` |
| `PodResizePending` `Infeasible` | revert the request part to the last applied value; keep the limit; relocate if enabled | `Resized=False Infeasible` |
| `PodResizeInProgress` `Error` | retry after 5 min, at most 3 times | `Resized=False Error` |
| New pod `Unschedulable` | stays Pending; cluster autoscaler or a new node fixes it | phase `Unschedulable`, scheduler message, `si_sources_unschedulable{reason}` |

Relocation (`relocate.enabled`, default **false** on a single node): after `Deferred` for 15 min or `Infeasible`, create a make-before-break replacement with
the new size; if it is not Running within 2 min, delete it and stay. Cost: a new pod (empty ring and 1 h history), no gap for `cni`/`multicast-host`.
Kubelet/scheduler race on resize is a known upstream issue ([kubernetes#126891](https://github.com/kubernetes/kubernetes/issues/126891)); the scheduler uses
the max of desired, allocated and actual requests while a resize is pending (resize task doc), which bounds the overcommit.

## 5. What a restart costs (why proactive)

| Event | Gap (cycle 12 table 2) | Lost | Alarm |
|---|---|---|---|
| in-place resize | 0 (verified on a scratch pod; G4 on a probe) | nothing | none |
| receiver child restart (in-pod supervisor) | 3.5-9 s | counters, ring, 1 h history, running recording, armed trigger [unverified that triggers survive: they live in the child] | `RECEIVER_RESTART` |
| container restart / OOM | 3.8-9.6 s; a second one within 10 min adds kubelet back-off 10 s, 20 s, ... ([pod lifecycle](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)) | as above | `RECEIVER_RESTART (container restart N)` |
| pod replaced make-before-break | ~0 | ring and history of the old pod | none (graceful stop) |
| pod replaced break-before-make (listener) | 6-9 s | as above | none |

## 6. Rate limits

| Limiter (token bucket, cluster-wide, in the leader) | Default |
|---|---|
| pod create | 10/s, burst 20 (plan 5.5) |
| pod delete | 10/s |
| pod resize (all triggers; safety/oom have a reserved 2/s lane) | 5/s, burst 10 |
| CR status patch | 20/s |
| Events | 1 per CR per reason per 10 min; 5/s total |
| kube client | QPS 50, burst 100 |
| Rollout | `maxUnavailablePercent` (5 %) of sources not yet Running on the new image at once |

At 5,000 sources a model refit re-sizes everything in about 17 min at 5/s.

## 7. RBAC and security

ServiceAccount `source-controller` (namespace `streaminsight-staging`):
- Role in `streaminsight-ingest`: `livesources` get/list/watch (the operator never writes spec or annotations), `livesources/status` patch/update, `proberollouts` get/list/watch, `proberollouts/status` patch, `pods` get/list/watch/create/
  delete/patch, **`pods/resize` patch**, `events` (events.k8s.io) create/patch.
- Role in `streaminsight-staging`: `leases` get/create/update (name `source-controller`).
- ClusterRole: `nodes` get/list/watch; `metrics.k8s.io pods` list (fallback only).
- **No Secret access** (cycle 11 VAP). The kubelet mounts the passphrase Secret; a missing Secret is detected from the pod (`ContainerCreating`, FailedMount
  Event) -> `ConfigValid=False SecretMissing`.
- Pod-create rights imply the power to mount any Secret in the namespace. Add a ValidatingAdmissionPolicy for pods created by this SA: image repository
  `.../streaminsight/probe-worker`, Secret volumes only `si-source-*` with the registry label, `serviceAccountName: probe-worker`,
  `automountServiceAccountToken: false`, no `hostPID`/`hostIPC`, capabilities drop ALL ([VAP](https://kubernetes.io/docs/reference/access-authn-authz/validating-admission-policy/)).
- Operator pod: non-root, read-only rootfs, no capabilities, AppArmor Unconfined (k3s value). NATS: subscribe KV watches, publish `set_active` only.

## 8. Failure modes

| Failure | Effect | Handling |
|---|---|---|
| Operator down / no leader | running probes unaffected (bare pods, kubelet restarts containers); no creates, resizes, status | standby takes the Lease in <= 15 s + relist |
| Two leaders briefly (Lease expiry race) | duplicate actions | deterministic pod names (AlreadyExists), resize patches carry the same computed value, deletes use `preconditions {uid, resourceVersion}` |
| Operator crash mid-replace | 2 pods for one source | next reconcile finishes or rolls back from pod annotations (`active`, template-hash) and KV |
| Operator crash mid-resize | spec says new, status says old | desired lives in the pod spec; reconcile continues from it |
| NATS down | no bitrate or working set | model triggers frozen; safety trigger from `metrics.k8s.io`; OOM path from pod status; MBB replacements wait (no `running` signal) |
| metrics-server and NATS down | no proactive resize | OOM fallback only; `si_sizer_blind` gauge alerts |
| API server down | nothing changes | client back-off; on recovery full resync |
| Kubelet refuses / defers resize | section 4.7 | status + metrics |
| CR deleted | GC deletes the pod (ownerReference) | listener port freed from the in-memory map on the delete event |
| Fixture pods from cycle 12 present | name collision | not adopted: `99-cleanup.sh` deletes them first (one reconnect per source, shadow only) |
| Repeated OOM (more than 3 in 1 h) after raising to the cap | reception keeps breaking | `CapReached` Warning; recommend `ringBuffer: disk` in the reason |

## 9. Observability

Prometheus `/metrics` (port 8080, ServiceMonitor optional): `si_sources{phase,class}`, `si_sources_pending{class}`, `si_sources_unschedulable{reason}`,
`si_reconcile_duration_seconds` (histogram), `si_reconcile_queue_depth`, `si_reconcile_errors_total{kind}`, `si_pod_actions_total{action=create|delete|replace}`,
`si_pod_resize_total{trigger,direction,result}`, `si_resize_pending{reason}`, `si_resize_latency_seconds` (patch -> applied), `si_probe_oom_total`,
`si_memory_headroom_ratio` and `si_sized_over_measured_ratio` (histograms, no per-source labels: 5,000 series avoided), `si_api_writes_total{resource,verb}`,
`si_limiter_wait_seconds{limiter}`, `si_leader`, `si_sizer_blind`. Events on the CR (rate-limited, section 6): `Created`, `Replaced`, `Resized`,
`ResizeDeferred`, `ResizeInfeasible`, `OOM`, `Unschedulable`. JSON logs: CR name, source key, pod uid, action, reason; never a spec dump (the spec has no
secret, but keep logs small). Alerts: pending/unschedulable > 0 for 10 min, `si_resize_pending{Deferred}` > 0 for 30 min, any OOM, `si_sizer_blind`.

## 10. Dependencies

- **Hard**: cycle 11 (CRD, engine, follower skipping `engine=probe`, gateway); cycle 12 **DONE** (24 h window passed, template, KV state, restart
  semantics); the cycle 12 refit (G15 inputs).
- **probe-worker 1.1.0** (additive, touches cycle 12's service, open question 1): (a) KV fields `cgroup {memory_current, inactive_file, memory_max,
  oom_kill}`; (b) verb `set_active {active, epoch}` and command subscription only while active; (c) `active` also read from the downward-API annotation file
  as a backstop. Without (b), make-before-break of record pods is not safe; shadow-only pods can still be replaced.
- **Platform (main session, serial)**: CRD status fields + `ProbeRollout` CRD, VAP for operator-created pods, NATS permissions. Snippets in section 12.
- **Soft**: cycle 10 bridge-fed `SOURCE_STATE` for basis (3) of 4.2.
- **Needed by**: cycle 14 (control-plane test, 2,000 CRs), cycle 15 (status, pods), cycle 16 (record flip at cutover).

## 11. Acceptance gates (tester, `tests/cycle13/`)

Fixtures: the synthetic SRT source of cycle 12 (`c12-synth-srt`, CR named with `source_registry.crmap.cr_name`, F-T6) with an in-cluster generator whose
bitrate can be stepped; scratch CRs `c13-*`. Real inputs only where stated.

1. **G1 one pod per CR**: every enabled CR with `want` has exactly one pod (two only during make-before-break), disabled none; 13 real CRs + 50 scratch.
2. **G2 edits**: a spec edit replaces the pod within 5 s (make-before-break for `cni`); a `position`-only edit changes no pod uid; CR delete removes the pod.
3. **G3 default sizing**: new CR with `expectedBitrateBps: 0` and no history -> 20 Mb/s model, `basis: default`; with 35 Mb/s -> 35 Mb/s bucket,
   `basis: spec`; replaced pod of a measured source keeps `basis: measured`; 20.0015 Mb/s -> 20 bucket.
4. **G4 grow 20 -> 40 Mb/s, no restart**: generator steps 20 -> 40 Mb/s. Within 90 s: pod spec and `containerStatuses[0].resources` show the 40 Mb/s
   model, cgroup `memory.max` equals the new limit, `status.sizing.bitrateBps` 40000000. Over the whole step: same pod uid, `restartCount` 0, same KV
   `boot` and `receiver_pid`, no sample with `bitrate_bps` 0, packet counter monotonic, no `RECEIVER_RESTART`, 0 socket drops. Variant 20 -> 100 Mb/s with
   `model-grow` disabled: the safety trigger fires at >= 80 % and no OOM occurs.
5. **G5 memory shrink**: 40 -> 20 Mb/s with test hysteresis (`shrinkAfter` 5 min): requests shrink; the limit shrinks only if the working set rule allows;
   if the kubelet holds the resize `InProgress`, the operator reverts after 5 min and status shows `Error` with the message; 0 restarts, 0 OOM. Report
   RSS before/after (answers the glibc question in 4.6).
6. **G6 node full**: (a) `Infeasible`: scratch CR with `maxMemoryLimit` raised, forced to a size above allocatable -> `Resized=False Infeasible`, pod
   unchanged and receiving; (b) `Deferred` (needs approval, open question 2): low-priority placeholder pods request the remaining node memory; a grow
   applies the limit step, requests stay `Deferred`, status and `si_resize_pending` show it; placeholders removed -> applied without operator action,
   0 restarts; (c) a new CR while full -> `Unschedulable` with the scheduler message, Running after the placeholders go.
7. **G7 OOM fallback**: scratch source, safety trigger off, limit just above the ring -> one OOM (exit 137, `reason: Error`); the operator raises the
   limit within 10 s of the restart, `MemoryHeadroom=False OOMRecent`, exactly one `RECEIVER_RESTART`, no second OOM in 30 min.
8. **G8 operator crash/restart idempotence**: `kill -9` the leader (i) mid-resize, (ii) mid-make-before-break, (iii) idle. After takeover: 0 probe
   container restarts, the set of pod uids changes only by the interrupted replace, the resize completes once, status equals the pre-crash computation,
   and a full resync with nothing changed makes 0 writes (`si_api_writes_total` and API audit by field manager).
9. **G9 leader failover**: delete the leader pod: standby holds the Lease within 20 s, 0 probe restarts.
10. **G10 flip legacy <-> probe on the fixture source**: `engine=probe` -> gateway routes to the probe within 1 s, thumbnail/pidstats/capture answered,
    same pod uid and `restartCount`; back to `legacy` within 1 s. With `shadow=false`: the flip creates the pod (gateway "receiver is starting" until
    Running), the flip back deletes it after `flipBackGrace`, deferred while a recording runs. Then the same on the real `la` and `SPORTS1-VVC` **only with
    the user's explicit approval** (denied in cycle 12), preconditions and 2 h limit as cycle 12 8.4.
11. **G11 record flip on the fixture source**: `record=probe` (with `engine=probe`) -> make-before-break to a pod with `PROBE_SHADOW=false`, KV
    `SOURCE_STATE`, non-shadow alarms, commands answered by exactly one pod throughout; back to `legacy`. `record=probe` with `engine=legacy` ->
    `ConfigValid=False`, no pod change.
12. **G12 rollout/rollback** (plan): all sources at 5 % `maxUnavailable`, no gap > 5 s for callers and multicast; rollback restores the image.
13. **G13 placement**: multicast CR with no labelled node -> `Unschedulable` with reason; two listener CRs never share node:port.
14. **G14 rate limits and write budget**: 200 scratch CRs -> creates <= 10/s; a model-constant change re-sizes at <= 5/s with 0 restarts; 1 h steady state
    with 13 + 200 CRs: CR status writes only on change (target < 1 per CR per hour).
15. **G15 cycle 12 model refit check** (blocks coding of 4.1 values): from the 24 h R2 samples fit CPU and memory per profile; resolve F-T2 (supervisor
    48 MiB) and F-T5 (rounding). Pass when, for every one of the 13 sources, the refit request is within 20 % of the 24 h p95 working set (memory) and of
    the mean CPU, the 24 h peak working set is <= 70 % of the limit, and `modelVersion` is bumped. Record the constants in this doc and in the plan.

## 12. Snippets for shared files (main session; nothing applied)

- `deploy/platform/crds/livesources.streaminsight.io.yaml`: add under `status.properties` the `sizing`, `measured`, `restarts` objects of section 2
  (all optional, no defaults) and the two printer columns; `v1alpha1` unchanged; T0 check: 13 CRs keep their resourceVersion.
- `deploy/platform/crds/proberollouts.streaminsight.io.yaml` (new, section 2).
- `deploy/platform/policies/probe-pod-creator.yaml` (new VAP + binding, section 7).
- `deploy/platform/nats/`: operator user may subscribe `$KV.SOURCE_STATE.>`, `$KV.SOURCE_STATE_SHADOW.>`, publish `si.v1.probe.cmd.*.set_active`.
- `docs/migration-plan.md` cycle 13: status line, the `record`/`shadow` annotations, proactive resize, gates G1-G15.

## 13. Trade-offs

| Decision | Gain | Cost |
|---|---|---|
| In-place resize vs replace | no gap, keeps ring/history | needs K8s >= 1.33 (stable 1.35), node-local only, memory-shrink is best-effort |
| Limit first, then requests | reception protected on a full node | requests briefly understate use (packing slightly optimistic) |
| Working set from the probe (KV) vs metrics-server | 2 s resolution, no extra dependency on clouds where metrics-server is optional | probe-worker 1.1.0 needed; metrics-server is the fallback |
| Quantized `measured` in status | sizing survives restarts and replacements; visible in `kubectl get` | a few status writes per source per day |
| Lease instead of kopf peering | standard, fast failover, no extra CRD | small own code (reuse cycle 11 Lease CAS) |
| No adoption of cycle 12 fixture pods | simpler, one code path | one reconnect per shadow source at deploy |

## 14. Open questions for the user

1. probe-worker 1.1.0 (KV cgroup fields, `set_active`): may the cycle 13 coder change cycle 12's service once cycle 12 is DONE?
2. G6b needs placeholder pods that request the free node memory for about 15 min; other services' scale-ups would stay Pending meanwhile. Approve, and in
   which window?
3. Flip of the real `la` and `SPORTS1-VVC` (G10): explicit approval needed (the permission system denied it in cycle 12).
4. After cycle 12: keep shadow pods for all 13 inputs (`shadowDefault: true`, a third SRT caller per source continues) or only for flipped sources?
5. Memory shrink: limits and requests (default) or requests only until G5 shows RSS really falls?
6. F-T2: inline supervisor mode or no `resource_tracker`? It changes the base constant by up to 48 MiB per pod.
7. `maxMemoryLimit` default 8 GiB, and relocation default off on one node, on with >= 2 nodes: agree?

## Sources

- In-place resize, conditions, deferred retry order, prerequisites: https://kubernetes.io/docs/tasks/configure-pod-container/resize-container-resources/
- v1.35 GA, memory-limit decrease best-effort, limitations, Python/Java note: https://kubernetes.io/blog/2025/12/19/kubernetes-v1-35-in-place-pod-resize-ga/
- Kubelet/scheduler race: https://github.com/kubernetes/kubernetes/issues/126891 (cited by the v1.35 blog; not read directly)
- kopf peering (single source for the peering behaviour): https://docs.kopf.dev/en/stable/peering/ ; kopf handlers: https://docs.kopf.dev/en/stable/handlers/
- Container restart back-off: https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/
- ValidatingAdmissionPolicy: https://kubernetes.io/docs/reference/access-authn-authz/validating-admission-policy/
- Local evidence: `archive/cycles-0-25:docs/cycle12-test-results.md` (F-T2, F-T3, F-T4, F-T5, F-T6, table 2), `docs/design/cycle12-probe-worker.md` 9.3-9.4, the main session's
  in-place resize check on this cluster.

### 14.1 Decisions (user, 2026-11-06)

1. Yes: the cycle 13 coder may change probe-worker (1.1.0: cgroup memory fields in the KV state, `set_active` verb) once cycle 12 is done.
2. Yes: G6b (placeholder pods filling the node's free memory for about 15 minutes) is approved, any window; the tester picks a quiet one and cleans up.
3. Yes: flipping the real inputs `la` and `SPORTS1-VVC` (and other sources if needed) is approved. Order: after the cycle 12 shadow window, one source at a time, revert on trouble.
4. Yes: keep shadow pods on all 13 inputs.
5. Left to the main session. Decision: shrink REQUESTS only (CPU and memory requests) until G5 shows that receiver RSS actually falls after a bitrate drop; limits are not lowered before then. The user requires a cool-down on shrinking so short-lived bitrate variations do not trigger resizes: shrink only after the lower level has held for the whole shrink window (default 30 min, configurable), never within the same window after any grow, and a grow resets the shrink timer. G5 must test a bitrate that dips for less than the window and show NO resize.
6. Left to the main session. Decision: keep the supervisor in cycle 13 (no behaviour change); the inline-mode decision moves to cycle 14 with the scale benchmark, using the refit memory model.
7. Accepted if the cap suffices for a pod: 8 GiB per pod covers the model up to about 100 Mb/s at 60 s capture (about 100 + 750 + 55 MiB plus headroom). The operator sets `MemoryCapReached` instead of exceeding it. Relocation stays off on one node.
