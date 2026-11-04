# Cycle 12: implementation notes (coder)

Design: `docs/cycle12-probe-worker.md` (baseline `1eab3b9`). Shared-file snippets for the main session: `docs/cycle12-shared-snippets.md`. Nothing here ran in a cluster, no image was built,
192.0.2.159 and the staging legacy-core were not touched. Tests ran on Python 3.15 (see "Not covered locally").

## 1. What exists

| Path | Content |
|---|---|
| `services/probe-worker/` | `probe_worker` package 1.0.0, Dockerfile (alarm-service recipe, tini entrypoint, uid 10001), `prepare-context.sh` (executable), `constraints.txt` (legacy freeze + nats-py 2.16.0), `api/probe-cmd.schema.json` (byte copy, asserted), `api/events/{telemetry.sample,telemetry.pid,state.kv}.schema.json`, 130 unit tests |
| `services/probe-gateway/` | **1.1.0**: F-G1 behaviour, `GET /v1/in-use`; 38 tests (28 + 10) |
| `services/media-catalog/` | **1.1.0**: optional `source` in `PUT /v1/files/meta`; 87 tests (one extended), baseline `test_features` 27 unchanged |
| `deploy/probe-worker/` | Helm chart (ServiceAccount without token, ConfigMap `probe-worker-settings`, DaemonSet `probe-worker-node`), `pod-template.yaml` + `pod-variants.yaml` (the per-source Pod, reused by the cycle 13 operator) |
| `tests/cycle12/` | `fixture/fixture.py` (apply / delete / status), `test_fixture.py`, `test_charts.py`, `test_gateway_probe_e2e.py`, `run-local.sh` |
| `deploy/{probe-gateway,media-catalog}/Chart.yaml` | `appVersion` 1.1.0 |

probe_worker modules: `config` (env + spec file + passphrase file, errors by field name), `crmap` (copy of `from_spec`), `bus` (nats-py loop thread: publisher, KV slot, command subscription, KV read),
`store` (`ProbeStore`, `SafeMeta`, row projection), `clients` (ts-analysis, media-catalog), `manager` (`ProbeManager`), `commands` (verb handler), `child` (spawn target wrapper and the two seams),
`diskring`, `udp_bind`, `restart`, `watchdog`, `app` (`Runtime`: wiring, state loop, graceful stop), `__main__` (`run`, `check-spec`, `nodeprep [--sleep]`).

## 2. Deviations from the design (the first five change something observable)

| # | Design | Implemented | Why |
|---|---|---|---|
| D1 | `ping_interval=10`, `max_outstanding_pings=2` and a connection that retries (`retry_on_failed_connect`) | the same ping options; **no** `retry_on_failed_connect` | `nats.connect()` of nats-py 2.16 has no such option (TypeError found by running the real client). The first connect is retried by the application: probe `Bus._main` every 2 s (reception never waits), gateway `NatsBus._background_connect` every 1 s (requests get 503 meanwhile). After the first connect nats-py reconnects forever (`max_reconnect_attempts=-1`) |
| D2 | `si.v1.alarm.raised` `producer` | `probe-worker@<version>` on all four subjects (design 3.1), although `alarm.raised.schema.json` (cycle 7) documents `^(legacy-bridge\|probe)@` | the design and scte35-service's consumer schema say `probe-worker@`; alarm-service's ingest does not check the pattern. Snippets file section 7: the schema file should be relaxed |
| D3 | KV value = `ProcessWorker.state()` + `{pod,node,boot,shadow,active,published_at,engine_hint}` | the same plus `pod_uid`, `cr_name`, `publisher_drops`, `probe_meta_failures`, `analysis_failures` | `pod_uid` separates "my own previous container" (boot marker, case 2) from "a replaced pod" (case 3), because the fixture reuses the pod name. The counters make gates F1/F3/F4 readable without log access. Above 64 KiB: trimmed as designed, and if still too big only the contract fields stay (`truncated: true`) |
| D4 | memory model table: tsn 530 MiB | formula result 515 MiB for a UDP input (`100 + 60 x 50 / 8 + 40`); the +15 MiB tool allowance is for SRT/RIST only | the other table rows follow the formula; tsn is a typo (snippets section 6, edit 12) |
| D5 | analysis failure on a recording is recorded as `analysis_error` by `_finish_recording` | `on_recording_done` returns `None` when ts-analysis is down: `analysis_id` stays null, `analysis_failures` counts, `analysis.failed` is logged | the baseline calls `on_recording_done` in the SUPERVISOR (the child only emits the `analyze` event), so `_finish_recording`'s `except` is never reached; an exception there would only set `telemetry_error`. A capture (`capture` verb) behaves as designed: 201 with `analysis_id: null` |
| D6 | seams chosen by "the child wrapper" | by environment variables the supervisor sets before it starts the worker: `PROBE_RING_BUFFER`, `PROBE_RING_DIR`, `PROBE_BIND_GROUP_ADDRESS` (`1`/`0`) | `ProcessWorker` passes only `rcvbuf_bytes`, `max_capture_bytes`, `srt_receiver` and `capture_dir` to the child, and the spawned child inherits the environment. `PROBE_BIND_GROUP_ADDRESS` is therefore both the test override (pod env, `true`/`false`) and the resolved value the supervisor exports for the child |
| D7 | watchdog exits when the supervisor made no progress for 30 s | the supervisor check fails when the snapshot is older than 5 s while `running` (the `state()` "unresponsive" threshold), and the process exits after the failure lasted 30 s: about 35 s of no progress. The NATS loop check is "no tick for 10 s", then 30 s | a threshold at the legacy 15 s heartbeat would fire together with the supervisor's own restart. Constants: `Watchdog(stall_s=30)`, `Settings.watchdog_stall_s` (`PROBE_WATCHDOG_STALL_S`) |
| D8 | pod template normative fields | adds `securityContext.fsGroupChangePolicy: OnRootMismatch` | `fsGroup` on a PVC otherwise makes the kubelet walk the whole `si-media` subPath at every pod start (thousands of captures on NFS); with the policy it checks the root only |
| D9 | one `pod-template.yaml` | `pod-template.yaml` (the `cni` base) + `pod-variants.yaml` (multicast-host, disk-ring, passphrase patches) | keeps the template plain YAML (no Helm syntax) so the Python fixture and the future operator apply the same patches |
| D10 | `inline` supervisor mode "not built unless R2 fails" | `PROBE_SUPERVISOR=inline` is refused at start (exit 2, field named); only `process` exists | as designed; the escape route stays documented |

No change to the NATS subjects, the envelope fields, the command table, the KV key (CR name), the stream sizing or the platform objects of the design.

## 3. Behaviours worth knowing

- **Reuse is by binding, not copying.** `ProbeManager` assigns the UNMODIFIED `MonitorManager` functions (`capture`, `capture_buffer`, `start_recording`, `stop_recording`, `arm_trigger`, `disarm_trigger`, `thumbnail`, `pid_stats`, `_input_label`, `_worker`) as methods.
  Result shapes, error texts and the `source` metadata texts are the monolith's; `tests/test_commands.py::ParityTests` compares each verb with a real baseline `MonitorManager` over the same stub worker.
- **The supervisor is the unmodified `receiver.ProcessWorker`**; `receiver._receiver_main` is rebound to `probe_worker.child.main` in the supervisor interpreter only (`child.install()`), which sets the optional seams and calls the baseline function. A real spawned child runs through it in `test_runtime.py` (disk ring, kill -9, graceful stop).
- **Publishing never blocks the supervisor thread** (`Bus.publish_nowait`, drop-oldest queues 120 / 10,000). `publisher_drops` in each sample is the cumulative drop count (queue overflow and messages older than 90 s).
  A failed or unacknowledged JetStream publish is requeued at the FRONT with the same `Nats-Msg-Id`, so a retry is idempotent inside the stream's duplicate window.
- **Only an active probe publishes alarms and SCTE-35** (`PROBE_ACTIVE=false`): `suppressed_events` counts them; telemetry and KV are published by every pod. An inactive probe also skips the command subscription and `RECEIVER_RESTART` detection output.
- **Commands**: `{"v":1,"args":{...}}` exactly (anything else is 400 `invalid probe command`; unknown verb 404 after a valid body). The deadline is `receipt + Si-Timeout-Ms`; a reply that would arrive more than 0.5 s late is not sent (`cmd.late`).
  `Commands` runs on a 4-thread pool; `ProcessWorker._call` still serialises on `rpc_lock` and keeps its 70 s timeout. A second active pod is detected by a `state` request before subscribing (retry every 30 s).
- **Restart cases**: (1) child crash, hang, stuck loop: legacy's alarm text (`Receiver exited (-9); ...`), verified with a real `kill -9`; (2) container restart: `Receiver exited (container restart N); <last-exit or unexpected exit>; ...`, the marker lives in `/run/si-probe`;
  (3) pod replaced: previous KV value from another `pod_uid`, younger than 60 s, not `stopped`: `Receiver exited (pod replaced); unexpected exit; ...`. A graceful stop publishes `stopped` and raises nothing; the second start of the same run directory raises case 2 once, never both cases.
- **KV key and bucket**: CR name; `SOURCE_STATE_SHADOW` when `PROBE_SHADOW=true`, else `SOURCE_STATE`. The probe writes by publishing to `$KV.<bucket>.<key>` and reads the previous value with the stream message-get API. The value never contains a passphrase (canary test over NATS payloads, HTTP bodies, KV, worker state).
- **Passphrase**: read once from `/etc/si-probe/passphrase` (exactly one trailing newline stripped), kept only in the `StreamConfig` handed to the receiver (spawn pickle, not argv, not env). On the child command lines of `srt-live-transmit`, `ristreceiver` and `ffmpeg` it appears as in legacy (accepted, design risk 3).
- **Disk ring**: `DiskRing` keeps the index in memory and 4 s segment files; `popleft` still reads the datagram (`pread`) to keep the `deque` contract, about 1,900 small reads/s at 20 Mb/s from a hot page cache (an optimisation, if gate D1 shows a cost, is a lazy `popleft`).
  The stale `seg-*.bin` files of a previous container are removed at start.
- **Thumbnails** write up to 5 s of TS into `/tmp` (emptyDir 64 Mi): fine up to about 100 Mb/s; a faster input needs a bigger `tmp` (cycle 14 at the latest).
- **probe-gateway 1.1.0**: not connected means 503 at once (no publish is attempted); after a timeout one `flush(1 s)`; `/v1/in-use` answers 200 `{in_use:false}` for names no probe owns and for "no responders", 503 for a timeout or a down bus, so media-catalog answers its own 503 `<host> is unavailable; try again`.

## 4. Tests and how they map to the gates

Run everything: `PYTHON=<python>=3.11 tests/cycle12/run-local.sh` (needs `helm`; media-catalog needs `CAT_TEST_DB_URL` or `pgserver`). Results of the last run are in the coder report.

| Gate | Local coverage | Left for the cluster tester |
|---|---|---|
| U (unit, in the image) | all of it: `ProbeManager` parity per verb against the baseline manager, command decode/encode against the schema (+ byte copy), thumbnail headers, `ProbeStore` never blocks / retries with the same id, `row` equal to `Store.metric` for 200 samples, `DiskRing` vs `deque` (12 randomised sequences, capture bytes, preroll cutoff, `buffer_seconds`), AST identity of `udp_bind`, the spawn wrapper used by a real child, crmap equal to the cycle 11 corpus (400 configs), restart cases, gateway F-G1 rows and `/v1/in-use` prefix matching (ids with `-`, longest wins) | run them in the image (Python 3.12.16, tools present) |
| SH (shadow 24 h) | the producer side of every criterion: envelope, row, `srt` point, ids, headers, `publisher_drops`, active/shadow flags | the collector CronJob (not written: cluster-only), equality with legacy over 24 h |
| C (commands) | every verb through the gateway on a fake wire (`test_gateway_probe_e2e`), HTTP bodies and thumbnail headers equal to the baseline `ApiHandler`, error texts across both hops, a triggered recording with metadata and analysis id (`PortedBaselineTests`), in-use checker contract | real NATS, `la` / `SPORTS1-VVC` flips, files on `si-media`, media-inspector/ts-analysis readers |
| RS (restart) | case 1 (kill -9 of the child, alarm text, recovery), case 2 (marker), case 3 (KV young/old/stopped/same pod/inactive), graceful stop (no alarm, `stopped`, exit 0 on SIGTERM in a real process) | kill -9 of the supervisor and OOM (kubelet), time to receiving again, pod delete + fixture re-apply |
| R1/R2 (sockets, resources) | -- (Linux-only features: `SO_TIMESTAMPNS`, `SO_RXQ_OVFL`, capabilities, AppArmor, cgroup numbers) | everything |
| N (networking) | the AST test for `bindGroupAddress`; the class rules and pod fields of the fixture | N1-N3 (hostNetwork multicast, `ss -ulpn`, RIST through flannel) |
| D (disk ring) | equivalence with the memory ring through the baseline methods, and a real spawned child using it (segments created, `buffer_seconds`, whole-packet capture) | D1 on `c12-synth-srt` (RSS, emptyDir limit, deletion over time) |
| F (failure modes) | F1 gateway side on the wire (server gone, blackhole, slow probe), F1 probe side (outage costs drops, not reception; recovery), F2 (start without NATS), F3 (ts-analysis down), F4 (media-catalog down), F5 canary scan over all local surfaces | NetworkPolicy blackhole, a missing Secret (`ContainerCreating`), Events, `kubectl describe` |
| G (gateway regression) | the 28 cycle 11 gateway tests unchanged | G4/G7 subsets with latency numbers |
| T0 (platform) | chart lint/template (ServiceAccount, ConfigMap, DaemonSet, appArmor toggle), fixture rendering | CRD fields, KV bucket, PriorityClass, slot directory modes on the node |

## 5. Not covered locally

- A real NATS server (no binary offline, and downloading one was not approved): `tests/fake_nats.py` is a small server over TCP with real nats-py clients on both ends. It proves headers, ids, acks, request-reply, no-responders status, reconnects and the KV subject/last-message flow,
  not JetStream semantics (duplicate window, `max-value-size`, TTL, `max_payload` enforcement beyond the INFO value).
- Linux-only socket behaviour and everything below the process: AppArmor, `CapEff`, kernel timestamps, receive buffers, multicast joins and the bound group address, hostNetwork, the `emptyDir`/hostPath/projected-volume/downward-API mechanics, `fsGroup` on the PVC, liveness exec, kubelet restart timing.
- `srt-live-transmit`, `ristreceiver` and the SRT/RIST statistics paths (not installed locally); the runtime tests use UDP inputs. The baseline's SRT tests are not part of this suite.
- Python 3.12.16 (the image): the suites ran on 3.15 (the 3.12 interpreter on this machine crashes when creating a virtualenv). Constructs are 3.11-safe; the first image build is the check.
- Load: 235 pods, KV write volume, CPU of the supervisor process (R2).
- The shadow collector CronJob and the gate scripts (`tests/cycle12/01-*.sh` style): cluster-only work for the tester.

## 6. Findings (add to the plan)

- **F12-7**: nats-py 2.16 has no `retry_on_failed_connect` (see D1). Cycle 11's probe-gateway 1.0.0 did not use it; the 1.1.0 change initially did and was caught only by constructing the real client.
- **F12-8**: the supervisor, not the child, runs `on_recording_done` (D5): a ts-analysis outage can never produce `analysis_error`, only a null id.
- **F12-9**: `ProcessWorker` forwards only four settings to the child, so every probe-side behaviour change that must reach `StreamWorker` goes through the child's environment (D6).
- **F12-10**: `fsGroup` + a large NFS-backed PVC needs `fsGroupChangePolicy: OnRootMismatch` (D8); cycle 13's operator must keep it.
- **F12-11**: the cycle 7 alarm schema's producer pattern does not admit `probe-worker@` (D2).
- **F12-12**: KV `--ttl 30s` limits the `(pod replaced)` alarm window to 30 s (snippets section 2).

## 7. Open questions for the main session

1. D2: relax the alarm schema pattern in alarm-service (a one-line schema change in a cycle 7 file) or publish `probe@<version>` for alarms only? Default here: `probe-worker@` everywhere.
2. KV TTL: keep `30s` (design) or `90s` so gate RS case 4 has a 60 s window? Default: 30 s, the tester applies the new pod immediately.
3. Whether the `cycle12-shadow` collector CronJob and the numbered gate scripts are written by the cluster tester (assumed) or by a second coder pass.
4. Design open questions 1-5 are unchanged; the defaults assumed here are the user's resolved decisions (cycle 12 owns probe-gateway 1.1.0; tolerance `5% or an absolute floor`; passphrases on child command lines; the plan deviations accepted).
