# Changelog

## 1.0.0
- First release (migration cycle 12), design `docs/cycle12-probe-worker.md`, baseline `1eab3b9` (v0.14.0): one pod per live source.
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
