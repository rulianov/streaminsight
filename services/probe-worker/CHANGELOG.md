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

- After a reconnect an RTP stream no longer reports a false packet loss.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- Writes the "Content changed" alarm record (upgrade source-controller first).
- A picture and sound checker that stops responding is restarted after about 10 seconds, with that reason.

## 2.4.0
- Publishes what each channel carries (`service_info`).
- Black, frozen and silent checks: one low-priority FFmpeg per switched-on channel; off by default.

## 2.3.0
- New one-off command `test` for testing an input before it is saved.

## 2.2.0
- Publishes `service` in its state and `ses_flags` in telemetry. An input whose receiver cannot start stays failed and becomes Down.
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.1.0
- `bitrate_history` accepts `step` and condenses before replying.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.4.0 (cycle 30, multi-stream capture)
- Baseline monolith 0.21.0 (`1ba9971`). New verbs `group_start`, `group_stop`, `group_buffer` (also `{discard}`), `group_arm`, `group_disarm` (the unmodified `MonitorManager.group_member_*`), each reply with `probe_time` for the gateway's clock-offset estimate.
- Core NATS group subjects `si.v1.capture.group.<gid>.{stop,disarm,fired,ended,alive}`: scatter-gather stop/disarm, trigger fire fan-out, `stop_all`/`continue` cascade, 20 s sibling liveness, follower disarm, receiver-restart detection (`groups.py`).
- Origin of group files written to media-catalog 1.4.0 (`PUT /v1/files/meta {path, origin}`); a failed origin write is logged and never fails a capture. Needs media-catalog 1.4.0 deployed first.
- Schema `api/probe-cmd.schema.json` extended (copy it to probe-gateway). 185 tests.

## 1.3.4 (chart 0.2.4)
- Baseline monolith 0.18.0 (live PES timing checks, cycle 25). No probe-worker code change. Chart 0.2.4.

## 1.3.3 (chart 0.2.3)
- Baseline monolith 0.17.3: the unmodified `ProcessWorker` updates its snapshot when a trigger is disarmed or a recording stopped, and ignores a receiver state taken before that command (the source state kept showing the trigger armed after a successful disarm). No probe-worker code change; 153 tests pass.

## 1.3.2 (chart 0.2.2)
- Baseline moved to monolith 0.17.2 (0.17.1 + a UI-only inspector change): a re-arming capture trigger waits its "wait between captures" after the END of the previous capture (it counted from the start, so a capture longer than the wait re-fired at once on a recurring alarm and the input never stopped recording). No probe-worker code change; 153 tests pass against the new baseline.

## 1.3.1 (chart 0.2.1)
- Tests only: the three tests that signal the receiver or the probe process (`ProcessTests`, `CrashAndStopTests.test_receiver_crash_...`,
  `InactiveAndOutageTests.test_inactive_probe_...`) skip when signals are refused (default AppArmor profile, `tests/sigprobe.py`)
  instead of erroring with PermissionError.

## 1.3.0 (release 1.2, 2026-11-22)
- A state value over 64 KiB (large MPTS) no longer loses its PID detail: `metrics.pid_packets`, `metrics.pes_timing` and
  `pid_names` go to KV `SOURCE_DETAIL/<CR name>` (`PROBE_DETAIL_BUCKET`, "" = off; primary pods only, at most 900 KiB, then
  without `pes_timing`), and the trimmed state carries `detail: {bucket, key, published_at}` (additive, `state.kv.schema.json`;
  new `api/events/detail.kv.schema.json`). The Bus keeps a second latest-value slot for it. Until the bucket exists the
  write fails quietly (`publish_errors`), the state is unaffected.

## 1.2.0
- Cycle 14 (scale benchmark): gated `file://` loopback test input. With `PROBE_TEST_INPUTS=1` (set only in the bench `probe-worker-settings` ConfigMap) a LiveSource url
  `file:///opt/si-loadgen/ts/<n>.ts?realtime=1&mbps=<n>` starts the pacer (`PROBE_TEST_PACER`, default `/opt/si-loadgen/bin/si-pace`, present only in the `-bench` image) as a
  supervised child that sends the stream at its real rate to `127.0.0.1:<free port>`; the UNMODIFIED receiver child gets `udp://127.0.0.1:<port>`. Without the env, with a
  path outside `/opt/si-loadgen/ts/`, without `realtime=1`, or without the pacer binary, `file://` is a `ConfigError` naming the field (exit 2): production cannot use it.
  KV state gains `test_pacer {pid, restarts, mbps, cpu_s}` only for such pods (`cpu_s` = the pacer's utime+stime, so the benchmark can subtract it from the pod cgroup's CPU). The pacer is restarted after 1 s if it exits and is stopped with the pod.
- `-bench` image variant: `prepare-context.sh --bench` adds the si-loadgen pacer and the TS assets (`Dockerfile` stage `bench`); the default stage (production) is unchanged.
- Default behaviour (env unset, no file:// url) is unchanged; the 1.1.0 tests pass untouched.

## 1.1.0
- Additive for the cycle 13 source-controller (`docs/design/cycle13-source-controller.md` 4.3, 10). 1.0.x behaviour is unchanged when nothing addresses the new
  paths: a pod without the `active` annotation file keeps `PROBE_ACTIVE`, and the KV value only gains one key.
- KV state gains `cgroup {memory_current, inactive_file, memory_max, oom_kill}` (cgroup v2, null when unreadable; `PROBE_CGROUP_ROOT` for tests). The operator
  derives the working set (`memory_current - inactive_file`, the kubelet's definition) and sees OOM kills from it. `api/events/state.kv.schema.json` updated.
- New control subject `si.v1.probe.ctl.<pod_uid>.set_active` (`api/probe-ctl.schema.json`, `control.py`): `{active, epoch}` moves the `active` flag at run
  time (subscribe to / leave the command subjects, alarms and SCTE-35 published or suppressed, KV `active` updated at once). Every pod subscribes to its
  own control subject from start. `api/probe-cmd.schema.json` is untouched (it must stay byte-equal to probe-gateway's).
- `active` can also come from the downward-API file `/etc/si-probe/active` (pod annotation `streaminsight.io/active`): it overrides `PROBE_ACTIVE` at start
  and is re-read every 10 s until the first control message arrives (backstop for a lost message).
- `Bus.subscribe_commands` is idempotent; the duplicate-responder retry loop stands down when the pod was set inactive meanwhile.

## 1.0.0
- First release (migration cycle 12), design `docs/design/cycle12-probe-worker.md`, baseline `1eab3b9` (v0.14.0): one pod per live source.
- Runs the **unmodified** `streamscope` supervisor (`receiver.ProcessWorker`) and child (`receiver._receiver_main` -> `monitor.StreamWorker`):
  heartbeat, receive-loop watchdog, restart back-off and `RECEIVER_RESTART`, recordings, triggers, thumbnails, SRT/RIST tools behave as in legacy-core.
  New seams only: `ProbeStore` (NATS instead of SQLite), `analyze_async` (ts-analysis `POST /v1/analyses`), capture metadata
  (media-catalog `PUT /v1/files/meta`), a NATS command handler (`si.v1.probe.cmd.<source_id>.*`, `api/probe-cmd.schema.json`).
- Telemetry: `si.v1.telemetry.sample.<id>` (1 Hz row projection), `si.v1.telemetry.pid.<id>` (1/min), `si.v1.alarm.raised`, `si.v1.scte35.event`
  (JetStream publish with ack, `Nats-Msg-Id`, retry, bounded drop-oldest queues that never block the supervisor), state KV
  `SOURCE_STATE_SHADOW` / `SOURCE_STATE` keyed by the CR name. Shadow mode: every message carries `data.shadow` and the header `Si-Shadow`.
- Configuration from the projected downward-API annotation `/etc/si-probe/spec.json` (+ optional passphrase Secret file); no Kubernetes API access.
- Optional `ringBuffer: disk` (`DiskRing`, segment files on an emptyDir) and `bindGroupAddress` (copy of `_run_udp` with one changed line, AST-pinned).
- `RECEIVER_RESTART` for container restarts (boot marker) and replaced pods (previous KV entry), none for a graceful stop.
- Watchdog (self-exit after 30 s without progress) and heartbeat file for the exec liveness probe. `nodeprep` for the DaemonSet.
