# Changelog

## 0.1.0
- Round 2 (still 0.1.0, nothing built): driver stages `C3` (ProbeRollout rollout + rollback of 1,000 fake sources), `C4` (2,000 CRs + 3,000 bare kwok pods, scratch health-service scaled 0 -> 3 per step) and `R` (real-pod rollout, restart maxima); `proberollouts` in `kubeapi`/teardown; collector `GapTracker`, telemetry and guard-decision subscriptions; nodeprobe `softirq_cores`; guard publishes decision changes; three scratch KV buckets in `nats-setup`.
- First version (cycle 14, test only; `docs/cycle14-scale-benchmark.md` 4, `docs/cycle14-implementation.md`). Sub-commands: `pace` (endless, continuity-preserving TS pacer; also the `si-pace`
  of the probe-worker `-bench` image), `assets` (10 s CBR ffmpeg assets per profile, rate-checked at build), `mcast-tx` (multicast on the dummy `si-bench0` only, TTL 0, refuses anything
  else), `srt-gen` (25 `srt-live-transmit` listeners per pod), `kvsim` (probe simulator for pods on kwok nodes: KV, telemetry, `set_active`), `synth` (telemetry synthesizer, bench NATS
  only), `drive` (stage runner: ceiling, headroom, admission, HOLD/ABORT/deadline), `guard` (thresholds of design section 7, heartbeat, L1 on ABORT), `collect`, `nodeprobe`, `reap`.
- Safety in code: `BenchGuardKube` refuses every mutation outside `si-c14-bench` / `si-c14-cp` or on an object without `streaminsight.io/bench=c14`; the schema drop is an allow-list.
