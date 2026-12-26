# Changelog

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. No functional change.

## 0.1.13
- `pgcaps` burst: the service name is resolved ONCE (`resolve_once`, requests go to the IP with the original Host header) instead of 1,000 cluster-DNS lookups
  inside the timed section (ndots:5 search list, A + AAAA, conntrack races: 1-5 s on a busy node and part of "max_503_s"); every request is timed as connect / first byte / total
  (`fire_detail`; `fire` keeps its signature) and reads the server's `X-SI-Handler-Ms` / `X-SI-Accept-Delay-Ms` (metrics-service and alarm-service >= 1.1.2). The output gains
  `worst_503` (connect, ttfb, total, handler time, `outside_handler_s`) and `status_counts`. `max_503_s` is still the total of the slowest 503 and the gate is unchanged.

## 0.1.12
- `pgcaps`: the "connections fall back to min_size" check no longer takes ONE sample after a fixed wait. It polls the per-application connection counts every 5 s until
  they are at or under `min_size x pods`, for at most `idle_wait_s` (150 s), and reports `idle_seconds_to_min` (None = never got there). Pass criterion unchanged
  (`idle_returns_to_min`). Why: psycopg_pool closes ONE idle connection per `max_idle` tick and none on a tick during which every connection was in use, so 3 -> 1 takes
  2-3 ticks (measured 2.7 x max_idle); with max_idle 120 s that is about 5 min and the single sample at 150 s was bound to fail. The services were fixed (max_idle 30 s, metrics-service /
  alarm-service 1.1.1); this only makes a slow pool distinguishable from one that never shrinks.

## 0.1.11
- kvsim: the pod list/watch selector was `streaminsight.io/managed-by=source-controller`, a label the operator never sets (it sets `app.kubernetes.io/managed-by`), so kvsim simulated no pod, no replacement ever reported `running` in the KV, and every C3 rollout stalled at 0/1000 (replace_timeout). Selector fixed. The watch loop now logs `kvsim.watch_listed` (pod count) and `kvsim.watch_error` instead of swallowing exceptions silently.
- tests/cycle14 `00-g0-preconditions.sh` and `40-c2-pilot.sh`: same wrong label made the "real probe pods" restart/running checks count zero pods (vacuous); fixed to `app.kubernetes.io/managed-by`. Test fixture in `test_teardown.py` updated.

## 0.1.10
- Guard: every pod counted in `real_pod_incidents` is now named in the guard log (`guard.real_pod_incident`, "namespace/name (restart a -> b | Evicted | Pending n s)"), so an abort with reason `real_pod_incident` can be traced to a pod. Behaviour of the count is unchanged.

## 0.1.9
- Guard: new option `guard.ignoreNamespaces` (env `C14_GUARD_IGNORE_NAMESPACES`, comma separated) whose pods are left out of the real-pod incident count (restarts, evictions, long Pending). Added for the user-approved exclusion of namespace `vdcm-monitor` (another team's app, redeployed during the run, which aborted two guard runs on 2026-11-14). Empty by default; every other non-bench namespace still counts. The active list is printed at guard start (`guard.ignore_namespaces`).

## 0.1.8
- Synth (stage T): the JetStream Nats-Msg-Id was `probe/synth/<boot>/s/<seq>` for every source, so with 2,000 sources sharing one boot and sequence the TELEMETRY stream's duplicate suppression discarded every message but the first source's each tick (the writer stored 2,100 rows for one source instead of 4.2 million). The id is now `probe/<source>/<boot>/s/<seq>` as in the real probe-worker (`store.py`). Also fixes kvsim publications, which use the same function.

## 0.1.2
- Admission memory margin stays 8 GiB (`drive.MEM_MARGIN`). A 2 GiB relaxation was made on 2026-11-11 and reverted the same day: the "48.5 of 61 GiB requested" that justified it was a G0 bug (completed Job pods and bench pods were counted; the real figure is ~22 GiB), fixed in `00-g0`.
- Driver events now reach the bench NATS: the driver published nothing to `c14.driver.event` (no NATS URL, no publisher), so the collector had no stage windows (every gate figure "not measured") and the guard never reset its per-stage HOLD budgets. New `events.py` (`EventPublisher`: stdout line plus NATS publish, a NATS failure only counts a loss), chart env `C14_NATS_URL` on the driver Job.
- Collector: the apiserver scrape is reduced to the series the figures read (mutating-verb and LIST histograms summed over every label the figures do not use, pods LIST sizes, 429/5xx counts): ~100 KB per scrape instead of 1.15 MB. The full scrape was ~1 MB every 15 s, 98 % of a 1 GB results file in 70 min that `fetch_results` could not copy.

## 0.1.1
- Guard: the shared-NATS reading used `/jsz` fields `store` / `reserved_store`, which the deployed nats-server does not report (`storage` / `reserved_storage`), so `shared_nats_growth_mib` and `shared_nats_reserved_mib` were always 0 and the 20 / 50 MiB HOLD / ABORT rule could never fire. It now reads both spellings (found in the cluster run, G1).

## 0.1.0
- Round 3 (still 0.1.0, nothing built; code-tester defects D1-D11): guard rules `pg_backends`, `bench_nats_pct`, `udp_errors_over_baseline` now have producers (CNPG primary `:9187` or `C14_PG_URL`; bench NATS `/jsz`; nodeprobe UDP counters minus the bench's own sockets, over the G0 window), CRITICAL metrics unmeasured for 30 s are a HOLD (fail closed), `nodeprobe_age_s` counts from the guard start, pod thresholds inclusive (>= 222 / >= 228, A5 >= 232 / >= 236), legacy-core `/api/status` live -> non-live rule, two real-source episodes in one stage = ABORT, `socket_drops` and Evicted baselined, `stage.start` resets the per-stage budgets, `l1_done` only after L1 succeeded (retried), L1 also deletes workload CronJobs, `refuse_shared` catches IP literals and aliases, `admit` counts the 6 infra pods against the quota, `pgcaps` samples the server total and is read-only; nodeprobe: hostNetwork, no SYS_PTRACE, no host-root mount, per-socket UDP drops.
- Round 2 (still 0.1.0, nothing built): driver stages `C3` (ProbeRollout rollout + rollback of 1,000 fake sources), `C4` (2,000 CRs + 3,000 bare kwok pods, scratch health-service scaled 0 -> 3 per step) and `R` (real-pod rollout, restart maxima); `proberollouts` in `kubeapi`/teardown; collector `GapTracker`, telemetry and guard-decision subscriptions; nodeprobe `softirq_cores`; guard publishes decision changes; three scratch KV buckets in `nats-setup`.
- First version (cycle 14, test only; `docs/design/cycle14-scale-benchmark.md` 4, `archive/cycles-0-25:docs/cycle14-implementation.md`). Sub-commands: `pace` (endless, continuity-preserving TS pacer; also the `si-pace`
  of the probe-worker `-bench` image), `assets` (10 s CBR ffmpeg assets per profile, rate-checked at build), `mcast-tx` (multicast on the dummy `si-bench0` only, TTL 0, refuses anything
  else), `srt-gen` (25 `srt-live-transmit` listeners per pod), `kvsim` (probe simulator for pods on kwok nodes: KV, telemetry, `set_active`), `synth` (telemetry synthesizer, bench NATS
  only), `drive` (stage runner: ceiling, headroom, admission, HOLD/ABORT/deadline), `guard` (thresholds of design section 7, heartbeat, L1 on ABORT), `collect`, `nodeprobe`, `reap`.
- Safety in code: `BenchGuardKube` refuses every mutation outside `si-c14-bench` / `si-c14-cp` or on an object without `streaminsight.io/bench=c14`; the schema drop is an allow-list.

## 0.1.3
- Driver pod ceiling 221 (231 with A5), below the guard HOLD at 222: at 225 the top step always tripped HOLD and a third HOLD aborted stage D5.

## 0.1.4
- Stage S steps 10 and 50 (D20 measured: 100 pods at 20 Mb/s exhausts node memory; 50 pods held).

## 0.1.5
- Stage R rolls out 50 pods (a 100-pod rollout doubles pods during make-before-break and aborted on MemAvailable < 8 GiB, like D20 at 100 pods).

## 0.1.6
- C1 admits by the enabled CRs (real pods), not the CR count: the 500-CR step was refused against the pod ceiling and the stage reported pass with no step run.
- A stage whose steps were all skipped now reports `skipped`, not `pass`.

## 0.1.7
- Guard: the per-stage HOLD budget no longer adds up while no stage runs (brief IO/PSI spikes aborted an idle bench 7 h after C1); `stage.end` marks the guard idle.

## chart fix
- si-loadgen chart: ServiceAccount c14-kvsim in the control-plane namespace (the kvsim shards run there; C2 reached only 65 of 2000 pods without it) and its read binding.
