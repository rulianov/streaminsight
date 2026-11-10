# Cycle 14: proposed edits to shared files (main session applies; nothing here is applied)

Design: `docs/cycle14-scale-benchmark.md`. Apply serially in the main session, in the deploy queue order, before the cycle 14 cluster run.
Items marked **(A1)**, **(A2)**, **(A4)** need the user's approval of that packet (design 2.3) before they are applied to the cluster; editing the
files in git is fine without it.

## 1. `docs/migration-plan.md`

### 1.1 Cycle 14 section: status line (insert under the heading)

```markdown
**Status: DESIGNED (2026-11-09).** Design `docs/cycle14-scale-benchmark.md`, proposed shared edits `docs/cycle14-shared-snippets.md`. Isolated namespaces
`si-c14-bench` / `si-c14-cp`, private bench NATS and operator, PriorityClass `si-bench` (-1000, never preempts), in-cluster guard with HOLD/ABORT
thresholds and automatic teardown; density driven by the gated `file://` loopback input (probe-worker 1.2.0, source-controller 1.1.0
`testInputs`), multicast via a dummy interface (never `bond0`), 2,000 Running pods on kwok fake nodes. Code in this cycle: si-loadgen 0.1.0,
probe-worker 1.2.0, source-controller 1.1.0, alarm-service 1.1.0 and metrics-service 1.1.0 (hard PostgreSQL caps). Approvals: A1 setup (+ its
teardown), A2 dummy interface, A4 kwok, A5 235-pod window, A6 shared-PG scratch rows, A7 cap rollout. Runs after the cycle 15 24 h shadow window.
```

### 1.2 Cycle 14 section: replace the "Load generator" and "Load steps" bullets

```markdown
- **Load generator `si-loadgen`** (test-only, `services/si-loadgen/`; design `docs/cycle14-scale-benchmark.md` 4):
  - (a) multicast: a hostNetwork sender on a **non-persistent dummy interface `si-bench0`** (198.18.14.1/32, TTL 0, multicast loopback), groups
    239.255.14.0/24, common and distinct ports. Never on `bond0` or the media VLAN (node prep A2);
  - (b) SRT listener generators, 25 listeners per pod (`srt-live-transmit` serves one caller per listener), at most 100 sources;
  - (c) `file://<asset>?realtime=1&mbps=N`: an in-pod pacer feeds the unmodified receiver over `udp://127.0.0.1`, gated by
    `PROBE_TEST_INPUTS=1` (bench image only) and source-controller `config.testInputs` (default false).
- **Load steps per node**: bench pod headroom H = 225 - pods at G0 - 6; steps 10, 50, 100, 150, top (within H and the resource admission rule) for
  5, 20 and 50 Mb/s; each held 30 min, the top step 2 h (D50 1 h). 235 total pods only under approval A5. Criterion 1 is evaluated at the top
  admitted step and extrapolated above it; the capacity table marks extrapolated rows.
- **Control-plane test**: 2,000 LiveSources whose pods run on kwok fake nodes (approval A4), with a probe simulator for KV state, telemetry and
  `set_active`; health-service's 5 s LIST measured at 2,000 and 5,000 pods (cycle 15 D2).
```

### 1.3 Cycle 14 acceptance: clarifications (append to the list)

```markdown
  9. Safety (all stages): 0 restarts/OOMs/evictions of non-bench pods, the 13 real sources uninterrupted (except SRT reconnects also seen by
     legacy-core), shared NATS unchanged, guard ABORT thresholds never crossed by real-source criteria; teardown leaves no bench object.
  10. "k3s server CPU under 50 % of its allocation": allocation = 8 cores (k3s is a host process with no reservation); pass = p95 < 4 cores at steady 2,000.
  11. PostgreSQL: alarm-service and metrics-service never hold more connections per pod than their cap (G10); the measured per-role budget is
      recorded in section 6.1.
```

### 1.4 Section 6.4: TELEMETRY at scale (append after the NATS retention table)

```markdown
TELEMETRY is bounded by `max_bytes` 2 GiB before `max_age` 2 h above about 235 sources: at 1.25 KB/s per source it holds about 14 min at 2,000
sources (2 h would need about 18 GB). Cycle 14 G8 measures the real bytes per message; the metrics writer must stay within the retention
(lag alert 5 s is far inside it), and the JetStream `maxSize`/PVC is raised only when the replay window matters.
```

### 1.5 Cycle 10 / cycle 9 open item (edit the sentence "neither alarm-service nor metrics-service has a hard PostgreSQL connection cap (cycle 14)")

```markdown
... hard PostgreSQL connection caps are designed in cycle 14 (alarm-service 1.1.0: api 3 + ingest 2 per pod; metrics-service 1.1.0: api 3 +
writer 3 per pod; psycopg_pool, 503 on exhaustion). scte35-service (soft pool) and catalog, analysis, pq, media-batch, media-inspector
(connection per operation) have no cap either: cycle 16 hardening.
```

### 1.6 Section 12.4 (append)

```markdown
- PostgreSQL `max_connections` 100 -> 200 (one CNPG restart) or a CNPG `Pooler`: decide with the cycle 14 G0/G10 per-role numbers
  (design `docs/cycle14-scale-benchmark.md` 11.3: the capped worst case of alarms + metrics + notify + health alone is about 100).
```

## 2. `deploy/README.md`: new section "5.x Cycle 14: scale benchmark" (after the cycle 15 section)

```markdown
### 5.x Cycle 14: scale benchmark (test-only; nothing stays deployed)

Design `docs/cycle14-scale-benchmark.md`. Runs one stage at a time on a quiet node, after the cycle 15 24 h shadow window.

# 0. approvals (user): A1 always; A2 for stage M, A4 for stages C2-C4, A6 for stage T, A5 for the 235-pod window
# 1. images (Kaniko): si-loadgen 0.1.0, probe-worker 1.2.0 and 1.2.0-<sha>-bench, source-controller 1.1.0, alarm-service 1.1.0, metrics-service 1.1.0
# 2. platform (main session, A1): deploy/si-loadgen/platform/ (namespaces + quotas, PriorityClass si-bench, bench ClusterRoles)
kubectl apply -f deploy/si-loadgen/platform/ --kubeconfig=$KC
# 3. node (A2, sudo on 192.0.2.105; not persistent):
#    sudo ip link add si-bench0 type dummy && sudo ip link set si-bench0 multicast on up && sudo ip addr add 198.18.14.1/32 dev si-bench0
# 4. kwok (A4): deploy/si-loadgen/kwok/ (pinned v0.8.0 manifests + stage-fast), pilot node first: tests/cycle14/40-c2-pilot.sh
# 5. bench infra: helm upgrade --install si-c14 deploy/si-loadgen -n si-c14-bench --set image.tag=0.1.0-<sha> ...
# 6. run: tests/cycle14/run-all.sh starts the in-cluster driver (Job c14-driver) and returns; progress: kubectl -n si-c14-bench get cm c14-guard -o yaml
# 7. cleanup: tests/cycle14/99-cleanup.sh (dry run) then --execute for L1+L2; L3 (cluster-scoped + node) by the main session: 99-cleanup.sh --level 3 --execute
```

Rollback: the bench changes no real release. alarm-service/metrics-service 1.1.0 (A7, after G10): `helm rollback alarm-service <rev> -n streaminsight-staging`,
`helm rollback metrics-service <rev> -n streaminsight-staging` (no schema change).

## 3. `deploy/platform/cnpg/cluster.yaml`: server-side connection backstops (managed roles)

Add `connectionLimit` to the existing role entries (the CNPG `managed.roles[]` field exists in the installed CRD, cycle 15 deploy notes). Values =
the chart worst cases (design 11.3) so a correct deployment never hits them; a leak or an uncapped service is stopped at the role, not at the server:

```yaml
      - name: alarms
        connectionLimit: 28      # cycle 14: api 6 x 3 + surge 3 + ingest 2 + 2 + migrate Job 2 (alarm-service 1.1.0 caps)
      - name: metrics
        connectionLimit: 30      # cycle 14: api 6 x 3 + surge 3 + writer 3 + 3 + migrate Job 2 (metrics-service 1.1.0 caps)
      - name: notify
        connectionLimit: 22      # cycle 10: 3 x 5 + scratch 5 + Job 2
      - name: health
        connectionLimit: 27      # cycle 15: 5 x 5 + Job 2
```

Apply only together with or after alarm-service/metrics-service 1.1.0 (A7): with 1.0.x an API burst would now get connection errors at the role
limit instead of exhausting the server (better, but visible). Uncapped roles (`scte35`, `catalog`, `analysis`, `pq`, `mediabatch`,
`mediainspector`) get no limit until their cycle 16 caps; the cycle 14 G0 per-role numbers go into a comment block above `managed.roles`.
The `metrics`, `notify` and `health` role entries are still missing in this file (cycle 10/15 follow-up): add them first.

## 4. Bench platform objects (A1), kept OUT of `deploy/platform/` (test-only): `deploy/si-loadgen/platform/`

Listed here because they are cluster-scoped and applied by the main session:

```yaml
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata: { name: si-bench, labels: { streaminsight.io/bench: c14 } }
value: -1000
preemptionPolicy: Never
globalDefault: false
description: "cycle 14 benchmark pods: never preempt, always preempted first"
---
apiVersion: v1
kind: Namespace
metadata:
  name: si-c14-bench
  labels:
    streaminsight.io/bench: c14
    pod-security.kubernetes.io/enforce: privileged      # probe template: AppArmor Unconfined; stage M: hostNetwork sender and fixture probes
---
apiVersion: v1
kind: ResourceQuota
metadata: { name: c14-ceiling, namespace: si-c14-bench, labels: { streaminsight.io/bench: c14 } }
spec:
  hard:
    pods: "<H from G0>"                                 # 225 - pods at G0 - 6; never above 235 total with A5
    requests.cpu: "<0.8 x free allocatable - 8>"
    requests.memory: "<0.8 x free allocatable - 8Gi>"
---
apiVersion: v1
kind: Namespace
metadata:
  name: si-c14-cp
  labels: { streaminsight.io/bench: c14, pod-security.kubernetes.io/enforce: privileged }
---
apiVersion: v1
kind: ResourceQuota
metadata: { name: c14-ceiling, namespace: si-c14-cp, labels: { streaminsight.io/bench: c14 } }
spec:
  hard: { pods: "5100", requests.cpu: "8", requests.memory: 8Gi }   # kwok pods request 1m/1Mi; real pods here: kwok controller, kvsim, c14-hs
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: { name: si-c14-metrics-reader, labels: { streaminsight.io/bench: c14 } }
rules:
  - nonResourceURLs: ["/metrics"]
    verbs: ["get"]
```

Built in this cycle (the coder's version, `deploy/si-loadgen/platform/`, replaces the YAML above where they differ): `00-priorityclass.yaml`, `10-namespaces.yaml`, `20-quotas.yaml.tpl`
(envsubst: `POD_QUOTA`, `CPU_QUOTA`, `MEM_QUOTA` from G0), `30-rbac.yaml`. **Addition to A1 (not in the design):** ClusterRole `si-c14-guard-read` (pods and nodes get/list/watch,
cluster-wide, READ ONLY) bound to ServiceAccount `c14-guard`: the guard must see every pod of the node (restarts, OOM kills, evictions, Pending of real pods, the 225/235 ceiling), and
no namespaced Role can give that. **Round 3 adds one rule to the same ClusterRole:** `services/proxy` `get` for the Service `legacy-core` only (names `legacy-core` and `legacy-core:80`; [unverified: which spelling the apiserver authorises]),
the guard's read of legacy-core `GET /api/status` ("a stream goes from live to non-live") through the apiserver service proxy, so no network path into `streaminsight-ingest` is needed. The operator's ClusterRole is named `source-controller-si-c14` with bindings `source-controller-si-c14-bench` (the `si-c14-cp` binding is not
needed: both namespaces are served by the same ServiceAccount `c14-operator` of `si-c14-bench`). `si-c14-metrics-reader` also allows `/readyz` (the guard's apiserver health rule).

Plus the bench operator's ClusterRole/Binding (nodes get/list/watch; `metrics.k8s.io` pods list), identical in rules to
`source-controller-<ns>` from `deploy/source-controller/templates/rbac.yaml`, named `source-controller-si-c14-bench` / `-si-c14-cp`, and the
`si-c14-metrics-reader` binding for the collector ServiceAccount. All carry `streaminsight.io/bench=c14`; L3 deletes them.

## 5. `CLAUDE.md`

No edit proposed. (Optional, main session's choice: under "Workflow", one line "Scale benchmarks run only in `si-c14-*` namespaces under the
in-cluster guard; see docs/cycle14-scale-benchmark.md 2.")

## 5b. Deviations from the design that the plan text may need (cycle 14 implementation)

- Bench pod template: the design says "exactly three changes"; there are four (the fourth: labels `streaminsight.io/bench=c14` and `streaminsight.io/bench-role=workload`, needed by the
  label-scoped teardown). `tests/cycle14/test_charts.py` pins the diff.
- Env names of alarm-service 1.1.0 follow its existing prefix: `AL_DB_POOL_MAX`, `AL_DB_POOL_TIMEOUT_S`, `AL_HTTP_MAX_INFLIGHT` (the design wrote `AS_`); metrics-service keeps `MS_`.
- metrics-service role budget: 30 = api 3 x (6 + 1) + writer 3 x (1 + 1) + migrate Job 1 + the two CronJobs 1 each (the design's "Job 2" slack is used by the CronJobs). alarm-service: 27 <= 28.
  The proposed `connectionLimit` values of section 3 stand (28 and 30).
- Pacer CPU in Python: measured about 4 % of a core at 5 Mb/s, 8 % at 20 Mb/s and 17 % at 50 Mb/s (macOS, Python 3.15, includes startup), above the design's 1-5 %. The gate subtracts it
  (G3 `pacer_cpu_cores`), but it is node CPU the real network would not use: the admission rule does not count it (a compiled pacer is the follow-up if G3 shows the node CPU guard bites).

## 6. `.gitignore`

```
tests/cycle14/.local/
```
