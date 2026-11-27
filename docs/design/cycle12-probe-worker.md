# Cycle 12: probe-worker (one source per pod), implementation design

Status: design ready for the coder. Baseline: `1eab3b9`, the unmodified `streamscope` package. Parent plan: `docs/migration-plan.md`, cycle 12 and sections 4.2-4.4, 5.3-5.6, 6.4, 7.5, 8.1-8.3 and 10.3-10.5.

Patterns reused, with only the differences described here:
- `docs/design/cycle11-source-registry.md`: `LiveSource` CRD, the `streaminsight.io/engine` annotation, the probe-gateway NATS contract (`services/probe-gateway/api/probe-cmd.schema.json`), and the duck-typed manager that runs unbound legacy methods.
- `docs/design/cycle7-bridge-alarms.md`: the `si.v1.alarm.raised` envelope (probe variant) and the hourly soak CronJob.
- `docs/design/cycle8-scte35-service.md`: the `si.v1.scte35.event` probe variant.
- `docs/design/cycle5-media-catalog.md`: the `si-media` layout and permissions, `PUT /v1/files/meta`, and the in-use checker contract.

This cycle delivers **one new service, one patch release, and a few platform objects**:
- **`probe-worker`** (new): one pod per live source. It runs the unmodified `ProcessWorker`, `_receiver_main` and `StreamWorker` from the baseline. A small adapter layer replaces only the SQLite store (with a NATS publisher) and the in-process HTTP calls (with a NATS command handler).
- **`probe-gateway` 1.1.0** (patch of the cycle 11 service): fixes F-G1 and adds the in-use checker `GET /v1/in-use` (section 7). Who owns this change is open question 1.
- **Platform (serial, main session)**: two optional CRD fields, KV bucket `SOURCE_STATE_SHADOW`, PriorityClass `si-probe` (section 13).
- **Test fixture**: one plain Pod per source (`tests/cycle12/fixture/`). The operator arrives in cycle 13.

Inputs checked for this design (2026-11-04, all read-only):
- `src/streamscope/receiver.py` (all), `monitor.py` 37-54, 56-100, 103-226, 247-257, 358-1690 (`StreamWorker`), 1688-1775, 2050-2215, 2272-2300, 2347-2370; `store.py` 13-30, 100-240, 338-352; `app.py` 186-250, 378-415.
- `services/probe-gateway` (`natscmd.py`, `api.py`, `api/probe-cmd.schema.json`), `services/media-catalog` (`api/openapi.yaml`, `store.py`), `services/si-media-base/Dockerfile` (tini, ristsender and srt-live-transmit 1.5.4 present), `deploy/legacy-core`, `deploy/platform/nats/*`.
- Cluster (read-only):
  - 13 `LiveSource` CRs in `streaminsight-ingest`, all `engine=legacy`. Interfaces: `bond0` on the 6 UDP inputs, `ens192` or empty on the SRT/RIST inputs. `expectedBitrateBps` is 0 on all 13.
  - The legacy-core pod's mounts (`si-media` subPaths at `/var/lib/streamscope/{captures,uploads,pq}`, emptyDir `.thumbnail-slots`) and its securityContext (uid 0, `NET_RAW`, `NET_BIND_SERVICE`, Unconfined).
  - Node: 88 CPU, 64 GB, 250 pods, kernel 7.0, k3s v1.36.5; labels `streaminsight.io/multicast=true` and `streaminsight.io/if-media=bond0`; 9.5 CPU and 13.3 GiB requested; no `si-probe` PriorityClass.
  - NATS Service `nats.streaminsight-data.svc:4222`; streams TELEMETRY (2 h / 2 GiB) and EVENTS (7 d / 768 MiB).
  - Staging `GET /api/status` through the gateway (sizes and receiver CPU/RSS in section 10).
- `chat.json` was not used.

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| **Reuse of legacy code** | The pod runs the **unmodified** `receiver.ProcessWorker` (in-pod supervisor), which spawns the unmodified `_receiver_main` -> `StreamWorker` child exactly as legacy does. Commands go through **unbound `MonitorManager` methods** on a duck-typed single-source `ProbeManager` (`capture_buffer`, `start_recording`, `stop_recording`, `arm_trigger`, `disarm_trigger`, `pid_stats`, `thumbnail`, `_input_label`). Only two seams are new: a `ProbeStore`, which has the `Store` methods `ProcessWorker` and the manager call (`metric`, `alarm`, `scte35`, `pid_metrics`, `set_capture_meta`) and publishes to NATS or HTTP; and `analyze_async`, which calls ts-analysis. | Error texts, restart semantics (15 s heartbeat, receive-loop watchdog, back-off `min(2^f, 30)` s, `RECEIVER_RESTART`), recording/trigger/thumbnail behaviour and result shapes stay byte-for-byte legacy's (`receiver.py:285-375`, `monitor.py:1235-1690`, `2050-2125`). The same pattern passed parity in cycles 5, 6 and 11. |
| Supervisor in the pod | **Kept** (two Python processes per pod: supervisor + receiver). A receiver crash or hang is restarted inside the pod in 1-30 s without a container restart, and with no kubelet CrashLoopBackOff. | Kubelet restarts the first crash at once, but after that waits 10 s, 20 s, ... up to 300 s, and resets only after 10 minutes of clean running ([K8s pod lifecycle, "Container restart back-off"](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)). That cannot meet the 20 s restart gate for repeated failures; the legacy supervisor can. Cost: the supervisor's RSS, an estimated 35-45 MiB [unverified; gate R2 measures it]. Fallback if it costs more than 30 MiB at cycle 14 density: an `inline` mode that runs `_receiver_main` in PID 2 with no supervisor (section 9.4). |
| Configuration | The fixture (cycle 13: the operator) copies the CR's `spec` into the **pod annotation `streaminsight.io/spec`** (compact JSON) and the CR name into `streaminsight.io/source-name`. The pod reads them through a **downward API item in a projected volume** (`/etc/si-probe/spec.json`). **The pod has no Kubernetes API access** (`automountServiceAccountToken: false`, no Role). | No ConfigMap per source (an object saved at 5,000 sources), no 5,000 watches on the API server, no RBAC. Downward API volumes expose individual annotations ([K8s downward API](https://kubernetes.io/docs/concepts/workloads/pods/downward-api/)). The spec holds no secret (cycle 11 3.4). |
| Passphrase | When `spec.link.passphraseSecretRef` is set, the **same projected volume** adds `secret: {name: <ref>, items: [{key: passphrase, path: passphrase}], optional: false}`. The file is mode `0440`, group `fsGroup` 10001. The probe reads `/etc/si-probe/passphrase` once at start. **Never an env var.** If the Secret is missing, the pod stays `ContainerCreating` (cycle 11 3.2: "passphrase Secret missing"). | It fits the cycle 11 RBAC/VAP rule (no service can get/list/watch Secrets): **the kubelet**, not the service, reads the Secret by name for the pod ([K8s projected volumes](https://kubernetes.io/docs/concepts/storage/projected-volumes/)). Env vars would be inherited by `ffmpeg`, `srt-live-transmit` and `ristreceiver` and would appear in `/proc/<pid>/environ` and in `kubectl describe`. Secret volumes honour `fsGroup` ([K8s security context](https://kubernetes.io/docs/tasks/configure-pod-container/security-context/)). |
| Probe classes in this cycle | `multicast-host` for `udp://`/`rtp://` with a Class D host (6 inputs). `cni` for SRT/RIST **callers** (7 inputs). Listener inputs and unicast UDP push are **refused by the fixture** (none exist; cycle 13 builds `listener-host`). | Plan 5.3. `interface` is used only by `_run_udp` (`monitor.py:459`). SRT/RIST ignore it, so `ens192` on the SRT CRs does not pin them to a node. |
| Capabilities | **Drop ALL, add none**, uid/gid 10001, non-root, read-only rootfs, `allowPrivilegeEscalation: false`, seccomp `RuntimeDefault`, AppArmor `Unconfined` (k3s value `APPARMOR_UNCONFINED`, plan 10.5). | `SO_TIMESTAMPNS`, `SO_RXQ_OVFL`, `IP_MULTICAST_ALL`, `IP_ADD_MEMBERSHIP` and `SO_RCVBUF` up to `rmem_max` need no capability; only `SO_RCVBUFFORCE` would ([socket(7)](https://man7.org/linux/man-pages/man7/socket.7.html)). Deviation from plan 8.3 ("except `NET_RAW`"); gate R1 proves that kernel timestamps and drop counters work without it. |
| Health checks | **No readiness probe** and **no HTTP server**. Liveness has two layers: an in-process **watchdog** (the process exits non-zero when the supervisor or the NATS loop has made no progress for 30 s), plus a cheap **exec liveness backstop** on a heartbeat file (period 30 s). | Nothing selects probe pods: there is no Service per source (plan 5.8), so readiness has no consumer. A TCP port in a hostNetwork pod would collide between 235 pods on a node. Readiness that followed the stream would cause API writes at every reconnect (plan 5.6). Deviation from plan 10.3; cycle 14 measures what exec probes cost at density. |
| Telemetry | Core JetStream publish with ack. Subjects: `si.v1.telemetry.sample.<source_id>` (1 Hz **row projection**, about 1.2 KB), `si.v1.telemetry.pid.<source_id>` (1 per minute), `si.v1.alarm.raised`, `si.v1.scte35.event`. Every message carries `data.shadow` and the header `Si-Shadow`. State goes to KV **`SOURCE_STATE_SHADOW`** (shadow) or `SOURCE_STATE` (primary, from cycle 13), keyed by the **CR name**, every 2 s and on status changes. | The full sample is 3.4-7 KB (staging, section 10); 2 h of it at 235 sources would not fit TELEMETRY. The row projection is what `Store.metric` persists (`store.py:100-121`). KV keys allow only `[-/_=.a-zA-Z0-9]` ([NATS KV](https://docs.nats.io/nats-concepts/jetstream/key-value-store), [ADR-8](https://github.com/nats-io/nats-architecture-and-design/blob/main/adr/ADR-8.md)), and source ids may be Unicode (cycle 11 F9), so the DNS-safe CR name is the key. A separate shadow bucket keeps shadow state away from the bridge-fed `SOURCE_STATE` (cycle 10) without filtering in every consumer. |
| Shadow vs engine | They are **independent**. `shadow` (pod env `PROBE_SHADOW`, true for every pod in this cycle) means "legacy-core is still the system of record for this source's telemetry and alarms". `engine` (CR annotation, cycle 11) only decides **who answers commands**. In this cycle a source with `engine=probe` stays `shadow=true`. | Legacy-core keeps running all 13 inputs (forbidden to change them), and the bridge keeps publishing legacy's alarms and SCTE-35 as the record. Commands on a flipped source then exercise the probe while the record stays legacy's. |
| Captures | `si-media` subPath `captures` mounted at **`/var/lib/streamscope/captures`**, the same absolute path as legacy-core. File names, `path` strings, `capture_meta` keys and every reader's `resolve_media` stay unchanged. Files are uid 10001, mode 0644, in the 0777 folder (cycle 5 permissions). | Cycle 5 overlay rule. Each reader can read the files, and media-catalog/legacy can unlink them (no sticky bit). |
| Analysis and metadata of probe captures | `analyze_async` -> `POST ts-analysis /v1/analyses {path}` (3 s timeout), which returns `{id}`, so the 201 answer carries `analysis_id` as legacy's does. Metadata -> `PUT media-catalog /v1/files/meta {path, title, reference, description, source}`. `si.v1.capture.created` stays **reserved and is not published** (no consumer). | The legacy response shape needs the id synchronously (`app.py:395-403`). `source` is an additive field that media-catalog 1.0.x ignores (tolerant reader); media-catalog 1.1.0 stores it (section 12, soft dependency). |
| Thumbnail concurrency | A node-wide flock semaphore. hostPath `/var/lib/streaminsight/thumbnail-slots` (slot files pre-created with mode 0666 by the `probe-worker-node` DaemonSet) is mounted over `captures/.thumbnail-slots`, with `PROBE_THUMBNAIL_SLOTS=4`. This is the legacy count: `max(1, min(4, cpu//4))` = 4 on both hosts. | Plan 5.4 mitigation: "node-local lock directory". `ThumbnailSlots` is unchanged (`receiver.py:15-34`). The DaemonSet also keeps the probe image pulled (plan 5.5). |
| Ring buffer | `memory` (default, legacy) or `disk` (new): an index in memory and data in segment files on an `emptyDir`, swapped in through a `StreamWorker` subclass that changes only `self.ring`. **`disk` is enabled only for one synthetic source on this node** (plan 6.4: the root disk cannot hold it at density). | Section 5. |
| `bindGroupAddress` | Optional CR field (and fixture env override). It binds the multicast socket to `(group, port)` instead of `("", port)` through a copied `_run_udp` that differs from the baseline in one line; an AST identity test guards the copy. Default false. | Plan 8.3 and cycle 14 criterion 3. |
| Restart alarm | (1) receiver child: the legacy supervisor raises `RECEIVER_RESTART` itself; (2) container restart: a boot marker in the pod-lifetime `emptyDir` `/run/si-probe` triggers `RECEIVER_RESTART` at start; (3) pod replaced (fixture now, operator later): the previous pod's KV entry exists, is younger than 60 s and is not `stopped`, so `RECEIVER_RESTART` is raised. A graceful stop writes `stopped`, so it raises nothing, as a legacy config restart does. | Gate RS: restart within 20 s with the alarm. Kubelet restarts a container's first crash immediately (ref. above). |
| F-G1 | **Specified here; fixed in probe-gateway 1.1.0** (section 7): an unreachable bus gives **503** `probe command bus is unavailable; try again`, never 400 `receiver command timed out`. | Cycle 11 test result F-G1. |

## 1. Scope

| From the monolith | In the probe pod | Notes |
|---|---|---|
| `StreamWorker` (receive, analyse, ring, recorder, triggers, thumbnails, 1 h history, alarms) | unchanged, in the receiver child | subclass only for `ringBuffer: disk` and `bindGroupAddress` (sections 5 and 6.3) |
| `_receiver_main` (child main loop, control and telemetry pipes, `TelemetryStore`) | unchanged | spawned through a thin top-level wrapper `probe_worker.child.main`, which applies the two optional seams and then calls `receiver._receiver_main` |
| `ProcessWorker` (supervisor: heartbeat, restart, `RECEIVER_RESTART`, RPC with a 70 s timeout, trigger-recording metadata) | unchanged, in the supervisor (PID 2 under tini) | |
| `MonitorManager` command methods | unbound, on `ProbeManager` | `workers = {id: ProcessWorker}`, `settings = {"streams": [legacy dict]}` |
| `Store` (SQLite) | `ProbeStore`: NATS for telemetry, alarms and SCTE-35; HTTP for capture metadata | |
| `analyze_async` (subprocess job) | `POST ts-analysis /v1/analyses` | cycle 6 owns analysis |
| HTTP handlers (`app.py`) | NATS command handler (section 4) | the probe-gateway shapes the HTTP answers (cycle 11) |
| `Notifier`, `HealthSampler`, config CRUD, media listing, delete | **not** in the probe | notification-service, health-service, source-registry, media-catalog |

## 2. Service structure

```
services/probe-worker/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh, pyproject.toml (nats-py>=2.9,<3), constraints.txt (legacy freeze + nats-py)
  api/events/telemetry.sample.schema.json  telemetry.pid.schema.json  state.kv.schema.json  (alarm/scte35: the cycle 7/8 probe variants)
  api/probe-cmd.schema.json               COPY of services/probe-gateway/api/probe-cmd.schema.json (a test asserts byte equality)
  src/probe_worker/
    __main__.py        python -m probe_worker run | nodeprep | check-spec
    config.py          env + /etc/si-probe/spec.json -> StreamConfig (crmap copy from source-registry, read direction only)
    crmap.py           copy of source-registry crmap.spec_to_legacy (a test asserts identical results on the cycle 11 property corpus)
    manager.py         ProbeManager (unbound MonitorManager methods), analyze_async -> ts-analysis
    store.py           ProbeStore (non-blocking enqueue; Store method names and signatures)
    bus.py             nats-py on a private asyncio loop thread: publisher, KV, command subscription, reconnect handling
    commands.py        verb -> ProbeManager/ProcessWorker call -> reply (section 4)
    child.py           spawn target wrapper: seams for DiskRing / bindGroupAddress, then receiver._receiver_main
    diskring.py        DiskRing (section 5)
    udp_bind.py        copied StreamWorker._run_udp with the one-line bind change (AST identity test against 1eab3b9)
    restart.py         boot marker, previous-boot detection (emptyDir + KV), RECEIVER_RESTART text
    watchdog.py        heartbeat file, self-exit
    log.py             JSON logs; never logs spec.url query values or passphrases
  tests/
deploy/probe-worker/                Helm chart for the SHARED objects only: ServiceAccount (no token), ConfigMap probe-worker-settings,
                                    DaemonSet probe-worker-node (slot dir + image pre-pull), values for the pod template (read by the fixture)
deploy/probe-worker/pod-template.yaml   the per-source Pod template (rendered by tests/cycle12/fixture; cycle 13's operator reuses it)
tests/cycle12/                      fixture/, generators/, shadow collector CronJob, gates (section 11)
```

**Image** (alarm-service recipe): `FROM si-media-base@sha256:653a128d...`; `pip install -c constraints.txt ./baseline` (`git archive 1eab3b9`) plus `./probe_worker`; uid 10001; `ENV PYTHONDONTWRITEBYTECODE=1`; `ENTRYPOINT ["/usr/bin/tini", "--"]`; `CMD ["python", "-m", "probe_worker", "run"]`. tini (present in the base) reaps orphaned `ffmpeg`/`srt-live-transmit`/`ristreceiver` grandchildren and forwards SIGTERM. Tag `1.0.0-<sha7>`; ECR repository `streaminsight/probe-worker`.

### 2.1 Process tree and threads

```
PID 1  tini
PID 2  python -m probe_worker run          supervisor process
         main thread        : signal handling, watchdog
         ProcessWorker      : legacy supervisor thread (spawns the child, reads its events, calls ProbeStore.*)
         bus thread         : asyncio loop: NATS connection, publisher queue, KV puts, command subscription
         command pool (4)   : blocking command calls (ProcessWorker._call holds rpc_lock, as in legacy)
PID n  python (spawn) probe_worker.child.main -> receiver._receiver_main -> StreamWorker (+ srt-live-transmit | ristreceiver | ffmpeg)
```

### 2.2 Configuration (env, from the template and the `probe-worker-settings` ConfigMap)

| Env | Default | Meaning |
|---|---|---|
| `PROBE_SPEC_FILE` | `/etc/si-probe/spec.json` | downward API copy of the CR spec |
| `PROBE_SOURCE_NAME` | from annotation `streaminsight.io/source-name` (downward API env) | CR name; KV key and log field |
| `POD_NAME`, `POD_UID`, `NODE_NAME` | downward API | envelope fields |
| `PROBE_SHADOW` | `true` | section 0; cycle 13 sets it per source |
| `PROBE_ACTIVE` | `true` | make-before-break flag (cycle 13); only an active probe subscribes to commands and publishes alarms |
| `PROBE_NATS_URL` | `nats://nats.streaminsight-data.svc:4222` | |
| `PROBE_STATE_INTERVAL_S` | `2` | KV put period (and on status/recording/trigger changes) |
| `PROBE_RCVBUF_BYTES` | `134217728` | = legacy `rcvbuf_bytes` (`deploy/legacy-core/values.yaml`) |
| `PROBE_MAX_CAPTURE_BYTES` | unset -> `DEFAULT_MAX_RECORD_BYTES` (50 GiB) | = legacy (production has no `max_capture_bytes`, plan D5) |
| `PROBE_SRT_RECEIVER` | `auto` | = legacy `srt_receiver` |
| `PROBE_CAPTURE_DIR` | `/var/lib/streamscope/captures` | same absolute path as legacy-core |
| `PROBE_THUMBNAIL_SLOTS` | `4` | must equal the slot files on the node |
| `PROBE_TS_ANALYSIS_URL` | `http://ts-analysis-api.streaminsight-ingest.svc` | `POST /v1/analyses`; empty: auto-analysis off (`analysis_error` recorded) |
| `PROBE_CATALOG_URL` | `http://media-catalog-api.streaminsight-ingest.svc` | `PUT /v1/files/meta` |
| `PROBE_RING_DIR` | `/var/lib/si-ring` | used only with `ringBuffer: disk` |
| `PROBE_BIND_GROUP_ADDRESS` | unset (use `spec.bindGroupAddress`) | test override |
| `PROBE_SUPERVISOR` | `process` | `inline` is the fallback mode (section 9.4); not built unless R2 fails |

The tester checks that `rcvbuf_bytes`, `max_capture_bytes` and `srt_receiver` in legacy-core's `config.json` equal these values. It prints **only these three keys**, inside the legacy pod.

`config.py` maps the spec with the copied `crmap` (`asdict(StreamConfig(**legacy_dict))`), then sets `passphrase` from the file when `passphraseSecretRef` is set. It strips one trailing newline, never more. A spec that does not map, a missing file, or `spec.enabled: false` is logged by **field name** and the process exits 2. The fixture never creates pods for disabled CRs; cycle 13 does the same.

## 3. NATS publisher

### 3.1 Subjects, rates and envelopes (plan 4.4 envelope)

| Subject | Stream | Rate per source | Size | `Nats-Msg-Id` |
|---|---|---|---|---|
| `si.v1.telemetry.sample.<source_id>` | TELEMETRY | 1 Hz, including the 0 b/s idle samples while reconnecting (`monitor.py:548`) | about 1.2 KB | `probe/<cr-name>/<boot>/s/<seq>` |
| `si.v1.telemetry.pid.<source_id>` | TELEMETRY | 1 per minute (`monitor.py:996-1005`) | 0.1-1 KB | `probe/<cr-name>/<boot>/p/<seq>` |
| `si.v1.alarm.raised` | EVENTS | event-driven; legacy's 10 s per-(code, pid) limit (`monitor.py:1229`) | about 0.6 KB | the envelope `id` (uuid4) |
| `si.v1.scte35.event` | EVENTS | event-driven | 0.5-3 KB | the envelope `id` (uuid4) |
| KV `SOURCE_STATE_SHADOW` / `SOURCE_STATE` key `<cr-name>` | KV | every 2 s and on change | 5-9 KB (staging), capped at 64 KiB | – |

`<source_id>` is the exact `spec.sourceId`, the same token the command subjects use (cycle 11 5.2: no `.`, `*`, `>` or whitespace). The ids in the subjects of `si.v1.alarm.raised` and `si.v1.scte35.event` are unchanged from cycles 7 and 8 (no id token).

Common `data` fields on every probe message: `origin` (`"probe"`; `"live"` for SCTE-35, as reserved by cycle 8), `shadow` (bool), `active` (bool), `pod`, `node`, `boot` (uuid4 per supervisor start), `producer` = `probe-worker@<VERSION>`.

Header on every message: `Si-Shadow: true|false`. A consumer can then drop shadow data without decoding JSON; the JSON flag stays the contract.

```json
{"schema":"si.telemetry.sample","v":1,"id":"<uuid4>","ts":<sample.sampled_at>,"source_id":"<id>","producer":"probe-worker@1.0.0",
 "data":{"origin":"probe","shadow":true,"active":true,"pod":"probe-ls-...","node":"tsanalyzer","boot":"<uuid4>","seq":<int>,
         "status":"running|connecting|reconnecting|failed|stopped",
         "row":{"ts":<f>,"bitrate_bps":<f>,"packets":<i>,"cc_errors":<i>,"tei_errors":<i>,"sync_errors":<i>,"rtp_loss":<i>,
                "pcr_interval_max_ms":<f|null>,
                "iat_jitter_ms":..,"iat_max_ms":..,"df_ms":..,"mlr_pps":..,"loss_ts_packets":..,"pcr_oj_ms":..,"pcr_ac_ns":..,
                "pcr_drift_ppm":..,"rtp_jitter_ms":..,"receiver_lag_ms":..,"sample_interval_s":..,"socket_drops":..,
                "socket_drops_total":..,"telemetry_drops":..,"receiver_cpu_percent":..,"receiver_rss_bytes":..},
         "srt":<sample.srt point or null>,
         "publisher_drops":<int>}}
```

- `row` is exactly `Store.metric`'s projection: the 9 fixed columns plus `NETWORK_COLUMNS`, each taken as `sample.get(c, network.get(c))` (`store.py:100-121`). A metrics writer reproduces legacy rows by inserting `row` unchanged. The counters are cumulative since receiver start, as legacy stores them.
- `srt` is the point `Store.srt_metric` aggregates per minute (`store.py:155-172`). metrics-service applies that same aggregation; probes send no separate `si.v1.telemetry.srt` message. The bridge's closed-minute rows on `si.v1.telemetry.srt` (cycle 7 section 6) are legacy-origin only.
- `pid`: `data = {..common.., "ts": <f>, "rates": {"<pid>": <bps>}}` (`Store.pid_metrics`).
- `alarm.raised`: the cycle 7 schema without `legacy_id`: `data = {..common.., "priority", "code", "message", "pid", "value", "acknowledged": 0}`. Envelope `ts` = the child's `timestamp` (`receiver.py:56`), or `time.time()` for the supervisor's `RECEIVER_RESTART`, as `Store.alarm` does. alarm-service 1.0.0 already dedupes probe alarms by event id and counts shadow ones without storing them (cycle 7 notes item 8).
- `scte35.event`: `data = {..common.., "origin": "live", "event": <event with timestamp>}` (cycle 8 section 3). scte35-service skips shadow events.
- Only an **active** probe publishes alarms and SCTE-35 (plan 5.5). Telemetry and KV are published by every pod; consumers dedupe by `active` (cycle 13).

### 3.2 KV state value

The value is `ProcessWorker.state()`, which is exactly one `/api/status` item (`receiver.py:228-241`; it includes `public_config`, so **no passphrase**). The probe adds `{"pod","node","boot","shadow","active","published_at","engine_hint":"probe"}`. Above 64 KiB (MPTS with many PIDs), `metrics.pid_packets`, `metrics.pes_timing` and `pid_names` are dropped and `"truncated": true` is set. A graceful stop writes a final value with `status: "stopped"`. Consumers: cycle 13 (make-before-break waits for `status == "running"`), cycle 10 (input-down watch, primary bucket only), and cycle 15 (`/api/status` composition, primary bucket).

### 3.3 Delivery and back-pressure

- `ProbeStore` methods are called on the legacy supervisor thread. They **never block**: they put into bounded queues that the bus thread drains.
  - samples and pid: 120 entries; drop oldest;
  - alarms and SCTE-35: 10,000 entries; drop oldest.
  - Drops count in `publisher_drops` (in the next sample) and in the log.
- A blocked publisher must never back up the child's pipe. Today a slow SQLite commit does exactly that (`receiver.py:99`, plan 4.3).
- Publish: `js.publish` with `Nats-Msg-Id` and a 5 s ack wait, at most 64 in flight. A failed or timed-out ack is retried with the same id (the stream's 2-minute dupe window makes the retry idempotent) until the message is older than 90 s; then it is dropped and counted.
- Connection: `max_reconnect_attempts=-1`, `reconnect_time_wait=1`, **`ping_interval=10`, `max_outstanding_pings=2`**, so a dead (blackholed) connection is detected within about 30 s. nats-py defaults to 120 s / 2 [unverified for the pinned nats-py version; unit test on the client options].
- **Reception never depends on NATS**: the supervisor starts the receiver before NATS connects, and an outage only fills the queues.

### 3.4 Stream sizing

| Stream | Probe load at 13 shadow sources | At 235 sources (cycle 14) | Change in this cycle |
|---|---|---|---|
| TELEMETRY (2 h, 2 GiB, discard old) | 13 x 1.25 KB/s x 7,200 s = **about 117 MB** (about 234 MB once cycle 9's bridge also publishes legacy rows) | about 2.1 GB: 2 GiB holds about 229 sources for 2 h. Above that, retention shortens (discard old), which is acceptable because the metrics writer lags under 5 s | **none** (snippet note for cycle 14) |
| EVENTS (7 d, 768 MiB) | shadow alarms equal legacy's rate: about 10k/day x 0.6 KB = 6 MB/day, 42 MB/7 d; SCTE-35 small | | none |
| KV `SOURCE_STATE_SHADOW` | 13 x 9 KB, history 1 | 2 MB, at 235 x 0.5 puts/s = 1.1 MB/s file writes [cycle 14 measures] | **new bucket** (section 13) |

## 4. NATS command handler (matches `probe-cmd.schema.json` exactly)

- Subscription: `si.v1.probe.cmd.<source_id>.*`, a plain subscription (no queue group), **only while `PROBE_ACTIVE=true`**.
  - Before subscribing, the probe sends one `state` request with a 1 s timeout on its own subject. If anybody answers, a second active pod exists: the probe logs `cmd.duplicate_responder`, does not subscribe, and retries every 30 s. This is a safety net only; uniqueness is the fixture's (later the operator's) job.
- Request: the JSON must be `{"v": 1, "args": {object}}`, otherwise the reply is `{"ok":false,"status":400,"error":"invalid probe command"}`. An unknown verb gets `{"ok":false,"status":404,"error":"unknown probe command"}`. The deadline is `now + Si-Timeout-Ms` (default: the verb timeout below). A reply that would arrive more than 0.5 s after the deadline is not sent (the gateway has already answered 400 `receiver command timed out`); it is logged as `cmd.late`.
- Each request runs on the command pool. `ProcessWorker._call` keeps legacy's `rpc_lock` and its 70 s timeout, which terminates a hung receiver as legacy does.
- Exceptions -> reply, with handler semantics equal to `app.py`:
  - `ValueError`, `OSError`, `RuntimeError`, `KeyError`, `TypeError`: `{"ok":false,"status":400,"error":str(exc)}`. For example `receiver is starting or restarting; retry shortly` and `receiver command timed out` come from `_call`, and `input is not running` and `a recording is already running on this input` from `StreamWorker`.
  - anything else: status 500 `internal error`, logged by exception type.

| Verb | Args (schema) | Call | Reply `result` (JSON) | Gateway HTTP |
|---|---|---|---|---|
| `thumbnail` | `{}` | `ProbeManager.thumbnail(id)` -> `(profile, image)` (`monitor.py:2161`) | **image**: binary reply, headers `Si-Content-Type: image/jpeg`, `Si-Status: 200`, `Si-Header-X-Thumbnail-Age: str(profile.get("age_s",0) or 0)`, `Si-Header-X-Thumbnail-Program: str(profile.get("program",""))`, `Si-Header-X-Thumbnail-PID: str(profile.get("pid",""))` (the values of `app.py:194-205`); **no image**: `{"ok":true,"result":profile}`. An image larger than `max_payload - 8 KiB` (server `INFO`) gives `{"ok":false,"status":500,"error":"thumbnail too large"}` | 200 image / 200 or 202 JSON by `eligible` |
| `pidstats` | `{seconds}` (10..3600; clamped by the gateway) | `pid_stats(id, seconds)` | legacy dict | 200 |
| `capture` | `{meta, analyze}` | `path = capture_buffer(id, meta)`; `aid = analyze_async(path) if analyze else None` | `{"path": str(path), "analysis_id": aid}` (`app.py:395-403`) | 201 |
| `record_start` | `{duration_s, include_buffer, analyze, meta}` | `start_recording(id, duration_s, include_buffer, analyze, meta)` | `recording_state()` | 202 |
| `record_stop` | `{}` | `stop_recording(id)` | `last_recording` | 200 |
| `trigger_arm` | `{spec}` (the whole HTTP body) | `arm_trigger(id, spec)` (strips `meta` into `trigger_meta`, `monitor.py:2106-2116`) | trigger state | 201 |
| `trigger_disarm` | `{}` | `disarm_trigger(id)` | the value the gateway wraps as `{"trigger": ...}` | 200 |
| `bitrate_history` | `{seconds}` | `worker.bitrate_history(seconds)` (raw live slice) | legacy dict | `/v1/probe` only |
| `srt_report` | `{}` | `worker.srt_report()` | legacy dict | `/v1/probe` only |
| `clear_history` | `{}` | `worker.clear_history()` | `{"deleted": {}}` (the probe holds no tables; its live history and alarm rate limits are cleared, `monitor.py:1090`) | registry fan-out |
| `in_use` | `{path}` | `worker.capture_in_use(path)` | `{"in_use": bool, "reason": "stop the active recording before deleting it"}` when in use, else `{"in_use": false, "reason": ""}` (text of `monitor.py:2287`) | probe-gateway `/v1/in-use` (section 7) |
| `state` | `{}` | `worker.state()` | the KV value | internal |

**Capture metadata** follows `MonitorManager` exactly: `clean_capture_meta(meta)` plus `source = "Rolling buffer snapshot of input <label>"` / `"Live recording of input <label>"` (`monitor.py:2069-2083`), and for triggered recordings `ProcessWorker._describe_trigger_recording` (`receiver.py:391-412`).

`ProbeStore.set_capture_meta(path, title, reference, description, source)` -> `PUT PROBE_CATALOG_URL/v1/files/meta` (2 s timeout). As in legacy, a metadata failure must not fail the capture:
- the supervisor's trigger path stores the error in `telemetry_error`, as legacy does;
- the command path logs `meta.write_failed`, still answers with the capture result, and counts `probe_meta_failures`.

This is a deviation: legacy's synchronous SQLite write cannot fail this way.

**`analyze_async(path)`** -> `POST PROBE_TS_ANALYSIS_URL/v1/analyses {"path": str(path)}` (3 s timeout) -> `int(id)`. On failure, `capture` answers `analysis_id: null`. For recordings, `_finish_recording` already records `analysis_error` (`monitor.py:1377-1381`). `_event("analyze")` calls `on_recording_done` on the supervisor thread, so the 3 s bound keeps it far below the 15 s heartbeat timeout.

## 5. Ring buffer: memory and the new `disk` option

| | `memory` (default) | `disk` |
|---|---|---|
| Where the data lives | `deque[(stamp, bytes)]` in the receiver (`monitor.py:427`) | `DiskRing`: an index `deque[(stamp, segment, offset, length)]` in memory, data in 4 s append-only segment files in `emptyDir` `/var/lib/si-ring` |
| Memory at 20 Mb/s, 60 s | about 150 MiB | about 11 MiB index (about 1,900 datagrams/s x 60 s x about 100 B) [estimate; gate D1 measures] |
| Disk | 0 | `capture_seconds x bitrate / 8` + one segment; `emptyDir.sizeLimit = 1.25 x that + 64 MiB` (kubelet evicts the pod above it) |
| Code | unchanged | `DiskRingStreamWorker(StreamWorker)`: `__init__` calls super and then `self.ring = DiskRing(dir)`. `DiskRing` implements exactly what the baseline uses: `append((t, raw))`, `popleft()`, `__bool__`, `__len__`, `__getitem__` for 0 and -1 (returns `(t, bytes)`), and `__iter__` (yields `(t, bytes)` read with `pread`). The consumers are `_receive` (`monitor.py:857-866`), `capture`, `start_recording` preroll, `_make_thumbnail` and `state` (`buffer_seconds`). A segment file is unlinked once its last entry is popped |
| Locking | `StreamWorker.lock` (unchanged callers) | the same lock; `DiskRing` adds none |

The child wrapper selects the class: `if spec.ringBuffer == "disk": monitor.StreamWorker = DiskRingStreamWorker` before calling `receiver._receiver_main`. The rebinding happens in the spawned child only: it is a fresh interpreter, and `_receiver_main` looks up `monitor.StreamWorker` at call time (`receiver.py:102`).

`ProcessWorker.run` spawns `target=_receiver_main` by global name (`receiver.py:300`). The supervisor therefore sets `receiver._receiver_main = probe_worker.child.main` before starting the worker. Spawn pickles the wrapper by its own qualified name, so the child imports `probe_worker.child` [the coder confirms with a unit test that spawns a child]. `child.main` has the same signature and calls the original.

**Node rule**: on this node (`emptyDir` on the 54 GB root disk, plan 6.4) `disk` is used only for the synthetic source `c12-synth-srt` in gate D1. The fixture refuses `disk` on any other source unless `--allow-disk-ring` is set.

## 6. Networking

### 6.1 Classes and pod networking

| Class (fixture) | Inputs (staging) | Pod network | Node selection | Ports |
|---|---|---|---|---|
| `multicast-host` | sports1, euronews, hbo, la, SPORTS2, tsn (`udp://` Class D, `interface: bond0`) | `hostNetwork: true`, `dnsPolicy: ClusterFirstWithHostNet` | `nodeSelector: {streaminsight.io/multicast: "true", streaminsight.io/if-media: <spec.interface>}` (`bond0`) | **no `containerPort`** (plan 8.3: with hostNetwork it would become a hostPort, and the scheduler's NodePorts filter would refuse a second pod on the same group port). The socket binds the group port with `SO_REUSEADDR`, as legacy-core does on the same node, and `IP_MULTICAST_ALL=0` keeps each socket to its own group (`monitor.py:460-466`). Legacy-core and the probe both receive copies |
| `cni` | 6 SRT callers + RIST-TEST caller | normal pod network (flannel); egress SNATs to the node IP | any node (`nodeSelector` none) | none inbound. `ristreceiver` forwards to `127.0.0.1:<ephemeral>` inside the pod netns (`monitor.py:728`) |
| `listener-host` | none (refused by the fixture) | | | cycle 13 |

`interface_address(spec.interface)` (`monitor.py:375`) resolves `bond0` to `203.0.113.28` in the host netns of a `multicast-host` pod. In a `cni` pod no NIC named `bond0` exists, and that is why multicast never runs as `cni`. A wrong interface fails with legacy's text `interface 'x' has no IPv4 address` (`INPUT_FAILED` alarm).

**NIC placement**: `bond0` is 10 Gb/s active-backup (cycle 0). 6 inputs, about 142 Mb/s, are each received twice by the kernel (legacy + probe) from one wire copy. The cost is softirq copy CPU, not NIC bandwidth. The SRT/RIST probes add about 112 Mb/s of new inbound traffic from the sources (section 8.2).

**RIST in `cni`** [unverified]: the RIST caller's return path depends on conntrack for UDP through flannel SNAT. If gate S3 shows `ristreceiver` cannot connect from the pod network, the fixture value `rist.hostNetwork=true` moves RIST callers to the host netns with no other change. This is a fixture/operator class rule, not code.

### 6.2 Receive buffers

`rmem_max` is 134217728 (cycle 0), so `SO_RCVBUF` 128 MiB is granted as 256 MiB (`rcvbuf_bytes` in state). `rmem_max` is a host sysctl, but it also governs pod network namespaces for `cni` pods [unverified for this kernel; gate R1 reads `rcvbuf_bytes` from a `cni` RIST probe; `ristreceiver`'s loopback socket uses the same request]. It matters little there: the loopback path has no NIC bursts.

### 6.3 `bindGroupAddress`

`udp_bind.run_udp` is a copy of `StreamWorker._run_udp` (`monitor.py:454-508`) with one change: `sock.bind((parsed.hostname if is_multicast and BIND_GROUP else "", parsed.port))`. A unit test compares the AST of the copy with the baseline and allows exactly that node to differ. Default off. In this cycle it is used only with `PROBE_BIND_GROUP_ADDRESS=true` on one real multicast probe in gate N2 (a probe-side change, invisible to the source and to legacy). Cycle 14 measures it at density.

## 7. probe-gateway 1.1.0 (F-G1 fix and the in-use checker)

**F-G1, expected behaviour (normative).**

| Bus condition | Expected answer | Bound |
|---|---|---|
| Client not connected (closed, reconnecting, connection refused, DNS failure) | **503** `{"error":"probe command bus is unavailable; try again"}` | **< 100 ms** after the request arrives. Check `nc.is_connected` before publishing: nats-py buffers publishes while reconnecting, so a request would otherwise wait for its timeout |
| Connected per the client, but the server does not answer (blackhole) and **no** reply came | On `BusTimeout`, do one `await nc.flush(timeout=1)` (a PING/PONG round trip). If it fails: **503** with the text above. If it succeeds: the probe is slow, so **400** `receiver command timed out` (legacy text) | the verb timeout + at most 1 s (thumbnail: 6 s, not 13 s) |
| Blackhole lasting longer than detection | `ping_interval=10`, `max_outstanding_pings=2`: the client marks the connection stale within about 30 s, then the first row applies | |
| No responders (server status 503) | unchanged: 400 `receiver is starting or restarting; retry shortly`, < 100 ms | |
| `/readyz` | unchanged: it does not depend on NATS (legacy-engine traffic must keep flowing) | |

Metric `gateway_nats_total{outcome="bus_down"}` counts both 503 paths. A unit test covers each row with the fake connection; cluster test G7 is repeated with the NetworkPolicy blackhole (gate F1).

**In-use checker** `GET /v1/in-use?path=<absolute path>` (cycle 5 contract `{"in_use", "reason"}`):
1. Take the file name. Candidate CRs are those with `engine=probe` whose `sourceId` is a prefix of the name followed by `-YYYYmmdd-HHMMSS-` (`monitor.py:1238, 1302-1309`). The longest match wins.
2. No candidate: `{"in_use": false, "reason": ""}`.
3. Otherwise NATS `in_use {path}` (2 s). Errors map as: no responders -> `{"in_use": false}` (no running probe can be writing it); timeout or bus down -> **503**, which makes media-catalog answer 503 `<host> is unavailable; try again` (cycle 5 2.5).

The deployer appends `http://probe-gateway.streaminsight-staging.svc` to media-catalog's `CAT_INUSE_URLS` (values only, no media-catalog code change).

`/v1/in-use` is internal: probe-gateway's HTTPRoute matches only `/v1/probe`, `/api/streams` GET/HEAD and the capture paths, so it is **not routed**. Version 1.1.0 is additive (N-1 safe).

## 8. Shadow mode alongside legacy-core

### 8.1 What runs

13 probe pods (one per CR, all `shadow=true`, `engine=legacy` except during the command gates) next to the unchanged legacy-core. Legacy-core is **not** restarted, reconfigured or told about the probes. The follower keeps mirroring legacy's config into the CRs. The fixture (section 9) recreates a probe pod if the CR spec changes, which should not happen in this cycle.

### 8.2 Per input type

| Type | Second receiver acceptable? | Caveats |
|---|---|---|
| UDP multicast (6) | yes: two sockets on one host join the same group; the switch sends one copy per port (IGMP membership is per host) | zero load on the source or the network. Both receivers see identical packets, so error counts must be **exactly** equal |
| SRT caller (6) | the user confirmed the SRT sources accept multiple connections (plan 12.1) | the probe is the **third** concurrent caller per source (production host, staging legacy-core, probe), so about 120 Mb/s more is sent **from the production sources**. Each caller is an independent SRT session: retransmits, drops and reconnects can differ legitimately. Staging uses srt 1.5.4, production 1.4.4 (cycle 0) |
| RIST caller (1) | staging legacy-core already connects in parallel with production, so the sender accepts at least 2 | **a third receiver is unconfirmed**: open question 2 |
| SRT/RIST listener, UDP push | none in staging | not in this cycle |

### 8.3 Rules for production safety (forbidden actions in section 11.3)

- Probes use **exactly the CR URLs**, which are the staging config, which equals production's input list. No other address on a production network is contacted. One connection per source per probe.
- Synthetic test sources are **in-cluster generators only** (section 11.1). Nothing is ever sent onto `bond0`/the media VLAN.
- **Bring-up order** (gate SH0):
  1. the 6 multicast probes;
  2. one SRT probe;
  3. a 15-minute check of the production host, **read-only** (`GET http://192.0.2.159/api/status`: reconnect counters and errors of that input before and after, compared with the same input on staging legacy);
  4. then the other SRT probes one by one at 5-minute spacing;
  5. RIST last, only after open question 2 is answered.
- If production shows a new `INPUT_RECONNECT`/`NO_SIGNAL` on an input within 5 minutes of its probe starting, delete that probe pod at once and stop the bring-up.

### 8.4 Engine flip (commands to the probe) and rollback

- Flip: `kubectl -n streaminsight-ingest annotate livesource <cr> streaminsight.io/engine=probe --overwrite`.
  - The probe-gateway's watch picks it up within about 1 s (cycle 11 G7).
  - The follower skips `engine=probe` CRs (cycle 11 notes 3).
  - Legacy keeps running the input and keeps being the telemetry record.
- Allowed on: `c12-synth-srt` (always `probe`), **one** multicast input (`la`, 10 Mb/s) and **one** SRT input (`SPORTS1-VVC`, 6 Mb/s), for the command gates only. Each flip lasts at most 2 h, and the flip back is the last step of every command test.
- Preconditions, checked from staging `/api/status`, read-only: no recording running and no trigger armed on legacy for that source. The UI must not be used on that source while it is flipped.
- **Rollback**: `streaminsight.io/engine=legacy`. Commands return to legacy-core within about 1 s. The follower resumes mirroring at its next pass; nothing in legacy changed, so there is no drift.
  - A probe recording still running at the flip back keeps running in the probe until its duration ends, and its file stays valid.
  - The test stops it before flipping (`record_stop` through `/v1/probe`).
- Telemetry is not affected by the flip (`shadow` stays true).

## 9. Pods: the test fixture, template, restart and resources

### 9.1 Fixture (`tests/cycle12/fixture/`)

`fixture.py apply|delete|status [--only <cr>...] [--allow-disk-ring]`:
1. `kubectl get livesources -n streaminsight-ingest -o json`; skip `enabled: false`; class per section 6.1. Listener mode and unicast UDP are refused with a message.
2. Render `deploy/probe-worker/pod-template.yaml` (below) with:
   - name `probe-<cr-name>` (at most 60 characters);
   - annotation `streaminsight.io/spec` = compact JSON of `.spec`, plus `streaminsight.io/spec-generation` = the CR's `metadata.generation`;
   - requests from section 9.3;
   - ownerReference to the CR (`controller: false`, `blockOwnerDeletion: false`), so deleting a CR deletes its pod.
3. `kubectl apply --server-side --field-manager=cycle12-fixture`. Apply is idempotent; if the spec generation changed, the pod is deleted and recreated, because pod specs are immutable.
4. `status`: pod phase, restarts, KV entry age and `status` per source.

Cycle 13's operator replaces the fixture. It uses the same template, annotations and env, so the probe does not change.

### 9.2 Pod template (normative fields)

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: probe-<cr-name>
  namespace: streaminsight-ingest
  labels: {app.kubernetes.io/name: probe-worker, app.kubernetes.io/version: <ver>, streaminsight.io/source-key: <h10>,
           streaminsight.io/probe-class: multicast-host|cni, streaminsight.io/fixture: cycle12}
  annotations: {streaminsight.io/spec: '<json>', streaminsight.io/source-name: <cr-name>, streaminsight.io/spec-generation: "<n>"}
  ownerReferences: [{apiVersion: streaminsight.io/v1alpha1, kind: LiveSource, name: <cr-name>, uid: <uid>, controller: false, blockOwnerDeletion: false}]
spec:
  restartPolicy: Always
  priorityClassName: si-probe
  terminationGracePeriodSeconds: 90                      # D4
  automountServiceAccountToken: false
  serviceAccountName: probe-worker                       # no Role, no RoleBinding
  enableServiceLinks: false                              # no env vars for every Service in the namespace
  hostNetwork: true                                      # multicast-host only
  dnsPolicy: ClusterFirstWithHostNet                     # multicast-host only
  nodeSelector: {streaminsight.io/multicast: "true", streaminsight.io/if-media: bond0}   # multicast-host only
  tolerations: [{key: node.kubernetes.io/unreachable, operator: Exists, effect: NoExecute, tolerationSeconds: 30},
                {key: node.kubernetes.io/not-ready,  operator: Exists, effect: NoExecute, tolerationSeconds: 30}]   # plan 5.6
  securityContext: {runAsUser: 10001, runAsGroup: 10001, fsGroup: 10001, runAsNonRoot: true,
                    seccompProfile: {type: RuntimeDefault}, appArmorProfile: {type: Unconfined}}               # Unconfined: k3s value
  containers:
    - name: probe
      image: <ecr>/streaminsight/probe-worker:1.0.0-<sha7>
      envFrom: [{configMapRef: {name: probe-worker-settings}}]
      env:
        - {name: PROBE_SOURCE_NAME, valueFrom: {fieldRef: {fieldPath: "metadata.annotations['streaminsight.io/source-name']"}}}
        - {name: POD_NAME, valueFrom: {fieldRef: {fieldPath: metadata.name}}}
        - {name: POD_UID,  valueFrom: {fieldRef: {fieldPath: metadata.uid}}}
        - {name: NODE_NAME, valueFrom: {fieldRef: {fieldPath: spec.nodeName}}}
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
      resources: {requests: {cpu: <section 9.3>, memory: <section 9.3>}, limits: {memory: <section 9.3>}}   # no CPU limit (plan 5.4)
      livenessProbe:
        exec: {command: ["/bin/sh", "-c", "test $(( $(date +%s) - $(stat -c %Y /run/si-probe/heartbeat) )) -lt 60"]}
        initialDelaySeconds: 30
        periodSeconds: 30
        timeoutSeconds: 5
        failureThreshold: 2
      volumeMounts:
        - {name: config,   mountPath: /etc/si-probe, readOnly: true}
        - {name: captures, mountPath: /var/lib/streamscope/captures, subPath: captures}
        - {name: slots,    mountPath: /var/lib/streamscope/captures/.thumbnail-slots}
        - {name: run,      mountPath: /run/si-probe}
        - {name: tmp,      mountPath: /tmp}
        - {name: ring,     mountPath: /var/lib/si-ring}                   # disk ring only
  volumes:
    - name: config
      projected:
        defaultMode: 0440
        sources:
          - downwardAPI: {items: [{path: spec.json, fieldRef: {fieldPath: "metadata.annotations['streaminsight.io/spec']"}}]}
          - secret: {name: <passphraseSecretRef.name>, optional: false, items: [{key: passphrase, path: passphrase}]}   # only if set
    - {name: captures, persistentVolumeClaim: {claimName: si-media}}
    - {name: slots, hostPath: {path: /var/lib/streaminsight/thumbnail-slots, type: Directory}}   # created by probe-worker-node
    - {name: run, emptyDir: {medium: Memory, sizeLimit: 1Mi}}
    - {name: tmp, emptyDir: {sizeLimit: 64Mi}}
    - {name: ring, emptyDir: {sizeLimit: <1.25 x ring + 64Mi>}}          # disk ring only
```

- `hostPath` `type: Directory` (not `DirectoryOrCreate`): if the DaemonSet has not prepared the node, the pod fails visibly instead of getting a root-owned 0755 folder that uid 10001 cannot use.
- DaemonSet `probe-worker-node` (in `deploy/probe-worker`, on nodes labelled `streaminsight.io/multicast=true` or `streaminsight.io/probe=true`):
  - initContainer, as root with `CAP_CHOWN`/`CAP_FOWNER` only: `install -d -m 0777 /host/var/lib/streaminsight/thumbnail-slots`, then `touch` + `chmod 0666` of `slot-0..slot-(N-1)`;
  - main container: the probe image running `python -m probe_worker nodeprep --sleep`, which re-checks the slot files every 5 minutes, keeps the image present, requests 1m/16Mi, and runs as uid 10001.
- The namespace is PSA `privileged`, which allows hostPath and hostNetwork.
- `cni`-class SRT/RIST callers also need the slot directory, so the DaemonSet must cover every node that runs probes. In this cycle that is the single node.

### 9.3 Resource model (plan 5.4, plus the supervisor)

| Item | Request | Limit |
|---|---|---|
| CPU | `30m + 7m x Mb/s` | none |
| Memory | `100 MiB + captureSeconds x Mb/s / 8 MiB + 15 MiB (SRT/RIST tool) + 40 MiB (supervisor, new)` | request + 256 MiB (kernel receive queue) + 256 MiB (thumbnail decode) |

`expectedBitrateBps` is 0 on all 13 staging CRs, so the fixture uses `--bitrate-from-legacy`: it reads each input's current bitrate from staging `/api/status` (read-only) and rounds it up to 5 Mb/s, falling back to 20 Mb/s.

Resulting requests:

| Input | Rate used | CPU | Memory | Memory limit |
|---|---|---|---|---|
| tsn | 50 Mb/s | 380m | 530 MiB | 1042 MiB |
| SPORTS2 | 35 Mb/s | 275m | 403 MiB | |
| 20 Mb/s inputs (sports1, hbo, hallmark, apbio-tsoverhttp, NEWS1 x2, APBIO-vDCM) | 20 Mb/s | 170m | 305 MiB (UDP 290 MiB) | |
| euronews, la | 10 Mb/s | 100m | 215 MiB | |
| SPORTS1-VVC, RIST-TEST | 10 Mb/s (6 measured) | 100m | 230 MiB | |

Totals: about 2.4 CPU and 3.9 GiB requested. The node has about 78 CPU and 49 GiB free to request.

Cycle 13 defines the default for `expectedBitrateBps: 0` (operator value, default 20 Mb/s).

### 9.4 Restart behaviour (gate RS)

| Event | Who restarts | Alarm | Time to receiving again |
|---|---|---|---|
| Receiver child crash, hang (no events for 15 s) or receive loop stuck for more than 15 s | in-pod `ProcessWorker` (unchanged): back-off `min(2^failures, 30)` s, where `failures` resets after 60 s of running | `RECEIVER_RESTART` from the supervisor: legacy text `Receiver exited (<code>); <reason>; restarting. Live counters and buffers reset.` | 1-2 s for the first restart + connect time |
| Supervisor crash or kill, OOM kill of the container, watchdog exit | kubelet: the **first restart is immediate**; within 10 minutes of the previous one it waits 10 s, then 20 s, ... ([K8s pod lifecycle](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)) | at start, the marker `/run/si-probe/boot` exists (the Memory `emptyDir` outlives containers, not the pod). The probe publishes `RECEIVER_RESTART` priority 1: `Receiver exited (container restart <n>); <last reason from /run/si-probe/last-exit or "unexpected exit">; restarting. Live counters and buffers reset.` | about 3-6 s (tini + Python start, spawn, connect) [gate RS measures] |
| Pod deleted and recreated (fixture now, operator in cycle 13), node loss | fixture / operator | the KV entry of the previous pod (different `boot`) is younger than 60 s and its status is not `stopped` -> the same alarm with `(pod replaced)` | pod start + about 5 s |
| Graceful stop (SIGTERM: pod delete, rollout) | – | none: final KV value `stopped`, as a legacy config restart raises none | – |

SIGTERM handling:
1. `ProcessWorker.stop()` stops the receiver. A running recording is finished as `input stopped` and flushed (`monitor.py:982`, `receiver.py:173-176`).
2. Publish the final state.
3. Drain the publish queues for at most 20 s; `nc.drain()`.
4. Exit 0.

This stays within the 90 s grace.

The `inline` fallback (`PROBE_SUPERVISOR=inline`) runs `_receiver_main` in a child of PID 2 and restarts it with the same back-off, but without importing `ProcessWorker`. It is specified only as the escape route if R2 shows a supervisor RSS above 30 MiB. It is not built in this cycle unless that happens.

## 10. Resource re-sample (cycle 0 "2x CPU" finding)

Staging legacy-core, one sample on 2026-11-04 (`/api/status` `receiver_cpu_percent` and `receiver_rss_bytes` of each receiver child; `kubectl top` pod 2,626m / 2,803 MiB for all 13 inputs, including the main process and the SRT tools):

| Input | Mb/s | Receiver CPU | Model CPU | RSS | Model memory (100 + 60 x Mb/s / 8) |
|---|---|---|---|---|---|
| tsn (UDP) | 50 | 319m | 380m | 457 MiB | 475 MiB |
| SPORTS2 (UDP) | 32 | 299m | 254m | 311 MiB | 340 MiB |
| hallmark (SRT) | 20 | 160m | 170m | 233 MiB | 250 MiB |
| sports1 (UDP) | 20 | 199m | 170m | 219 MiB | 250 MiB |
| euronews (UDP) | 10 | 80m | 100m | 138 MiB | 175 MiB |
| SPORTS1-VVC (SRT) | 6 | 60m | 72m | 106 MiB | 145 MiB |
| all 13 | 254 | 2,016m (receivers) / 2,626m (pod) | 2,168m | 2.8 GiB (pod) | 3.2 GiB |

In this sample **the 2x CPU did not reproduce**: receivers are at 0.93x the model (pod total 1.21x, including the SRT tools and the main process). One sample is not a measurement. Gate R2 re-samples every 10 minutes for 24 h, on both legacy and the probes.

## 11. Tester plan (`tests/cycle12/`, harness from `tests/cycle11/common.sh`)

L = legacy-core Service, G = probe-gateway Service, W = gateway `192.0.2.105`, N = NATS (nats-box), P = the probe pod of a source.

### 11.1 Test-only generators (in-cluster, never on the media VLAN)

- `c12-gen-srt`: Deployment in `streaminsight-ingest`, probe image. `ffmpeg -re -f lavfi -i testsrc2=1280x720:25 -f lavfi -i sine -c:v libx264 -preset ultrafast -b:v 5M -c:a aac -f mpegts udp://127.0.0.1:5000` piped to `srt-live-transmit udp://:5000 "srt://:9000?mode=listener"`, behind ClusterIP Service `c12-gen-srt:9000/UDP`. About 1 core.
- `c12-gen-rist` (optional): the same with `ristsender`.
- Synthetic CR `c12-synth-srt` (`srt://c12-gen-srt.streaminsight-ingest.svc:9000`, engine `probe`), created directly with kubectl like cycle 11's `c11-fake`. The follower leaves `engine=probe` CRs alone. 99-cleanup deletes the CR, the pod (owner reference) and the generators.

### 11.2 Gates

**T0 Platform**: CRD accepts `spec.ringBuffer` (`memory|disk`) and `spec.bindGroupAddress`; the 13 CRs are unchanged (resourceVersion) after the CRD update; registry and gateway G2/G4 smoke is still equal (tolerant reader); KV `SOURCE_STATE_SHADOW` exists (history 1, max-age 30 s, 64 KiB values); PriorityClass `si-probe` exists; `probe-worker-node` has prepared the slot directory (mode 0777, 4 files 0666).

**U Unit (in the image)**:
- `ProbeManager` parity against a baseline `MonitorManager` with a stub worker: every verb, the answers and texts of section 4, and metadata `source` texts.
- Command decode and encode against `probe-cmd.schema.json` (byte copy test).
- Binary thumbnail headers equal `app.py`'s values.
- `ProbeStore` never blocks (queue full -> drop counters); publish retry with the same `Nats-Msg-Id`.
- `row` projection equal to `Store.metric`'s column values for 200 recorded samples.
- `DiskRing` behaves like a `deque` on a randomised operation sequence: capture bytes identical, preroll cutoff identical, `buffer_seconds` identical.
- AST identity of `udp_bind`.
- The spawn wrapper is used by the child.
- crmap copy equal on the cycle 11 corpus.
- Restart detector cases (marker, KV young/old/stopped).
- probe-gateway 1.1.0: the F-G1 rows of section 7 and `/v1/in-use` prefix matching (ids containing `-`, longest match).

**R1 Bring-up and socket evidence** (after SH0):
- 13 pods Running, 0 restarts.
- Per probe from KV: `status: running`; `timestamp_source == "kernel"` for the 6 multicast probes; `rcvbuf_bytes == 268435456` on the multicast probes; RIST probe receiving.
- `/proc/<pid>/status` of the probe shows `CapEff: 0000000000000000`.
- No AppArmor `DENIED` lines for `comm=python|ffmpeg|srt-live-transmit|ristreceiver` from probe pods.

**SH Shadow 24 h on all 13 inputs**: a `cycle12-shadow` hourly CronJob (cycle 7 soak pattern, results in ConfigMap `cycle12-shadow-results`).
- **Collection, every hour**:
  - **P**: TELEMETRY `si.v1.telemetry.sample.>` and EVENTS `si.v1.alarm.raised` filtered by `data.origin=="probe"`, for the previous hour (the 2 h retention covers it), with an ordered consumer by start time.
  - **L**: `GET L/api/metrics?stream_id=<id>&since=<t>&limit=5000`, paged by `since`, and alarms from L's `/api/alarms/list` for the same hour; `GET L/api/streams/<id>/srt` (minute rows) and P's `srt` points.
- **Criteria** (per source, over the 24 h and per hour):
  1. **Bitrate**: `|mean_P - mean_L| / mean_L < 0.1%` over the 24 h, with means over the aligned set of 1 s timestamps (nearest within 0.5 s). Seconds inside reconnect windows of either side are excluded from both.
  2. **CC / TEI / sync errors**: per-hour deltas of the cumulative counters (resets at restarts handled). **Multicast: exactly equal.** SRT/RIST: equal outside windows where either side has `SRT_DROPPED`, `RIST_LOST`, `INPUT_RECONNECT` or `NO_SIGNAL` within ±5 s. Every excluded window is listed in the report with its transport alarm. These are independent sessions; the exclusion is the documented rule, not a tolerance.
  3. **Alarm codes**: the multiset of codes per (source, hour) is equal under the same SRT/RIST exclusion. `RECEIVER_RESTART` must be 0 on both sides (no kill tests inside the 24 h window).
  4. **0 socket drops** on every probe: `socket_drops_total` stays 0, and there is no `RECEIVER_DROPS`.
  5. **SRT stats** per minute, RTT, loss and retransmits: within **5% or an absolute floor** (RTT 0.2 ms; counters 2 packets per hour), whichever is larger. RTT here is about 0.15 ms on a LAN, so 5% alone (7 µs) would measure the veth path, not the probe. The floor is a design decision; the report shows both numbers.
- **Telemetry health**: `publisher_drops == 0`, TELEMETRY used bytes below 300 MB, KV entries never older than 6 s.

**C Commands via the gateway** (W, for `c12-synth-srt` and, for at most 2 h each, `la` and `SPORTS1-VVC` flipped to `probe`; preconditions of 8.4):
- thumbnail: image plus 3 headers, 202 while pending, `X-SI-Upstream: probe`;
- pidstats;
- buffer capture: 201 `{path, analysis_id}`; the file exists at the same absolute path on `si-media`, is readable by media-inspector, and has a ts-analysis row; metadata in the catalog (`source` text when media-catalog 1.1.0 is deployed);
- record 30 s + stop; `include_buffer`;
- trigger arm (`alarm` + `NO_SIGNAL` on the synthetic source, whose generator is scaled to 0 for 5 s): a triggered recording with metadata `Triggered capture (...) of input ...`; disarm;
- `DELETE /api/capture` of a file the probe is recording -> 400 `stop the active recording before deleting it` (in-use checker); after stop -> deleted;
- `/v1/probe/<id>/state`, `bitrate_history`, `srt_report`, `clear_history`;
- error texts: `input is not running` (generator down), `a recording is already running on this input`;
- byte comparison of the JSON bodies against the same command on L for a legacy-engine source of the same type (volatile fields ignored).
- Flip back; L answers again within 2 s.

**RS Restart** (synthetic source, then one real multicast probe; kills at least 10 minutes apart):
1. `kill -9` of the receiver child;
2. `kill -9` of the supervisor (PID 2);
3. memory OOM (scratch pod with a 150 MiB limit and a 60 s buffer at 20 Mb/s);
4. pod delete + fixture re-apply;
5. `kubectl delete pod` graceful (expect **no** alarm).

Each of 1-4: **receiving again (KV `running` and a sample with `bitrate_bps > 0`) within 20 s, and `RECEIVER_RESTART` published within 20 s.** Record the time per case. A second container kill within 10 minutes is recorded, but it is not a gate (kubelet back-off, 9.4).

**R2 Resources** (24 h, every 10 minutes, all 13):
- pod CPU (cgroup `cpu.stat` usage rate) and memory (`memory.current`, `memory.stat` `anon`, `sock`) per probe, against the section 9.3 request: **within 20%**;
- the same input on legacy (child `receiver_cpu_percent` + its SRT tool from `ps` inside the legacy pod): the probe CPU must be within 20% of legacy's;
- supervisor RSS reported separately (drives the `inline` decision, 9.4).

If the model is off by more than 20%, the tester reports corrected coefficients for plan 5.4 rather than failing the cycle (plan acceptance: "the model is updated if not").

**N Networking**:
- N1: a second multicast pod for the same group as an existing probe (scratch name) schedules (no hostPort conflict), and both receive.
- N2: `PROBE_BIND_GROUP_ADDRESS=true` on one real multicast probe: same counters as legacy for 1 h; `ss -ulpn` shows the group bound.
- N3: the `cni` RIST probe connects (else apply the `rist.hostNetwork` fallback and record it).

**D Disk ring**: D1 on `c12-synth-srt` with `ringBuffer: disk`, `captureSeconds: 30`. Capture size and duration within 2% of a memory-ring capture of the same source; trigger preroll works; RSS lower by about `30 x 5 Mb/s / 8`; segment files are deleted as they expire; the emptyDir never exceeds its sizeLimit.

**F Failure modes**:
- F1: probe-gateway 1.1.0 with NATS blackholed (NetworkPolicy on a scratch gateway) gives 503 per section 7 within the bounds; the probe keeps receiving with NATS blackholed for 5 minutes (KV/telemetry gap, `publisher_drops` counted, recovery within 30 s after unblock).
- F2: NATS server unreachable for the probe at pod start: receiving within 10 s anyway.
- F3: ts-analysis down: capture 201 with `analysis_id: null` within 4 s.
- F4: media-catalog down: capture succeeds; `probe_meta_failures` counted.
- F5: Secret-referencing synthetic CR with the Secret missing: pod `ContainerCreating`, event names the Secret, no passphrase anywhere. With the Secret (synthetic canary) present: the generator is set to that passphrase; the probe connects, and a cycle 11 G6-style leak scan of the probe logs, KV values, NATS capture, pod spec/annotations and Events finds 0 hits.

**G Gateway regression**: cycle 11 G4/G7 subsets with probe-gateway 1.1.0 (legacy-engine paths byte-equal; added p95 still at most 15 ms).

### 11.3 Forbidden actions (stop and ask)

- Restarting, upgrading, scaling or reconfiguring **legacy-core** (staging), or changing anything inside it. Reading `/api/*` and `kubectl exec` read-only commands (`ps`, reading the three settings keys) are allowed.
- Changing any setting of the 13 staging inputs (`config.json`, `POST /api/streams`, import/apply, enable/disable) or their CR specs. Allowed CR changes are limited to the engine annotation within 8.4.
- Any change on the production host 192.0.2.159. Only `GET /api/status` and `GET /api/inputs/export` are allowed, read-only.
- Sending anything onto `bond0`/the media VLAN; any synthetic source that points at a production address; more than one probe per real source.
- Starting the RIST shadow probe before open question 2 is answered.
- Enabling `ringBuffer: disk` on a real input.
- Running the 24 h shadow window while kill, OOM or flip tests run on real inputs (use the synthetic source, or run them outside the window).

## 12. Dependencies

- **Needs (hard)**:
  - cycle 0: NATS, namespaces, PSA privileged ingest, node labels `multicast`/`if-media`, `rmem_max`, AppArmor rule;
  - cycle 5 Step A: `si-media` with 0777 folders, legacy-core on `si-media`; done;
  - cycle 11: CRD, the 13 CRs, engine annotation, probe-gateway 1.0.0 contract, follower skipping `engine=probe`; deployed and TESTED;
  - cycle 6: ts-analysis `POST /v1/analyses`; deployed.
- **Needs (soft)**:
  - cycle 7 alarm-service: counts shadow alarms; not needed for the gates, which read EVENTS directly;
  - cycle 8 scte35-service: skips shadow events; coded, not deployed; not needed;
  - media-catalog 1.1.0 (`source` in `PUT /v1/files/meta`, additive): without it the probe capture metadata lacks only `source`.
- **Ordering**: probe-gateway 1.1.0 edits `services/probe-gateway`, which belongs to cycle 11. Cycle 11 must be closed (or the main session must hand the change to cycle 12) before the cycle 12 coder touches it (open question 1). Everything else is in `services/probe-worker/`, `deploy/probe-worker/`, `tests/cycle12/` and `docs/cycle12-*`.
- **Does not need**: cycles 9 (metrics) and 10 (notification). They consume this cycle's contracts later.
- **Needed by**:
  - cycle 13: pod template, annotations, env (`PROBE_SHADOW`, `PROBE_ACTIVE`), KV `status` for make-before-break, restart detection;
  - cycle 9: the telemetry contract in 3.1. The writer inserts `row` unchanged, aggregates `srt` like `Store.srt_metric`, skips `shadow`, and dedupes by `(source_id, ts)` with `active`;
  - cycles 10 and 15: KV `SOURCE_STATE` value shape (the primary bucket from cycle 13);
  - cycle 14: probe image, `bindGroupAddress`, disk ring, sizing numbers.

## 13. Snippets for shared files (applied by the main session; nothing here has been applied)

### 13.1 `deploy/platform/crds/livesources.streaminsight.io.yaml` (additive, `v1alpha1` unchanged)

Under `spec.versions[0].schema.openAPIV3Schema.properties.spec.properties`. There is **no schema default**, so existing CRs and the follower's server-side apply see no diff; absent means `memory` / false.

```yaml
                ringBuffer:       {type: string, enum: [memory, disk]}
                bindGroupAddress: {type: boolean}
```

Apply with `kubectl apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml`, then run T0 (13 resourceVersions unchanged).

### 13.2 `deploy/platform/nats/streams.yaml` (append to the bootstrap script)

```sh
              # Cycle 12: probe state in shadow mode (latest value per CR name). SOURCE_STATE (primary) is added by cycle 10/13.
              if nats $S kv info SOURCE_STATE_SHADOW >/dev/null 2>&1; then echo "SOURCE_STATE_SHADOW exists"; else
                nats $S kv add SOURCE_STATE_SHADOW --history 1 --ttl 30s --storage file --replicas 1 \
                  --max-bucket-size 64MiB --max-value-size 65536
              fi
              nats $S stream info KV_SOURCE_STATE_SHADOW >/dev/null
```

TELEMETRY and EVENTS: **no change**. Add this comment line above the TELEMETRY block: `# probe samples ~1.25 KB/s/source (cycle 12): 2 GiB holds 2 h for about 229 sources; revisit in cycle 14`.

### 13.3 `deploy/platform/priorityclasses.yaml` (new, cluster-scoped, applied by the main session)

```yaml
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata: {name: si-probe}
value: 100000
preemptionPolicy: PreemptLowerPriority
globalDefault: false
description: "StreamInsight live probe pods (one per source): above batch jobs, below system classes (plan 5.4, 10.3)"
```

### 13.4 Node labels / node settings

**None.** `streaminsight.io/multicast=true` and `streaminsight.io/if-media=bond0` exist. `streaminsight.io/listener` is not needed. The thumbnail slot directory is created by the `probe-worker-node` DaemonSet, not by node prep.

### 13.5 `deploy/README.md` new section 5.10

````markdown
### 5.10 Cycle 12: probe-worker (one source per pod, shadow mode)

Design `docs/design/cycle12-probe-worker.md`. Probe pods are created by the test fixture in this cycle (the operator comes in cycle 13). legacy-core is not touched.

```sh
# 1. platform (main session, serial): CRD additive fields, KV SOURCE_STATE_SHADOW, PriorityClass si-probe; then T0
kubectl apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml
kubectl apply -f deploy/platform/priorityclasses.yaml
kubectl -n streaminsight-data delete job nats-streams-bootstrap --ignore-not-found && kubectl apply -f deploy/platform/nats/streams.yaml
# 2. images: probe-worker 1.0.0, probe-gateway 1.1.0 (Kaniko, ECR repos streaminsight/probe-worker, streaminsight/probe-gateway)
# 3. shared objects (ServiceAccount without token, settings ConfigMap, DaemonSet probe-worker-node)
helm upgrade --install probe-worker deploy/probe-worker -n streaminsight-ingest --set image.tag=<tag> --set appArmorUnconfined=true
kubectl -n streaminsight-ingest rollout status ds/probe-worker-node
# 4. probe-gateway 1.1.0 (route unchanged), then media-catalog in-use checker (values only)
helm upgrade probe-gateway deploy/probe-gateway -n streaminsight-staging --reuse-values --set image.tag=<1.1.0 tag>
helm upgrade media-catalog deploy/media-catalog -n streaminsight-ingest --reuse-values \
  --set-json 'config.inUseUrls=["http://ts-analysis-api.streaminsight-ingest.svc.cluster.local","http://probe-gateway.streaminsight-staging.svc.cluster.local"]'
# 5. probes, in the SH0 order (multicast, one SRT, check production read-only, other SRT one by one; RIST only after approval)
python tests/cycle12/fixture/fixture.py apply --only ls-sports1-c8268a17f9 ...   # see tests/cycle12/README
# Rollback: flip engines back, then delete the probe pods (legacy-core is unaffected throughout)
kubectl -n streaminsight-ingest annotate livesource --all streaminsight.io/engine=legacy --overwrite   # only CRs flipped by the tests
python tests/cycle12/fixture/fixture.py delete      # = kubectl -n streaminsight-ingest delete pod -l streaminsight.io/fixture=cycle12
```
````

(`config.inUseUrls` is the media-catalog chart key behind `CAT_INUSE_URLS`; the live value on 2026-11-04 is `["http://ts-analysis-api.streaminsight-ingest.svc.cluster.local"]`, so the list keeps it and appends probe-gateway. The `annotate --all` line must be narrowed to the CRs the tests flipped: `c12-synth-srt` is deleted, and `la`/`SPORTS1-VVC` were already `legacy`.)

### 13.6 `docs/migration-plan.md` edits

1. Cycle 12 status line: `**Status: DESIGNED (2026-11-04).** Design docs/design/cycle12-probe-worker.md. Dependencies: cycles 0, 5 (Step A), 6, 11 (hard); 7, 8, media-catalog 1.1.0 (soft); not 9/10. probe-gateway 1.1.0 (F-G1 fix, /v1/in-use) is part of this cycle.`
2. Section 4.2 row 4 (probe-worker), "Publishes": replace `si.v1.telemetry.*` with `si.v1.telemetry.sample.<id>, si.v1.telemetry.pid.<id>`; replace `KV SOURCE_STATE` with `KV SOURCE_STATE (primary) / SOURCE_STATE_SHADOW (shadow), key = CR name`; mark `si.v1.capture.created` as `(reserved, not published: no consumer)`.
3. Section 5.4: add the row `Memory, supervisor process | 40 MiB | | in-pod ProcessWorker (two Python processes per pod); measured in cycle 12 R2`, and update the 20 Mb/s total to about 305 MiB / 820 MiB.
4. Section 5.6: "Liveness fails when the receive loop makes no progress for 15 s" becomes "the in-pod supervisor restarts the receiver after 15 s without progress (legacy); the container is restarted by an in-process watchdog (30 s) and an exec heartbeat backstop. There is no readiness probe: no Service selects probe pods."
5. Section 8.3 "Security" row: "probe pods drop all capabilities except `NET_RAW`" becomes "probe pods drop **all** capabilities (cycle 12 R1: kernel timestamps and drop counters need none)".
6. Section 10.3: "Probe liveness is receive-loop progress; probe readiness is process healthy" becomes the text of edit 4.
7. Cycle 0 "Deviations and findings": append "Re-sampled 2026-11-04 (cycle 12 design): receivers at 0.93x the CPU model, legacy-core pod 1.21x; the 2x was not reproduced in that sample; cycle 12 R2 measures over 24 h."
8. Cycle 9 scope: append "Probe telemetry contract: docs/design/cycle12-probe-worker.md 3.1 (insert `row`, aggregate `srt` like `Store.srt_metric`, skip `shadow`, dedupe by `(source_id, ts)` with `active`)."
9. Section 6.4 NATS table, TELEMETRY row: "about 1 KB/s per source" becomes "about 1.25 KB/s per source (row projection; the full sample is 3.4-7 KB and is not published)".
10. Appendix B: add [K8s pod lifecycle](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/), [K8s downward API](https://kubernetes.io/docs/concepts/workloads/pods/downward-api/), [K8s projected volumes](https://kubernetes.io/docs/concepts/storage/projected-volumes/), [NATS KV](https://docs.nats.io/nats-concepts/jetstream/key-value-store), [NATS ADR-8](https://github.com/nats-io/nats-architecture-and-design/blob/main/adr/ADR-8.md).

## 14. Rollback

- **Probes**: `fixture.py delete` (or delete by label). They hold no durable state. Captures they made stay on `si-media` and are listed and deletable like legacy's.
- **Commands**: engine annotation back to `legacy` (8.4).
- **probe-gateway**: `helm rollback probe-gateway` to 1.0.0 (N-1: 1.1.0 is additive). Remove the in-use URL from media-catalog first, or its deletes will get 404 from 1.0.0 and answer 503.
- **Platform**: the CRD fields stay (additive; never remove fields from a served version with data). The KV bucket can be deleted (`nats kv del SOURCE_STATE_SHADOW`). The PriorityClass stays.
- legacy-core is never part of a rollback, because it was never changed.

## 15. Risks

1. **Third connection to production SRT/RIST sources** (section 8.2): extra load on the sources and their uplinks, about 120 Mb/s. Mitigations: SH0 bring-up with read-only production checks and an immediate stop rule; RIST gated by open question 2.
2. **Supervisor overhead** (two interpreters per pod): about 40 MiB x 235 pods = 9 GiB per node at full density [estimate]. R2 measures it; the `inline` fallback exists.
3. **Passphrases on child command lines**: `srt-live-transmit` (URL), `ristreceiver -s` and `ffmpeg -passphrase` (`monitor.py:569, 590, 170`) put the passphrase in argv, which is readable from `/proc` inside the pod's PID namespace and by node root. Legacy has the same exposure (worse there: any local user on the production host can run `ps`). The probe does not use `hostPID`. A fix (libsrt config file, or the passphrase on stdin) would change legacy behaviour and is out of scope (open question 4).
4. **SRT/RIST error comparisons** are only meaningful outside transport events (independent sessions). The exclusion rule (11.2 SH) could hide a real analysis difference that coincides with a transport event. Mitigation: multicast is the exact-equality control for the analyzer, because it runs the same code on identical packets.
5. **RIST through flannel SNAT** [unverified]: fallback to hostNetwork (6.1).
6. **Liveness exec cost at density** (235 execs per 30 s per node): cycle 14 measures it; the watchdog alone is the fallback.
7. **KV write volume at scale**: 9 KB every 2 s per source is 1.1 MB/s at 235 sources. Fine for one node; at 5,000 sources it needs a trimmed value or a longer interval (cycle 14).
8. **Spawn-target rebinding** (`receiver._receiver_main = child.main`) relies on module-attribute lookup at call time and on pickling by qualified name. A unit test pins it; a future baseline that imports the name differently would break it, but such a baseline would need a new cycle anyway.
9. **A metadata write can fail where legacy's could not** (HTTP vs in-process SQLite): the capture still succeeds and the failure is counted.

## 16. Open questions for the user

1. **probe-gateway 1.1.0** (F-G1 fix and `/v1/in-use`) touches cycle 11's service. Should cycle 12 own it (default: yes, once cycle 11 is closed), or should the main session do it as a cycle 11 follow-up?
2. **RIST-TEST**: does the RIST sender accept a **third** concurrent receiver (production + staging legacy-core + probe)? Until answered, the RIST probe is not started and gate SH covers 12 of 13 inputs. Similarly, please confirm that a third SRT caller per source is acceptable to the source owners (the user confirmed "multiple connections"; this makes three).
3. **SRT stats tolerance**: accept "5% or an absolute floor (RTT 0.2 ms, 2 packets per hour)" (11.2 SH criterion 5)? The LAN RTT of about 0.15 ms makes a pure 5% gate measure pod-network jitter.
4. **Passphrases in argv** (risk 3): accept the legacy behaviour for now? Default: yes, with no staging input using a passphrase (cycle 11 F3).
5. Deviations from the plan: drop `NET_RAW` (8.3), no readiness probe and watchdog-based liveness (5.6/10.3), KV keyed by CR name with a separate shadow bucket, `si.v1.capture.created` not published. Default: accept all.

## 17. Findings for the main session

- **F12-1**: all 13 staging CRs have `expectedBitrateBps: 0`, so the operator (cycle 13) cannot size pods from the spec. Cycle 13 needs a default profile, or the registry should populate the field.
- **F12-2**: the SRT CRs carry `interface: ens192` (a production NIC name). It is harmless because SRT/RIST ignore `interface` (`monitor.py:459` is the only use), but cycle 13 must not turn `interface` into a nodeSelector for SRT/RIST.
- **F12-3**: the full telemetry sample is 3.4-7 KB, not about 1 KB (plan 6.4). The row projection (about 1.2 KB) keeps the plan's TELEMETRY sizing valid.
- **F12-4**: a cycle 0 "2x receiver CPU" re-sample (2026-11-04) shows 0.93x the model for the receivers and 1.21x for the whole legacy-core pod (section 10).
- **F12-5**: the monolith passes SRT/RIST passphrases on child command lines (risk 3). On the production host every local user can read them with `ps`.
- **F12-6**: media-catalog's `PUT /v1/files/meta` has no `source` field. The probe needs an additive media-catalog 1.1.0 for full metadata parity (soft dependency).
