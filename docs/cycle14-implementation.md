# Cycle 14: scale benchmark, implementation notes

| | |
|---|---|
| Status | **CODE WRITTEN AND UNIT TESTED LOCALLY. NOTHING BUILT, DEPLOYED OR RUN ON A CLUSTER.** Branch `cycle14-design`, 2026-11-09, coder (round 1 and round 2, section 6). |
| Design | `docs/cycle14-scale-benchmark.md`; proposed shared-file edits `docs/cycle14-shared-snippets.md` (updated by this note, still not applied) |
| Approvals | A1-A7 are NOT given. Every script that changes anything exits 3 before its first `kubectl`/`helm`/`ssh` call without `C14_APPROVED_<ID>=yes` (tested with a stub toolbox on PATH). |
| Open question defaults used | all recommended defaults of design section 17 (Q1-Q10) |

## 1. What was built

| Component | Version | Where | Summary |
|---|---|---|---|
| si-loadgen | 0.1.0 (new) | `services/si-loadgen/` | Test-only tooling, one image, sub-commands `pace`, `assets`, `mcast-tx`, `srt-gen`, `kvsim`, `synth`, `drive`, `guard`, `collect`, `nodeprobe`, `reap`, `nats-setup`, `pgcaps`. |
| probe-worker | 1.2.0 | `services/probe-worker/` | Gated `file://` loopback input (`src/probe_worker/testinput.py`), `Dockerfile.bench`, `prepare-context.sh --bench`. Default behaviour unchanged. |
| source-controller | 1.1.0 | `services/source-controller/` | `config.testInputs` (default false), `si_reconcile_e2e_seconds`, `si_watch_events_total{kind}`. The 1.0.5 Lease fix is kept. |
| alarm-service | 1.1.0 | `services/alarm-service/` | Hard PostgreSQL cap (`psycopg_pool`), 503 + `Retry-After: 1` on a full pool, in-flight limit, pool gauges. |
| metrics-service | 1.1.0 | `services/metrics-service/` | Same, including the writer's persistent applier session. |
| bench infrastructure chart | 0.1.0 | `deploy/si-loadgen/` (+ `platform/`, `bench-templates/`, `gen-bench-templates.py`) | Private NATS, bench operator, guard, reaper, node probe, collector, stage driver Jobs, generators, NetworkPolicies, RBAC. |
| charts | alarm 0.2.0, metrics 0.2.0, source-controller 0.2.0 | `deploy/alarm-service`, `deploy/metrics-service`, `deploy/source-controller` | Pool values and a render-time guard (worst case above `database.roleBudget` fails `helm template`); `testInputs: false`. |
| gates and tools | | `tests/cycle14/` | `gates.py` (G2-G13, pure), `figures.py`, 14 cluster scripts, `99-cleanup.sh`, tests. |

### 1.1 alarm-service and metrics-service 1.1.0 (hard caps)

- `PgStore(pool_max=N)`: one `psycopg_pool.ConnectionPool` per process, `min_size=1`, lazily opened, `max_idle` 120 s, `max_lifetime` 1800 s, `check_connection`, `application_name`
  `alarm-service-api|ingest` / `metrics-service-api|writer`. `pool_max=0` (the code default) keeps the 1.0.x behaviour: existing tests and tools are unchanged; the charts set the caps
  (alarm api 3, ingest 2; metrics api 3, writer 3).
- A request that cannot get a connection within `*_DB_POOL_TIMEOUT_S` (5 s) answers `503 {"error":"database busy; try again"}` with `Retry-After: 1`. It does NOT take the legacy
  DB-down fallback (busy is not down). More than `*_HTTP_MAX_INFLIGHT` (32) concurrent requests: 503 at once (health, readiness and `/metrics` exempt).
- metrics-service: the applier's persistent session comes from the pool (`store.connect()` / `store.release()`), so it counts against the cap; a reset closes the session before it goes
  back, so no temp table leaks to another borrower.
- Chart: `helm template` fails with "worst-case PostgreSQL connections N ... exceed database.roleBudget M" (alarm 28, metrics 30). `database.roleBudget` is also the proposed CNPG `connectionLimit`.
- Evidence (unit tests against a scratch PostgreSQL on loopback): 1,000 requests at 40 concurrency through the real `ThreadingHTTPServer`; the SERVER side (`pg_stat_activity` by
  `application_name`, sampled every 10 ms) never exceeds the cap (3); a pool of 1 held by a hog thread answers 503 + `Retry-After` in about 0.3 s and recovers; the in-flight limit rejects
  at once and keeps `/healthz` and `/metrics` open.

### 1.2 probe-worker 1.2.0 and source-controller 1.1.0 (gated test input)

- `file:///opt/si-loadgen/ts/<n>.ts?realtime=1&mbps=<n>` is accepted only with `PROBE_TEST_INPUTS=1` and the pacer binary present; otherwise `ConfigError` (field names only). The path must
  be under `/opt/si-loadgen/ts/`. The receiver child is handed `udp://127.0.0.1:<port>`; the KV state shows `test_pacer {pid, restarts, mbps, cpu_s}`.
- source-controller: `classify(spec, test_inputs=False)`: `file://` -> class `cni` only with `config.testInputs`; otherwise `ConfigValid=False`, reason `TestInputDisabled`
  (`Refused.reason`). `PodBuilder(test_inputs=...)` carries the flag. Only the bench chart sets it true.
- Bench pod template = production template + 4 pinned changes (`deploy/si-loadgen/gen-bench-templates.py`, asserted in `tests/cycle14/test_charts.py`).

### 1.3 si-loadgen

- **Pacer** (`pacer.py`, `ts.py`): parses the TS once into a patch table (CC byte of every payload packet, every PCR, every PES PTS/DTS), then rewrites only those fields per loop (loop j:
  CC + j x packets-per-PID, PCR and PTS/DTS + j x period, period = PCR span + one PCR interval, a multiple of 300 ticks). The next loop is prepared by a helper thread. Absolute-deadline
  scheduling, bursts of at most 8, `--mbps` checked against the file's real rate (mismatch > 10 % exits 3), `--verify`, `--self-test`. Verified: 20 loops with a synthetic stream have 0 CC errors,
  0 PCR jumps, 0 PTS regressions; the PCR advances by exactly one period per loop; a dropped packet is seen as a CC error by the `Verifier`; timestamps wrap cleanly at 2^33.
  Measured on the workstation: loop fill 52 ms per 10 s loop at 50 Mb/s; process CPU about 4 % / 8 % / 17 % of a core at 5 / 20 / 50 Mb/s (see deviations).
- **Safety in code**: `BenchGuardKube` refuses every mutation outside `si-c14-bench`/`si-c14-cp` or on an unlabelled object; the schema drop is an allow-list; `mcast.validate` refuses any
  interface but `si-bench0`, any group outside 239.255.14.0/24, TTL != 0, and a hardware-backed `si-bench0`; `synth`/`natssetup` refuse the shared NATS.
- **Guard** (`thresholds.py`, `guard.py`): the section 7 table as data (21 rules), HOLD/ABORT with sustain times, 2 HOLDs per stage then ABORT, resume after 120 s clear, sticky ABORT,
  baseline check; real-pod incidents, real-source checks, apiserver histogram p99 from two `/metrics` scrapes. `run()` is the in-cluster loop (not testable locally).
- **Driver** (`drive.py`): ceiling 225/235, headroom H, the cycle 13 request model, the admission rule, step lists, hold times, the HOLD-pauses-the-clock / ABORT -> L1 / deadline (plan + 50 %)
  state machine over an injected environment (all unit tested on a fake clock). `ClusterEnv` creates LiveSources / sleep pods through `BenchGuardKube` at 10/s.
- **Teardown** (`teardown.py`): L1 (operator to 0, workload deployments to 0, workload pods deleted before CRs, guard state), L2 (refuses until results are flushed), verification; idempotent.
- **Reaper** (`reap.py`): decision table (stale heartbeat, deadline, aborted-but-pods-remain) and L1.
- **kvsim, synth, nodeprobe, collector, pgcaps**: message shapes and `set_active` semantics identical to probe-worker's `Control`; node/cgroup parsers; JSONL writer and `summarize`; the G10 load driver.

### 1.4 `tests/cycle14/`

`gates.py` implements G2-G13 as pure functions (a missing figure is a FAIL "not measured", never a pass); `figures.py` extracts G2, G3, G5, G6 figures from the collector JSONL;
G7, G8, G9, G11, G12 figure extraction was added in round 2 (section 6). Scripts: `00-g0-preconditions.sh` (read-only), `03-node-prep.sh` (A2), `05-setup.sh` (A1), `10-g1-safety.sh`, `20-p-overhead.sh`,
`30-d-density.sh`, `35-m-multicast.sh` (A1+A2), `40-c2-pilot.sh` and `41-c-controlplane.sh` (A1+A4), `45-s-srt.sh`, `50-r-rollout.sh`, `60-t-telemetry.sh` (A1+A6), `70-g10-pg-caps.sh` (A1+A6),
`90-final.sh`, `99-cleanup.sh` (dry run by default; L1/L2; L3 only with `--level 3`, `C14_MAIN_SESSION=yes` and A1/A2/A4), `run-all.sh` (starts ONE in-cluster driver Job and returns).
All objects carry `streaminsight.io/bench=c14`. The kubeconfig is only passed by path.

## 2. Test results (all local; no cluster, no image build, production not contacted)

Environment: Python 3.15.2 venv (the image runs 3.12), psycopg 3.3.8, psycopg_pool 3.3.3, scratch PostgreSQL 17 on 127.0.0.1 (`fsync=off`), helm.

| Suite | Result |
|---|---|
| alarm-service (`services/alarm-service/tests`, 91 tests incl. 6 new in `test_pool.py`) | 90 pass; **1 failure `test_events_outbox.EnvelopeSchemas.test_raised_and_sync_samples_are_valid` is pre-existing** (the same failure with the unmodified 1.0.0 tree: the test fixture's producer `probe@test` does not match the schema pattern `^(legacy-bridge\|probe-worker)@`; untouched by this cycle) |
| metrics-service (83 tests incl. 6 new) | all pass |
| probe-worker (148 tests incl. the new `test_testinput.py`) | all pass |
| source-controller (172 tests incl. 9 new in `test_cycle14.py`) | all pass |
| si-loadgen (81 tests) | all pass |
| `tests/cycle14` (gates, figures, charts, scripts: 32 tests) | all pass |
| `helm lint` / `helm template` | si-loadgen (default and with every generator on), alarm-service, metrics-service, source-controller: render; 63 objects, all labelled |

Run them with (macOS): `PYTHONPATH=<baseline streamscope src>:services/<svc>/src AL_TEST_DB_URL=postgresql://postgres@127.0.0.1:<port>/postgres python -m unittest discover -s services/<svc>/tests -t services/<svc>`
(metrics-service: `MS_TEST_DB_URL`); `PYTHONPATH=services/si-loadgen/src python -m unittest discover -s tests -t .` in `services/si-loadgen`; `python -m unittest tests.cycle14.test_gates tests.cycle14.test_figures tests.cycle14.test_charts`
(needs `pyyaml`, `helm`). The baseline source comes from `git archive 1eab3b9 src`.

## 3. Deviations from the design

1. **Env names**: alarm-service uses its existing `AL_` prefix (`AL_DB_POOL_MAX`, `AL_DB_POOL_TIMEOUT_S`, `AL_HTTP_MAX_INFLIGHT`); the design wrote `AS_`.
2. **One pool per process, not two** (design 11.2 asks for separate request and background pools). An API burst cannot starve alarm ingest (a separate Deployment with its own pool of 2); in
   the API pod the outbox publisher shares the 3 connections with request threads (it retries every 2 s). In metrics-service the 3 writer connections are the applier (permanent) plus
   anti-entropy and partition maintenance. Splitting the API pool would cost request concurrency for no cap benefit.
3. **metrics role budget** counts the migrate Job as 1 and the two CronJobs as 1 each (total exactly 30 with the design's numbers); alarm 27 of 28.
4. **`-bench` image** is a separate `Dockerfile.bench` (`FROM` the production image, built after it) instead of a Dockerfile stage: the production Dockerfile is not touched, and Kaniko's
   default target cannot build the test image by accident.
5. **Bench template has four changes**, not three (labels for the label-scoped teardown).
6. **ClusterRole `si-c14-guard-read`** (cluster-wide read-only pods and nodes) is an addition to A1; see snippets.
7. **Pacer CPU** is higher than the design assumed (Python, 8 % of a core at 20 Mb/s). G3 subtracts it (`pacer_cpu_cores` from the KV `test_pacer.cpu_s`); it is real node CPU the network would
   not use. If G3 shows the node-CPU guard bites because of it, replace the pacer with a compiled one (open item).
8. **`PROBE_TEST_PACER` path check** requires `/opt/si-loadgen/ts/` for the asset (no arbitrary file reads even with the gate on).
9. **Telemetry in the KV watch**: the collector listens to `$KV.SOURCE_STATE_SHADOW.>` on the bench NATS (core subscription) for per-probe drops, CC errors and receiver lag instead of
   consuming TELEMETRY (cheaper, one value per source per interval).
10. **kvsim watches pods with a streaming watch** through the stdlib client (design said "watches pods"); relist after any watch failure.

## 4. Versions to deploy (when approved; nothing is built yet)

| Image | Tag | Used by |
|---|---|---|
| si-loadgen | 0.1.0-`<sha7>` | bench chart (guard, reaper, driver, collector, nodeprobe, generators, kvsim, synth) |
| probe-worker | 1.2.0-`<sha7>` (production) and 1.2.0-`<sha7>`-bench (`prepare-context.sh --bench`, after the production image) | bench operator default probe image: the **-bench** tag. The real probe release is NOT upgraded by this cycle |
| source-controller | 1.1.0-`<sha7>` | bench operator only (`testInputs: true`); the real release stays 1.0.5 (or 1.1.0 with `testInputs: false` at the next normal rollout) |
| alarm-service | 1.1.0-`<sha7>` | scratch release in G10, then the real release under A7 |
| metrics-service | 1.1.0-`<sha7>` | scratch release in G10 and stage T, then the real release under A7 |

Chart versions: alarm-service 0.2.0 (appVersion 1.1.0), metrics-service 0.2.0 (1.1.0), source-controller 0.2.0 (1.1.0), si-loadgen 0.1.0. No schema change in alarm/metrics (rollback = `helm rollback`).

## 5. Open items (not built or not verified)

1. **Nothing ran on a cluster**: guard `run()`, `ClusterEnv`, `nodeprobe.run`, `collect.run`, `kvsim.run`, `mcast.run`, `srtgen.run`, the chart's pods and the NetworkPolicies are untested against a real
   API server, NATS and kernel (marked `# pragma: no cover`). The first stage (G1) is where they get exercised: run it with zero load first.
2. **Built in round 2 (section 6)**: C3, C4, stage M runs 1-7, the ProbeRollout object and driver for R, the G7/G8/G9/G11/G12 figures, the kwok manifests (hand-written, unverified), the scratch health-service values.
3. `figures.py` G2 uses the pods' own RSS term 0 (it subtracts nothing): add the per-pod RSS from the cgroup samples when the first real data shows the shape.
4. The assets use ffmpeg `-muxrate` CBR; the build checks the rate within 3 % but real files have not been produced (no ffmpeg run here). If `TsLoop.parse` rejects a real file (PCR spacing,
   PCR on a PID other than video), the image build fails, which is the intended place to find out.
5. `nodeprobe` assumes the k3s server process is named `k3s-server` or `k3s` in `/proc/<pid>/comm`.
6. The `a5` window (235 pods) is a values flag of the guard and the plan; it must be turned off again by the script that closes the window.
7. Local Python is 3.15, the image 3.12: re-run the unit tests inside the images (the Dockerfiles copy `tests/`).
8. `docs/cycle14-shared-snippets.md` still has to be applied by the main session (ClusterRole addition, `connectionLimit`, plan text, `.gitignore`).

## 6. Round 2 (what round 1 left out)

Built after the round 1 notes above; same file scope, still nothing built, deployed or run on a cluster.

| Item | What | Where |
|---|---|---|
| C3 | Stage `C3` of the in-cluster driver: ProbeRollout `default` (bench label) at the probe image, 1,000 CRs on fake nodes, settle, patch `spec.image`, wait for `Complete` (`updated == total`), hold 1 min, roll back, wait again; timeout 45 min of run time per direction (G7 limit 30 min + 50 %); a guard HOLD pauses the clock, ABORT runs L1. Script `42-c3-rollout.sh` (A1 + A4); `41` routes `C3` to it. | `drive.py` (`proberollout`, `rollout_action`, `run_stage(hold_action=)`), `cli.py`, `42-c3-rollout.sh` |
| C4 | Stage `C4`: step 2,000 (CRs) and 5,000 (+ 3,000 bare kwok pods at 20/s, `bare_pod`); per step 5 min settle with the scratch `c14-hs` at 0 replicas (k3s CPU baseline), then `hs_action` scales it to 3 for 20 min and back to 0. Script `43-c4-health-poll.sh` (A1 + A4 + A6) renders the production health-service chart with `deploy/si-loadgen/scratch/hs-values.yaml`, labels every object with `scratch/label.py`, applies the migrate Job first, the Deployment at 0 replicas. The DB Secret is named by `C14_HS_DB_SECRET` and never read (as for stage T). | `drive.py` (`hs_action`, `ClusterEnv(cr_cap=...)`), `deploy/si-loadgen/scratch/`, `43-c4-health-poll.sh`, `natssetup.py` (3 scratch KV buckets) |
| M 1-7 | `35-m-multicast.sh` runs step 0 with a real probe (CR `c14-m0-001`, `probe_running` from the collector), then the 7 runs: 50 / 100 / min(235, H) sockets on one port with INADDR_ANY then group bind, then 100 distinct ports. Per run: sender (`groups 1-N`), 2 min sender-only softirq baseline, CRs and hostNetwork probe pods rendered by `tests/cycle14/mrun.py` (the cycle 12 fixture renderer over the BENCH pod template, pinned by hostname, `interface: si-bench0`, `bindGroupAddress`), 2 min settle + 10 min hold, pods then CRs deleted. Operator at 0; every wait re-reads the guard. nodeprobe gained `softirq_cores` (whole-node softirq time in cores). | `mrun.py`, `35-m-multicast.sh`, `nodeprobe.py` |
| R | Stage `R` of the driver (real pods, min(100, H), 20 Mb/s) replaces the kubectl patches of round 1: same `rollout_action`, plus per-pod maximum `restartCount` (event `restarts`, so replaced pods still count). `50-r-rollout.sh` needs `C14_ROLLOUT_IMAGE` and creates the bench ProbeRollout itself (no manual object). | `drive.py`, `50-r-rollout.sh` |
| kwok | `deploy/si-loadgen/kwok/`: Stage CRD, RBAC (no secrets), controller Deployment (`registry.k8s.io/kwok/kwok:v0.8.0`, only annotated fake nodes, bench-role infra), Stage `node-initialize`, `node-heartbeat`, `pod-ready`, `pod-delete`, and `node.yaml.tpl` (`ensure_fake_nodes N` applies c14-kwok-0..N-1). **Hand-written from the kwok docs and marked UNVERIFIED in every file**: nothing was fetched. `40-c2-pilot.sh` applies the CRD first, waits for `Established`, then the rest. | `deploy/si-loadgen/kwok/`, `common.sh`, `40-c2-pilot.sh` |
| Scratch health-service | `scratch/hs-values.yaml` (scratch guard of the chart passes; 0 replicas; own schema `hs14scratch`, bench NATS buckets `*_C14`, subjects `si.v1.health.c14.*`, no route/PDB/HPA/NetworkPolicy), `scratch/label.py` (stdlib+PyYAML filter: bench label, `bench-role: workload`, `c14-pg: rw`, `priorityClassName: si-bench`; refuses foreign namespaces and cluster-scoped kinds except the health-service node reader). Helm 4 post-renderers are plugins, hence render-label-apply instead of `helm install`. | `deploy/si-loadgen/scratch/` |
| Figures | `figures.py` now extracts **G4** (runs: whole-node softirq cores net of each run's own baseline per 50 sockets, any vs group, drops of the run's own sources, pps), **G7** (C3 and R from driver events, `gaps` rows, operator gauges), **G8** (writer lag from the scraped histogram, rows, bytes per message and KV puts/s from `/jsz`), **G9** (per C4 step: LIST p99 and mean bytes from the apiserver scrapes, k3s CPU delta, c14-hs memory and CPU from cgroup samples), **G11** (bytes per source-hour against plan 6.4: 300 B per `samples_1s` row, 1.25 KB/s NATS), **G12** (aborts caused by real-source rules from the guard decision rows; the rest merged from `90-final.sh`). Anything not computable is omitted so the gate reports "not measured". Nothing exits 2 any more. | `figures.py`, `gates.py` (G9 verdict needs all three figures) |
| Collector / guard | `GapTracker` (closed gaps between telemetry messages per source, `silent_now` reported apart), subscription to `si.v1.telemetry.sample.>` on the bench NATS and to `c14.guard.decision` (the guard publishes decision changes); KV values keep the probe `id`; scrapes add `apiserver_response_sizes_sum/_count`; `/jsz?accounts=true&streams=true`; optional Service `c14-ms-writer` (`scratchMetricsWriter.enabled`) so the scratch writer's `/metrics` can be scraped. | `collect.py`, `guard.py`, `deploy/si-loadgen/templates/` |
| source-controller 1.1.0 | New gauges `si_rollout_in_flight`, `si_rollout_in_flight_peak` (RolloutGate.peak) and `si_rollout_sources`, set in the 15 s census: G7's "never more than 5 % mid-replacement" is read from the operator, not a pod poll. No behaviour change; 1.1.0 is not built yet, so no version bump. | `rollout.py`, `reconciler.py`, `tests/test_cycle14.py` |
| Scripts | `60-t` computes the T window, `rows_stored` and `samples_1s` size from INSIDE the scratch writer pod (its own DB role, nothing printed), the synth's sent count, then G8 and G11; `00-g0` records non-bench restarts/OOMs/evictions and shared NATS bytes; `90-final` compares them (G12 merge) and counts `c14` ids in the real metrics/alarm tables and notifier deliveries mentioning c14; `99-cleanup` also removes ProbeRollouts, Roles, RoleBindings, ServiceAccounts, and the kwok and c14-hs ClusterRoles at L3; `run_stage` deletes the previous Job of the same stage first. | `tests/cycle14/*.sh` |
| alarm-service | The pre-existing failure was a fixture problem: `tests/helpers.py` produced `probe@test`, the schema (and the probe) say `probe-worker@`. Fixture changed to `probe-worker@test`; production code and schemas untouched. 91 of 91 pass. | `services/alarm-service/tests/helpers.py` |

### 6.1 Test results (all local)

Same environment as section 2 (Python 3.15.2 venv, scratch PostgreSQL 17 on loopback, helm 4.3.1).

| Suite | Result |
|---|---|
| alarm-service | 91 pass (the pre-existing failure is fixed) |
| metrics-service | 83 pass |
| probe-worker | 148 pass |
| source-controller | 174 pass (2 new gauge tests) |
| si-loadgen | 99 pass (`tests/test_round2.py`: rollout action incl. stale `Complete`, tiny rollout, timeout, HOLD pauses the clock, ABORT; ProbeRollout and bare pod objects; ClusterEnv C4 bare pods, ensure_rollout, scale_hs, restart maxima; gap tracker; softirq cores) |
| `tests/cycle14` | 67 pass (G4/G7/G8/G9/G11/G12 figure extraction on synthetic JSONL feeding the real gates; mrun plan/CRs/pods; kwok manifest tests; `label.py` safety; scratch health-service values pass the chart's scratch guard and are refused with production names; the two new scripts and step 35 refuse without their approvals) |

### 6.2 Deviations (round 2)

1. **kwok manifests are not vendored upstream files** (no fetch, per the brief): hand-written, `UNVERIFIED`, same names and arguments as the kwok in-cluster docs. The tester diffs them with the v0.8.0 release before the first apply and keeps upstream where they differ (the Stage selector syntax and template functions are the likely differences).
2. **`helm install` is not used for c14-hs**: render, label, apply (see above). `helm status c14-hs` therefore shows nothing; teardown is by label.
3. **C3 is not make-before-break verified against a real operator**: it relies on kvsim answering `set_active`; the first pilot-sized run of C3 (a smaller `steps` override in the plan, e.g. `[100]`) is the place to find out.
4. **Mid-replacement peak is since operator start**: `si_rollout_in_flight_peak` is a process-lifetime maximum; the figure reads the last scrape after the window, so C3 and R must run on a freshly started operator (`prep_cp` / `prep_bench` restart it through the helm upgrade; R after C3 in the same namespace needs the operator restarted once).
5. **Stage M sender is one process for all groups** (design: one process per 50): `mcast-tx` fans one pacer out to N sockets; for 235 groups its Python cost shows up in the softirq-free baseline (the per-run sender-only baseline subtracts it).
6. **Pacer** unchanged: a compiled pacer was not attempted (needs a C toolchain in the image and a new verification of the loop-point continuity); the 8 % of a core at 20 Mb/s stays documented and G3 subtracts it (deviation 7 of section 3).
7. **G12 `real_kv_unexplained_gaps` and the notifier rows** have no script: the first needs the 13 real sources' KV history compared with legacy-core's reconnects, the second assumes the notification database is called `notify` (`C14_NOTIFY_DB`). Missing keys read "not measured".

### 6.3 Still not built or not verified

- Nothing ran on a cluster (round 1 list, item 1, still applies, now also to `rollout_action`, `hs_action`, `ClusterEnv` bare pods, `mrun` pods and the scripts' kubectl/helm calls).
- kwok manifests: unverified (deviation 1). The `registry.k8s.io` image pull is the tester's first download (name, tag, no digest yet).
- G12: `real_kv_unexplained_gaps` and the notifier row query (deviation 7). G8 `rows_expected` uses the synthesizer's own sent count; two messages of one source inside the same second would be one row (`ON CONFLICT DO NOTHING`), which the gate would report as a lost row: look at the writer's `rows_noop_total` before calling it a loss.
- `figures.py` G2 still subtracts no per-pod RSS (round 1 item 3).
- Scripts not run: `42`, `43`, new `35`, `50`, `60` bodies, `90-final` G12 merge; only their refusal path and `bash -n` are tested.
- The reconcile of 1,000 CRs through `ClusterEnv.set_population` at 10/s takes about 100 s per direction of population change; the 45 min rollout timeout is independent of it.


## 7. Round 3 (defects of the code tester, D1-D11)

Same file scope, still nothing built, deployed or run on a cluster; no approval gate changed. Tests: alarm-service 93 (2 new), metrics-service 85 (2 new), probe-worker 148, source-controller 174,
si-loadgen 123 (24 new), `tests/cycle14` 90 (the three `expectedFailure` tests of the tester are real tests now; `test_round3.py` is new); `helm lint` / `helm template` of si-loadgen (default and with every generator on),
alarm-service, metrics-service, source-controller render.

| # | Fixed | How | Test |
|---|---|---|---|
| D1 | yes | `Rule.inclusive` (pods only): HOLD at >= 222, ABORT at >= 228; A5 window HOLD >= 232, ABORT >= 236 (ceiling 235) | `test_thresholds.test_pod_thresholds_are_inclusive`, `test_tester_review.D1` |
| D2 | yes | **Producers** in `guard.run()`: `pg_backends` = `cnpg_backends_total` summed from the CURRENT primary's `:9187/metrics` (primary found from the pod list by `cnpg.io/instanceRole=primary`, no credentials; the guard pod now carries `c14-pg: ro`), or a read-only `pg_stat_activity` count when `C14_PG_URL` is set; `bench_nats_pct` = bench NATS `/jsz` store / `C14_NATS_STORE_BYTES` (chart: `nats.jetstreamSize`); `udp_errors_over_baseline` = `UdpErrorMonitor`: (RcvbufErrors + InErrors) - the bench's own sockets' drops (new nodeprobe `udp_bench_drops_total`, from `/proc/net/udp` by 239.255.14.0/24 and the reserved ports `nodeprobe.benchUdpPorts` 5000-5300, per socket inode, cumulative), over 60 s, minus the G0 60 s window (`guard.udpBaselinePer60s`, or the worst 60 s window of the guard's first 5 min). **Fail closed:** `Rule.critical` (node CPU, softirq, MemAvailable, root fs, pods, real pod incidents, real sources, UDP, PG, shared NATS, bench NATS, API errors, /readyz, nodeprobe age) HOLDs once unmeasured for 30 s (`unmeasured_grace_s`), with the reason "not measured ... (critical: fail closed)"; PSI, API p99, k3s CPU and kine stay warnings (legitimately absent at times). nodeprobe now runs with `hostNetwork` (the host's `/proc/net/snmp`, before it read the pod's) | `test_guard.Producers`, `test_thresholds` (fail-closed, flicker, non-critical), `test_nodeprobe.UdpSockets`, `test_tester_review.D2` |
| D3 | yes | `nodeprobe_age(now, last_at, started_at)`: counted from the guard start until the first sample (HOLD 20 s, ABORT 60 s) | `test_guard.Producers.test_nodeprobe_age...`, `test_tester_review.D3` |
| D4 | yes | `PgStore.ready()` in both services: the pod is ready when the database answers, or when every connection of the capped pool is lent out (own `borrowed` counter; a pool that is not at its cap and times out means the DB does not answer: 503). It never waits more than 1 s and never counts a PoolTimeout. `/readyz` of both APIs and of the ingest/writer health servers use it | `test_pool.Readiness` (alarm and metrics: 200 within 1 s while the pool is fully borrowed, 0 timeouts counted; 503 when the DB is down) |
| D5 | yes | `scratch_release` (common.sh): render, `scratch/label.py` (bench label, bench-role workload, `c14-pg: rw`, `priorityClassName: si-bench`, explicit namespace), migrate Job first, then the rest, for G10 (alarm, metrics) and stage T; no `helm install`, no after-the-fact pod labels. L1 (Teardown and `99-cleanup.sh`) now also deletes workload CronJobs; the reaper Role may delete cronjobs. The G10 alarm ingest is pointed at the BENCH NATS (the round 2 command left the chart default = the shared NATS) | `test_round3.ScratchReleasesAreBenchLabelledEndToEnd`, `test_teardown` (CronJob) |
| D6 | yes, still UNVERIFIED | kwok manifests aligned by hand with the tester's upstream v0.8.0 copies (never applied): the CRD and the Stage names/templates are the upstream text with bench labels only (`node-heartbeat-with-lease`, `node-initialize`, `pod-complete`, `pod-delete`, `pod-ready`); the controller takes a ConfigMap `kwok` + `--config` like upstream; ClusterRole: `nodes` get/list/watch, `nodes/status` and `pods/status` patch/update, pods, events, leases as upstream, kwok CRD rules only `stages` get/list/watch (+ `stages/status`), no FlowSchema (upstream exempts the controller from API priority and fairness: not adopted). Deliberate differences are listed in the file headers (names, namespace, `enableCRDs: [Stage]`, fake pod CIDR 10.0.0.1/16, securityContext). A human still diffs before the first apply | `test_charts.Kwok` (upstream verbs, no wildcard, no secrets) |
| D7 | yes | nodeprobe mounts only `/sys/fs/cgroup` and the k3s datastore directory (read-only); `C14_ROOTFS=/host/db` (statvfs of the datastore mount: the root filesystem on this node, `00-g0` records its free space); `/proc` through hostPID; `SYS_PTRACE` dropped (nothing it reads needs it: `/proc/stat`, `meminfo`, `pressure`, `net/*`, `<pid>/stat` and `statm` are world readable; `smaps_rollup` was never read) | `test_round3.NodeProbeManifest` |
| D8 | yes | `RealSourceWatcher` (drops baselined per source at first sight, delta only; legacy-core `/api/status` read through the apiserver service proxy every 10 s: a stream that was `running` and is not counts; ClusterRole `si-c14-guard-read` gets `services/proxy get` for `legacy-core` only); `Rule.max_episodes=2` on real sources: the second separate episode in a stage is an ABORT at once; `RealPodWatcher` ignores Evicted pods already present at G0; the guard calls `Guard.stage_start()` on the driver's `stage.start` (it was never called: the HOLD budget never reset); `GuardLoop` sets `l1_done` only after L1 returned, retries every tick and publishes `l1_error` | `test_guard.RealSources`, `StageBudget`, `L1Retry`, `test_thresholds` (episodes) |
| D9 | yes | `70-g10-pg-caps.sh` applies both scratch releases, runs `si_loadgen pgcaps` inside the collector pod for each (URL, paths, app name, cap from the script; PG access = `C14_PG_URL` from the Secret named by `C14_PG_MONITOR_SECRET` through `collector.pgMonitorSecret`, a pg_monitor role, forced read-only), composes `g10-merge.json` (releases, `server_total_peak` now measured by pgcaps, window) and `figures.py G10` adds the writer lag p99 over the window from the collector's scrapes; stale note removed | `test_round3.G10Script` (figures through the real gate) |
| D10 | yes | `99-cleanup.sh` L2 `--execute` refuses (exit 3) BEFORE deleting anything when scratch schemas exist (or the primary cannot be read) and A6 is not approved; the primary is resolved from the pod label (`pg_primary` in common.sh) in 99, 90 and 00-g0; every query of `90-final.sh` goes through `pg_ro` (read-only session `default_transaction_read_only=on`, 10 s statement timeout; the in-pod superuser over the local socket is the instance manager's own path, no Secret is read; this is noted in common.sh); `00-g0` also checks that no UDP socket on the node uses ports 5000-5300 | `test_round3.CleanupAndFinal` |
| D11 | yes | the quota counts every pod of `si-c14-bench`: `05-setup.sh` sets `POD_Q = H + 6` (+10 with A5), `drive.admit` checks `step_pods + 6 <= quota_pods`; `refuse_shared` refuses the shared NATS by name, by any non-loopback IP literal (unless in `C14_BENCH_NATS_IPS`), by `C14_SHARED_NATS_IPS`, and by resolving to the same address as `nats.streaminsight-data.svc` | `test_drive.test_quota_counts_the_infrastructure_pods_too`, `test_synth_kvsim.test_shared_nats_is_refused_by_ip_too`, `test_round3.QuotaAndAdmission` |

### 7.1 Left open or changed in meaning

- **UDP exclusion of bench sockets is by address and port** (239.255.14.0/24, ports 5000-5300), not by socket-to-pod inode (that needs SYS_PTRACE, which D7 removes). A real socket on a reserved port would hide its drops from this one rule (the real receivers' own `socket_drops` rule is independent); `00-g0` checks the ports are free.
- **The UDP baseline is learned** from the guard's first 5 minutes when `guard.udpBaselinePer60s` is empty; the guard must therefore be running on a quiet node at G0 (S0). While learning the metric is 0 (measured).
- **Fail closed starts after 30 s**: a guard that is started without `C14_SHARED_NATS_URL` HOLDs on `real_sources_bad` (and `shared_nats_*`) 30 s after start by design.
- `nfs_mounts` in the node sample still reads the pod's own mount namespace (informational, no gate uses it).
- `services/proxy` and the `resourceNames` spelling in `si-c14-guard-read` are unverified against the real apiserver (first G1).
- kwok: the file headers say UNVERIFIED; the apply is still blocked on a human diff against the real release.
