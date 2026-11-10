# Cycle 14: scale benchmark, implementation notes

| | |
|---|---|
| Status | **CODE WRITTEN AND UNIT TESTED LOCALLY. NOTHING BUILT, DEPLOYED OR RUN ON A CLUSTER.** Branch `cycle14-design`, 2026-11-09, coder. |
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
G7, G8, G9, G11 figure extraction exits 2 (see open items). Scripts: `00-g0-preconditions.sh` (read-only), `03-node-prep.sh` (A2), `05-setup.sh` (A1), `10-g1-safety.sh`, `20-p-overhead.sh`,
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
2. **Not built**: stage **C3** (rollout of 1,000 fake sources) and **C4** (scratch `c14-hs`, 3,000 bare kwok pods, G9); **stage M runs 1-7** (the cycle 12 fixture renderer wiring; only the step 0
   proof is scripted); the **ProbeRollout default** object of stage R must be created by the tester from the probe image; **G7, G8, G9, G11 figure extraction** (`figures.py` exits 2) and **G12** figures;
   the **kwok manifests** (`deploy/si-loadgen/kwok/`, v0.8.0, vendored by the tester: `40-c2-pilot.sh` refuses without them); the scratch health-service release.
3. `figures.py` G2 uses the pods' own RSS term 0 (it subtracts nothing): add the per-pod RSS from the cgroup samples when the first real data shows the shape.
4. The assets use ffmpeg `-muxrate` CBR; the build checks the rate within 3 % but real files have not been produced (no ffmpeg run here). If `TsLoop.parse` rejects a real file (PCR spacing,
   PCR on a PID other than video), the image build fails, which is the intended place to find out.
5. `nodeprobe` assumes the k3s server process is named `k3s-server` or `k3s` in `/proc/<pid>/comm`.
6. The `a5` window (235 pods) is a values flag of the guard and the plan; it must be turned off again by the script that closes the window.
7. Local Python is 3.15, the image 3.12: re-run the unit tests inside the images (the Dockerfiles copy `tests/`).
8. `docs/cycle14-shared-snippets.md` still has to be applied by the main session (ClusterRole addition, `connectionLimit`, plan text, `.gitignore`).
