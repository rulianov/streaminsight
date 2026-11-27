# Cycle 15: health-service + node-agent, design

**Status: DRAFT (2026-11-09), architect.** Nothing implemented, built or deployed. Parent plan: `docs/migration-plan.md` section 4.2 row 14, 4.3
("maintenance clean"), 5.8, 6.1-6.2, 8.1, 10.3-10.5, Appendix A and the cycle 15 entry. Patterns reused, with only the differences written here:
cycle 10 (vendored legacy code with an AST identity test, engine ported over an explicit persisted `State`, Lease + PostgreSQL fencing epoch,
outbox, bounded pools, `shutdown.py`, dead letter, runtime timezone), cycle 11 (CR informer, `crmap`, fan-out, `/v1/admin/purge` owner contract),
cycle 12 (KV value contract, DaemonSet `probe-worker-node`), cycle 13 (operator status, Lease release on SIGTERM, read-only use of `LiveSource.status`),
cycle 6/8 (`DELETE /api/database` facade in ts-analysis, `TA_DB_OWNERS`, `before_ts`).

Inputs checked (read-only, 2026-11-09):
- Monolith `./src/streamscope`: `health.py` (all 409 lines), `store.py:75-84, 236-336, 378-420, 700-721`, `monitor.py:358-386, 1700-1760, 1775-1787,
  1968-2020, 2195-2211`, `app.py:120-160, 455-490`, `notify.py:51-72, 634-670`, `static/app.js:64-69, 2440-2490, 4993-5005, 5225-5260, 5380-5560`,
  `tests/test_inputs.py:503-578, 703-760`.
- Services: `notification-service` (`dispatcher.decode_health`, `config.NT_HEALTH_SUBJECT`, `feeds.py`, `api/events/health.event.schema.json`),
  `legacy-bridge` (`status.py`, `tables.py` `events` spec), `ts-analysis/api.py` (interim `DELETE /api/database`), `source-registry/fanout.py`,
  `alarm-service/api.py` (`/v1/alarms` filters), `metrics-service` (`ingest.decode` ignores unknown subjects, `store.purge` keys),
  `source-controller/shutdown.py`, `probe-worker/api/events/state.kv.schema.json`, `deploy/probe-worker/templates/daemonset.yaml`,
  `deploy/platform/nats/streams.yaml`, `deploy/README.md` 5.5.
- Cluster (`kubectl get` only): one node `tsanalyzer` (k3s v1.36.5+k3s1, Ubuntu 26.04.1, kernel 7.0.0-42, containerd 2.3.4, labels
  `streaminsight.io/multicast=true`, `streaminsight.io/if-media=bond0`); namespaces `streaminsight-staging` (PSA enforce baseline, warn/audit
  restricted), `-ingest`, `-data`, `-build` (privileged); 13 operator probe pods (7 hostNetwork, 6 CNI); DaemonSets `probe-worker-node`,
  `csi-nfs-node`, `svclb-traefik`; releases `legacy-bridge-events` and `legacy-bridge-status` running; HTTPRoutes `ts-analysis-db` (owner of
  `DELETE /api/database` today) and `legacy-core` (PathPrefix `/`); PVCs `si-media` (NFS RWX 500Gi), `media-inspector-cache`, `media-batch-data`,
  `pq-service-results` (NFS), PostgreSQL and NATS on `local-path`.
- Production was **not** accessed. Its timezone (America/New_York) is known from cycle 10.

Observations for the main session (not part of this cycle, seen while reading the cluster): the `cycle12-shadow-*` CronJob pods end in `Error`
(3 per hourly run since about 144 min ago); `metrics-service-writer` (8 restarts) and `scte35-service-ingest` (7 restarts), both last about 170 min
ago, which matches the time of the cycle 10 connection exhaustion.

## 0. Decisions at a glance

| Topic | Decision | Why / source |
|---|---|---|
| Split | **node-agent** (DaemonSet, one per node) only *samples* and publishes raw values. **health-service** (Deployment) owns rules, state, events, history, the four legacy endpoints and the clean-database fan-out. | A dumb agent needs no database, no API token and no rule state, so a DaemonSet rollout can never re-fire or lose an event; thresholds change in one place. Legacy evaluates in the sampler (`health.py:_detect`); the port keeps that code, moved to the service. |
| node-agent privileges | `hostNetwork: true` (host network namespace: `/proc/net/snmp`, `/proc/net/dev`, `/proc/net/softnet_stat`, `/sys/class/net`, interface ioctls), **read-only hostPath only for `/sys/fs/cgroup`** and the configured node disk directories, non-root, read-only root filesystem, no capabilities, seccomp and AppArmor `RuntimeDefault`, no ServiceAccount token. Namespace `streaminsight-ingest` (PSA privileged). | PSA baseline forbids hostPath and host namespaces ([Pod Security Standards](https://kubernetes.io/docs/concepts/security/pod-security-standards/)). A hostNetwork pod shares the node's network namespace, and sysfs net entries follow the mounting namespace (search summary; [LTP netns/sysfs thread](https://lore.kernel.org/all/20160609152039.GB2836@rei/T/)) **[single source; gate G3 verifies against the node]**. The plan's "read-only hostPath for `/proc/net/snmp`, `/sys/class/net`" is replaced by hostNetwork: reading another namespace's `/proc/<pid>/net` through a hostPath of `/proc` needs ptrace-level access to host PIDs, which a non-root agent does not have [unverified, not needed]. |
| Per-pod accounting | node-agent reads cgroup v2 files of every pod cgroup under the read-only `/sys/fs/cgroup` mount (`cpu.stat`, `memory.current`, `memory.stat`, `memory.events`, `pids.current`), keyed by pod UID; health-service maps UID -> namespace/name with its Pod informer. | No API access in the agent and **no `nodes/proxy` RBAC** (the kubelet Summary API needs it, and `get nodes/proxy` allows exec into any pod on the node, bypassing audit and admission: [RBAC good practices](https://kubernetes.io/docs/concepts/security/rbac-good-practices/)). The scan does not assume a cgroup driver layout (k3s picks systemd when systemd is detected, per a user report only: [k3s discussion 7265](https://github.com/k3s-io/k3s/discussions/7265) **[single source]**). |
| Transport agent -> service | New JetStream **KV bucket `NODE_STATE`** (history 1, TTL 60 s), keys `<node>` (host sample every 5 s) and `<node>.pods` (pod accounting every 5 s). | Same pattern as `SOURCE_STATE` (latest value per key, every replica can watch it, no cursor). Counters are monotonic, so a missed sample during a leader failover only merges two deltas. Not TELEMETRY (2 h, 2 GiB, shared with the metrics writer). |
| Rules | The legacy detector (`_detect`, `_counter`, `_threshold`, `THRESHOLDS`, `DISK_FREE_PERCENT`, `EVENT_INTERVAL_S`, every message text) is **vendored byte for byte** and ported line by line over an explicit per-node `State` persisted in PostgreSQL. Only the Lease holder evaluates. | Cycle 10 pattern; a replay test runs the unmodified `HealthSampler._detect` and the port on the same inputs (G1). |
| Events out | `si.v1.health.event` v1 (unchanged schema, additive `data.node`, `data.origin: "health-service"`), through a transactional outbox, `Nats-Msg-Id: health-service/events/<id>`. **Shadow subject `si.v1.health.shadow.event` until the switch** (step 5 of section 12). | The notifier subscribes to exactly `si.v1.health.event` (`NT_HEALTH_SUBJECT`), so shadow events never notify. Both subjects are already in `EVENTS` (`si.v1.health.>`). |
| Replaces `legacy-bridge-events` | **Yes, in this cycle**, after a 24 h shadow comparison: one switch step (bridge to 0 replicas, health-service to the real subject). | Both read the same node (legacy-core is hostNetwork); keeping both would double every host event. |
| Replaces `legacy-bridge-status` | **No, kept until cycle 16** (recommended default, Q2). health-service only reads its `SOURCE_STATE` entries, with the notifier's selection rules. | The legacy state of a `record=legacy` source exists only inside legacy-core; the bridge is small, tested and already the single writer for the notifier and the operator. Moving it into health-service would couple three consumers to one more leader election for no gain. It disappears in cycle 16 when every source is `record=probe`. |
| Operator status | Read-only use of `LiveSource.status` (phase, reason, conditions, `podName`, `nodeName`, `restarts`). health-service **never writes** CRs or pods. | Single-writer rule of cycle 13. |
| `/api/status` | Composed from the `LiveSource` informer (order by `spec.position`, `public_config` from the CR through a copy of `source_registry.crmap`) and KV `SOURCE_STATE` entries, with the internal fields stripped. Never calls the gateway (no loop). | Plan Appendix A. |
| `DELETE /api/database` | health-service orchestrates: legacy-core (until cycle 16) -> ts-analysis -> alarm, scte35, metrics owners (`/v1/admin/purge`, `before_ts`); `scope=stream` -> source-registry `DELETE /v1/sources/{id}/history`; `scope=analysis` -> ts-analysis. Takes the route from ts-analysis's interim `ts-analysis-db`. | Plan 4.3. Needs ts-analysis 1.2.0 (`POST /v1/admin/purge`, additive, Q10). |
| Leader | Lease `health-service` (15 s / renew 10 s / retry 2 s) + PostgreSQL fencing epoch; SIGTERM releases the Lease after the last commit; signal handler re-installed and checked every second. | Cycles 10 and 13 (`shutdown.py`: a library's `add_signal_handler` replaced ours). |
| Database | CNPG database/role `health`; bounded `psycopg_pool` pools, **hard cap 5 connections per pod** (api 2, bg 3). | `max_connections=100` shared; cycle 10 1.0.2 leak. |
| Namespace | health-service in `streaminsight-ingest` (Q7), pod spec restricted-compatible. | It mounts `si-media` and `media-inspector-cache` read-only for the disk table; PVCs are namespaced. Precedent: ts-analysis and media-catalog APIs. |
| Route | Two switchable HTTPRoutes, **both OFF**: `health-service` (Exact `/api/health`, `/api/interfaces`, `/api/status`, PathPrefix `/v1/health`, `/v1/interfaces`, `/v1/status`, `/v1/maintenance`) and `health-service-db` (Exact `/api/database`). | Strangler step; the db route must win over the older `ts-analysis-db` (section 12). |

## 1. Scope and boundaries

In: node-agent; health-service API, rules, events, host history, interface lists, `/api/status` composition, clean-database fan-out; the switch from
`legacy-bridge-events`; ts-analysis 1.2.0 purge endpoint (additive, one route and one store method); schemas; gates.

Out: changes to legacy-core (never); the web-ui (a `/v1` UI is later; this doc fixes its contract, section 7.4); notifier changes (none needed;
multi-node keying is a later notifier release, section 5.5); removal of `legacy-bridge-status` (cycle 16); Prometheus/alerting installation;
cycle 14 scale numbers (section 11 marks what cycle 14 must re-check).

### 1.1 What the legacy health feature does (parity inventory)

| Legacy feature | Where | New owner | Parity target |
|---|---|---|---|
| 5 s host sample: CPU %, cores, load, memory, swap, uptime, process and process-tree CPU/RSS, disks of 4 configured paths, all NICs (up, speed, rx/tx bytes, errors, drops) | `health.py:collect`, `_run` | node-agent (host, NIC, cgroup) + health-service (disks of PVCs, process block) | keys and types of `/api/health` equal (G2) |
| `host_metrics` row per sample `(ts, cpu, app_cpu, memory, app_memory, swap, load1)`; history query bucketed to about 360 points | `store.py:243-271` | health-service `host_samples` | aggregation SQL equal; JSON byte-identical on the same rows (G2b) |
| Events with hysteresis: HIGH_CPU (90/80, 3 samples), HIGH_MEMORY (90/85, 2), SWAP_IN_USE (50/40, 2), DISK_LOW (<10 % free, recover >12 %), NIC_DOWN, each with `_OK` | `_threshold`, `_detect` | health-service rules | same sequence of `(severity, source, code, message)` on the same inputs (G1) |
| Counter events, aggregated, at most one per code per 60 s: KERNEL_UDP_DROPS (`Udp RcvbufErrors`), KERNEL_BACKLOG_DROPS (`softnet_stat` col 2), OOM_KILL (`vmstat oom_kill`), KERNEL_UDP_ERRORS (InErrors - RcvbufErrors), NIC_RX_DROPS, NIC_RX_ERRORS per NIC | `_counter`, `kernel_counters` | node-agent publishes raw counters; health-service computes deltas | same (G1); RcvbufErrors increment -> event on the cluster (G4) |
| Lifecycle events SERVICE_START / SERVICE_STOP / SERVICE_CRASH, HOST_REBOOT (boot time after the last sample) | `_service_start`, `stop` | HOST_REBOOT per node in health-service; SERVICE_* re-defined (Q3) | HOST_REBOOT message text equal; SERVICE_* per Q3 |
| `/api/health` = latest report + history + events (own events merged with 7 receiver alarm codes, newest first, limit 500) + `receivers[]` + `inputs{}` | `monitor.py:1968-2020`, `store.health_events` | health-service | keys equal (G2) |
| `/api/interfaces` = `[{name, address}]` of every IPv4 interface (`SIOCGIFADDR`) | `monitor.network_interfaces` | node-agent publishes, health-service serves | byte-identical with legacy-core (both hostNetwork on the same node) (G7) |
| `/api/status` = `{streams: [state() per configured input], retention_days}` | `app.py:123`, `monitor.streams` | health-service composition | per-item key sets equal, values equal except live counters (G6) |
| `DELETE /api/database` scopes `all`, `analysis`, `stream` with legacy error texts; `all` deletes analyses, alarms, scte35, metrics, pid_metrics, srt_metrics **but not** host_metrics/events | `app.py:464-486`, `store.clean_database`, `monitor.delete_stream_history` | health-service fan-out | status, error texts and `deleted` keys equal (G8) |
| Retention `retention_days` (30) for host_metrics/events | `store.prune` | health-service hourly prune | same cutoff |

Byte-level parity targets: (a) the vendored constants and message strings are byte-identical (AST test); (b) the event sequence on replayed inputs is
identical; (c) `/api/health` has exactly the monolith's keys at every level and the same JSON types (list of documented value-semantics changes in 7.2);
(d) `history` JSON is byte-identical to `Store.host_series` on the same rows; (e) `/api/interfaces` byte-identical to legacy-core's; (f)
`DELETE /api/database` status codes, error texts and `deleted` key set identical.

## 2. Architecture

```
 node (each)                                    streaminsight-ingest
 +---------------------------------+            +--------------------------------------------------------------+
 | node-agent (DaemonSet,           |  KV put    | health-service (Deployment, 2..4 replicas)                    |
 |  hostNetwork, RO cgroup mount)   |----------->|  every replica: API, watches NODE_STATE + SOURCE_STATE,       |
 |  /proc, /sys/class/net, ioctls,  | NODE_STATE |  informers Pods/Nodes/LiveSources, statvfs of PVC mounts      |
 |  /sys/fs/cgroup, node disks      |  <node>    |  Lease holder only: rule engine, host_samples, events,        |
 +---------------------------------+  <node>.pods|  outbox -> si.v1.health[.shadow].event, retention              |
                                                 +-------+------------------+----------------------+--------------+
 KV SOURCE_STATE (probes, legacy-bridge-status) ---------^                  | PostgreSQL `health`  | HTTP
 LiveSource CRs + status (operator) ------------------- informer            |                      v
 alarm-service GET /v1/alarms (receiver alarms merged into events)          |   legacy-core, ts-analysis, alarm, scte35,
 notification-service GET /v1/notifications/settings (timezone)             |   metrics (/v1/admin/purge), source-registry
                                                                            v
                                      EVENTS stream -> notification-service (unchanged, NT_HEALTH_SUBJECT)
```

| From -> To | Style | Transport | Notes |
|---|---|---|---|
| node-agent -> health-service | async, latest-value | KV `NODE_STATE` put every 5 s | no ack needed; TTL 60 s marks a dead agent |
| health-service -> notifier | async | JetStream `EVENTS`, outbox, `Nats-Msg-Id` | at-least-once, notifier dedupes by envelope id |
| probes / bridge -> health-service | async, latest-value | KV `SOURCE_STATE` watch | read-only |
| health-service -> alarm-service | sync | `GET /v1/alarms?since=&codes=RECEIVER_RESTART,...` (cached 5 s) | for the merged event list; failure -> `X-SI-Partial: alarm-service` |
| health-service -> notification-service | sync | `GET /v1/notifications/settings` (cached 60 s) | timezone for message text |
| health-service -> owners | sync fan-out | `POST /v1/admin/purge`, legacy `DELETE /api/database`, registry history delete | section 8 |
| health-service -> ts-analysis | sync | `GET /v1/analyses/stats` (cached 10 s) | `inputs.running_analyses` |
| health-service -> Kubernetes | watch | informers (Pods in the app namespaces, Nodes, LiveSources) | read-only RBAC |

## 3. node-agent

### 3.1 Pod spec (chart `deploy/node-agent/`, service `services/node-agent/`)

- DaemonSet `node-agent`, namespace `streaminsight-ingest`, `updateStrategy RollingUpdate maxUnavailable 1`, PriorityClass `si-probe` (it must not
  be evicted before the probes it reports on), `terminationGracePeriodSeconds: 10`, tolerations for `node-role.kubernetes.io/control-plane` and
  `NoSchedule` taints that probe nodes carry (values list), nodeSelector none (every node; values can restrict).
- `hostNetwork: true`, `dnsPolicy: ClusterFirstWithHostNet` (it needs the NATS Service name), `hostPID: false`, `hostIPC: false`,
  `automountServiceAccountToken: false`, `enableServiceLinks: false`.
- Container securityContext: `runAsUser/runAsGroup 10001`, `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`,
  `capabilities.drop: [ALL]`, `seccompProfile.type: RuntimeDefault`, `appArmorProfile.type: RuntimeDefault`. It is one process that never signals
  a child, so the containerd AppArmor denial of plan 10.5 does not apply and **Unconfined is not needed** (G12 checks the kernel log for denials).
- Volumes (all `readOnly: true`, `hostPath.type: Directory`): `/sys/fs/cgroup` -> `/host/cgroup`; each `nodeDisks[]` entry, default
  `{label: Database, hostPath: /var/lib/rancher/k3s/storage}` (k3s `local-path` directory: PostgreSQL and NATS) -> `/host/disks/<label>`. Nothing else
  of the host is mounted. On EKS/GKE/AKS/OKE the default `nodeDisks` is empty (managed databases) and only `/sys/fs/cgroup` is mounted.
- Env: `NODE_NAME` from `spec.nodeName` (downward API), `NA_NATS_URL`, `NA_INTERVAL_S` 5, `NA_HTTP_PORT` 9479, `NA_NIC_INCLUDE` / `NA_NIC_EXCLUDE`
  (section 3.3), `NA_POD_CGROUP_ROOT` `/host/cgroup`.
- Probes: HTTP `/healthz` on the node IP port 9479 (hostNetwork: it is a host port; configurable for nodes where 9479 is taken). `/healthz` = a
  sample was published within 20 s. `/metrics` on the same port. No readiness probe (no Service selects it).
- Resources: requests 20m / 48Mi, limits 200m / 128Mi (no CPU limit throttling concern at this rate; the limit only guards a runaway scan).
- Image: `si-python-base` (python:3.12-slim) + `psutil` (pinned to legacy's version) + `nats-py` (pinned as in other services). Not `si-media-base`.

### 3.2 What it reads (every `NA_INTERVAL_S`, default 5 s like legacy)

| Group | Source | Notes |
|---|---|---|
| Host CPU %, cores, load, memory, swap, uptime/boot time | `psutil` (`/proc/stat`, `/proc/meminfo`, `/proc/loadavg`, `/proc/uptime`) | these files are host-wide inside a container (not namespaced) unless lxcfs is installed [unverified on clouds; G3 compares with the node] |
| UDP counters | `/proc/net/snmp` (`Udp:` InDatagrams, NoPorts, InErrors, RcvbufErrors, SndbufErrors, InCsumErrors, IgnoredMulti, MemErrors when present) | host netns through hostNetwork. Legacy uses RcvbufErrors and InErrors; the rest is additive (`/v1` only) |
| Backlog drops | `/proc/net/softnet_stat` (processed, dropped, time_squeeze summed over CPUs) | legacy uses `dropped` |
| OOM kills | `/proc/vmstat` `oom_kill` | |
| NICs | `psutil.net_io_counters(pernic)`, `psutil.net_if_stats()`, plus `/sys/class/net/<if>/statistics/{rx_missed_errors,rx_fifo_errors,rx_over_errors}` and `operstate` | no ethtool (would need `CAP_NET_ADMIN`) |
| IPv4 interface list | `network_interfaces()` (vendored from `monitor.py:358`, `SIOCGIFADDR` ioctl) | serves `/api/interfaces` |
| Socket buffer settings | `/proc/sys/net/core/{rmem_max,rmem_default,netdev_max_backlog}`, `/proc/net/sockstat` `UDP: inuse mem` | readable without privileges; drives the `RMEM_MAX_LOW` check (Q4) |
| Node disks | `os.statvfs` of each `/host/disks/<label>` | |
| Per-pod cgroups | every directory under `/host/cgroup` whose name contains a pod UID (`pod<uid>` or `pod<uid_with_underscores>.slice`): `cpu.stat usage_usec`, `memory.current`, `memory.stat inactive_file`, `memory.events oom_kill`, `pids.current` | layout-agnostic scan (cgroupfs `kubepods/burstable/pod<uid>` and systemd `kubepods-burstable-pod<uid>.slice`); containers below the pod level are not read (pod totals only). Bounded: at most `NA_MAX_PODS` (default 1000) entries, the rest counted as `truncated` |

The agent does no arithmetic beyond what legacy `collect()` does (psutil's `cpu_percent()` between calls); deltas and rates are computed by health-service.

### 3.3 Interface filter

A Kubernetes node has one `veth*` per CNI pod, plus `cni0`, `flannel.1`, `kube-ipvs0` and so on. Legacy lists every NIC in the health table and raises
NIC_DOWN / NIC_RX_DROPS per NIC: on a node with hundreds of pods that would flood the table and the event log, and veths appear and vanish with pods.
Default: a NIC is in the health sample if it has a `device` link in sysfs (physical), or is a bond (`/sys/class/net/<if>/bonding`), or a VLAN, or
matches `NA_NIC_INCLUDE`, and does not match `NA_NIC_EXCLUDE` (default `^(lo|veth.*|cni.*|flannel.*|cali.*|vxlan.*|tunl.*|kube-ipvs.*|docker.*)$`).
On this node that keeps the physical ports and `bond0`. `/api/interfaces` is **not** filtered (legacy parity: it lists IPv4 interfaces, and veths
have none). Q8.

### 3.4 KV values (contract `services/node-agent/api/events/node-state.kv.schema.json`)

Key `<nodekey>` where `nodekey` = node name with every character outside `[-_a-zA-Z0-9]` replaced by `_` (node names may contain dots; KV keys
are subject tokens); the real name is in the value.

```json
{"schema": "si.node.state", "v": 1, "node": "tsanalyzer", "agent": "node-agent@1.0.0", "seq": 1234, "at": 1762700000.12, "boot_time": 1762000000.0,
 "hostname": "tsanalyzer", "platform": "Linux",
 "cpu": {"percent": 12.3, "cores": 88, "load": [3.1, 2.9, 2.8]},
 "memory": {"total_bytes": 0, "available_bytes": 0, "used_percent": 0.0},
 "swap": {"total_bytes": 0, "used_bytes": 0, "used_percent": 0.0},
 "uptime_s": 0.0,
 "kernel": {"udp": {"RcvbufErrors": 0, "InErrors": 0, "...": 0}, "softnet": {"processed": 0, "dropped": 0, "time_squeeze": 0}, "oom_kill": 0},
 "net_core": {"rmem_max": 134217728, "rmem_default": 212992, "netdev_max_backlog": 1000}, "sockstat_udp": {"inuse": 0, "mem_pages": 0},
 "interfaces": [{"name": "bond0", "up": true, "speed_mbps": 10000, "rx_bytes": 0, "tx_bytes": 0, "rx_errors": 0, "rx_drops": 0, "tx_errors": 0,
                 "tx_drops": 0, "rx_missed_errors": 0, "rx_fifo_errors": 0, "rx_over_errors": 0}],
 "ipv4": [{"name": "bond0", "address": "203.0.113.28"}],
 "disks": [{"label": "Database", "path": "node:/var/lib/rancher/k3s/storage", "total_bytes": 0, "free_bytes": 0, "used_percent": 0.0}],
 "errors": []}
```

Key `<nodekey>.pods`: `{"schema": "si.node.pods", "v": 1, "node", "at", "seq", "truncated": 0, "pods": {"<uid>": [cpu_usage_usec, memory_current,
inactive_file, oom_kill, pids_current], ...}}`. Compact arrays keep 250 pods at about 25 KB. Bucket `NODE_STATE`: history 1, TTL 60 s, max value
256 KiB, max bucket **16 MiB** (JetStream total stays under the 3 GiB `maxSize`, section 11). A read error of one group goes into `errors[]` and the
rest is still published (a partial sample is better than none; legacy replaced the whole report with `{"error": ...}`, health-service reproduces
that legacy shape when the host group itself failed).

### 3.5 Failure and shutdown

NATS down: the agent keeps sampling, keeps only the newest unsent sample (no backlog), reconnects with back-off; `/healthz` fails after 20 s of
failed puts so the kubelet restarts it only if the connection is truly stuck (liveness `failureThreshold 6` x 10 s). SIGTERM: stop, publish nothing
more, exit (no Lease, nothing to release). The handler is installed after the NATS client starts and re-checked every loop iteration (cycle 13
lesson: libraries may replace it); exit within 2 s.

## 4. health-service

### 4.1 Process model

`services/health-service/`, Python 3.12 on `si-python-base`, stdlib `ThreadingHTTPServer` subclassing the unmodified legacy `ApiHandler` only for
the error/JSON helpers (cycle 10 pattern). One Deployment, 2 replicas (HPA 2..4 on CPU 70 %), RollingUpdate `maxUnavailable 0 / maxSurge 1`,
PDB `minAvailable 1`.

Every replica: HTTP API; KV watches `NODE_STATE` (latest per node in memory) and `SOURCE_STATE` (latest per CR) plus the `SI_LEGACY_BRIDGE/status`
heartbeat; informers for Pods (namespaces in `HS_APP_NAMESPACES`, default `streaminsight-staging,streaminsight-ingest,streaminsight-data`),
Nodes and LiveSources (`streaminsight-ingest`); statvfs of the mounted PVCs every 5 s (cheap; NFS `statfs` round trip).

Lease holder only (`leader.py` copied from source-controller, plus the PostgreSQL epoch of cycle 10): the **tick** every second: for each node
whose `NODE_STATE.seq` advanced, build the legacy-shaped report, run the rule engine, insert the `host_samples` row, insert events and outbox rows,
persist the rule state, all in **one transaction** checked against the epoch; then the outbox publisher; the hourly retention prune (advisory lock);
the pod-restart watcher (Q3).

Lessons designed in:
- **Signals**: `Shutdown` copied from source-controller/notification-service: `install()` after the NATS client and the informer threads have
  started, `handlers_intact()` checked every second from the tick, idempotent `trigger`, drain on its own thread. Order on SIGTERM (leader): stop
  ticking, finish the current transaction, flush the outbox for at most 5 s, **release the Lease (clear `holderIdentity`) while still renewing until
  then**, close pools, exit. Standby takes over within one retry period (2 s) after the release.
- **Additive migrations** under an advisory lock, every step `IF NOT EXISTS`, a test fails on any destructive keyword (cycle 10).
- **Dead letter**: a NODE_STATE value that fails validation (bad JSON, wrong schema, negative counter, non-finite number) is written to
  `dead_letter` with the raw bytes (first 64 KiB) and counted; the engine skips it and keeps the previous good sample for deltas. A failing
  transaction drops the in-memory engine and reloads state from PostgreSQL (never half-applied memory).
- **Bounded pools**: `psycopg_pool` `bg` (max 3) and `api` (max 2) per pod, wait timeout 5 s -> 503 `{"error": "database unavailable"}`,
  idle close 120 s, `application_name health-service-<pod>-bg|api`, metrics `pg_pool_*` (cycle 10 1.0.3 code, copied).
- **Flaky workstation link**: no gate depends on a workstation loop; drivers run in a pod (section 10).

### 4.2 Rule engine (port of `health.py`)

`rules_vendored.py` is GENERATED by `tools/vendor_health.py` from `src/streamscope/health.py`: `EVENT_INTERVAL_S`, `THRESHOLDS`,
`DISK_FREE_PERCENT`, `kernel_counters` (used by node-agent, same file vendored there), and the bodies of `_counter`, `_threshold`, `_detect` as
functions over a `State` object instead of `self` (`pending`, `emitted`, `active`, `streak`, `counters`, `nic`). An AST test compares every
vendored constant and every message string literal with the original; a second test regenerates the file and compares.

Per node, the engine receives the legacy report built from the KV value (section 7.1) and `kernel_counters`-shaped counters
(`udp_rcvbuf_errors`, `udp_in_errors`, `oom_kill`, `softnet_dropped`) and runs the ported `_detect` with the clock injected = sample `at`
(legacy uses `time.time()` at sample time; equal within the sample loop). Deviations, all deliberate:
1. **State survives restarts and failover** (legacy loses `active`/`streak`/`pending` on restart, so a condition still present re-fires after a
   restart and its recovery is never sent). Persisted per node in `rule_state`. A replay test covers both behaviours.
2. **Counter reset**: if `boot_time` changed, previous counters are discarded (no negative delta, no event) and HOST_REBOOT is raised. A counter
   that decreases without a boot change (driver reload, NIC replaced) resets that counter's baseline and counts `si_health_counter_resets_total`.
   Legacy would compute a negative delta, which `_counter` ignores (`if delta > 0`), so the visible behaviour is the same.
3. **Node in the text**: with more than one node in the cluster (`HS_NODE_IN_MESSAGE=auto`), messages get the prefix `<node>: `; with one node
   they are byte-identical to legacy. `data.node` is always set in the envelope.
4. **HOST_REBOOT**: per node, `boot_time > nodes.last_sample_ts` -> `warning`, `host`, message `Host booted at {stamp(boot)}; last sample before it
   {stamp(last)}` (legacy text; the "not stopped cleanly" suffix needs a service notion and is dropped, Q3). `stamp` uses the display timezone (4.5).
5. **Disks**: the DISK_LOW rule runs for node disks (from the agent, per node) and for PVC disks (statvfs in the leader, evaluated once, node
   `cluster`).
6. **Additive rules** (Q4, each behind a flag): `RMEM_MAX_LOW` (warning, stateful with `_OK`): `net_core.rmem_max < HS_RMEM_MIN` (default
   134217728, plan 8.1 node prep), only on nodes labelled `streaminsight.io/multicast=true` or `listener=true`; `NODE_STALE` (warning, stateful):
   no NODE_STATE sample for 30 s from a Ready node (agent down); `SOURCE_UNSCHEDULABLE` (warning, stateful, per source): `LiveSource.status.phase
   == Unschedulable` for 5 min. Defaults: `RMEM_MAX_LOW` and `NODE_STALE` on, `SOURCE_UNSCHEDULABLE` off.

### 4.3 Event emission

Event row -> outbox row in the same transaction -> publisher (leader) publishes with `Nats-Msg-Id: health-service/events/<id>` and marks it
published; on failure back-off 2/4/8.. 60 s; rows stay until published (7 d retention of published outbox rows). Envelope (schema
`si.health.event` v1, unchanged required fields):

```json
{"schema": "si.health.event", "v": 1, "id": "<uuid5 of the msg id>", "ts": 1762700000.1, "source_id": "kernel",
 "producer": "health-service@1.0.0",
 "data": {"origin": "health-service", "severity": "critical", "source": "kernel", "code": "KERNEL_UDP_DROPS",
          "message": "Kernel dropped 12 UDP datagrams: socket receive buffer full (host-wide RcvbufErrors)", "node": "tsanalyzer"}}
```

`source_id` = the legacy `source` value, as the bridge does today. Subject `HS_EVENT_SUBJECT`: `si.v1.health.shadow.event` (default until the
switch) or `si.v1.health.event`. `HS_EVENT_SUBJECT` is a runtime setting stored in `runtime_settings` and changeable through
`POST /v1/health/settings {"event_subject": "shadow"|"live"}` so the switch needs no restart; the chart value seeds it at first start only.

### 4.4 Interaction with the operator probe status (cycle 13)

| Need | Read from | Rule |
|---|---|---|
| Is a source supposed to run? | `LiveSource.spec.enabled`, annotations `engine`/`record`/`shadow` | same as notifier `feeds.py` |
| Live state of a source | KV `SOURCE_STATE`: `record=probe` -> the active non-shadow probe entry (`engine_hint=probe`, `active`, `!shadow`, fresh within 10 s); else the bridge entry (`engine_hint=legacy`) if `SI_LEGACY_BRIDGE/status` is fresh | a **copy of the notifier's selection function** with an equality test against `notification_service.feeds` |
| No live entry | `LiveSource.status.phase`/`reason` | legacy shape: `status: "restarting"` (legacy "worker missing"); `/v1/status` adds `phase`, `reason` |
| Receiver restarts | KV `receiver_restarts` (in-pod supervisor) + `status.restarts.count` (container restarts of the current pod) | sum in `/api/health receivers[].restarts`; split in `/v1` |
| Pod and node of a receiver | `status.podName`, `status.nodeName` (fallback KV `pod`, `node`) | `/v1` only (Q5) |
| Resource pressure | conditions `MemoryHeadroom` (OOMRecent, Above80), `Resized` (Deferred, Infeasible, CapReached) | shown in `/v1/health receivers[].conditions`; no event (the operator already emits Kubernetes Events; double alerting avoided) |

health-service never writes `LiveSource` (neither spec nor status) and never touches pods. Shadow pods (`SOURCE_STATE_SHADOW`) are ignored in
legacy shapes; `/v1/status?include=shadow` lists them for diagnosis.

### 4.5 Timezone

Timestamps in every API stay UTC epoch seconds. Message text that contains a formatted time (HOST_REBOOT only today) uses the zone
`timezone.effective` from `GET /v1/notifications/settings` (notification-service 1.0.1+), cached 60 s; if unreachable, the last known value, then
`HS_SERVER_TIMEZONE` (default `America/New_York`, = notifier `serverTimezone`), then UTC. `tzdata` pinned in `constraints.txt` (cycle 10 lesson: the
slim base has none), and the image build asserts `ZoneInfo('America/New_York')`. `%Z` gives EST/EDT; DST tests copied from notification-service
`test_timezone.py`.

## 5. Data model (PostgreSQL database `health`, role `health`)

```sql
schema_version(step int PRIMARY KEY, applied_at timestamptz)
leader(id int PRIMARY KEY CHECK (id = 1), epoch bigint NOT NULL, holder text, since double precision)
runtime_settings(key text PRIMARY KEY, value jsonb NOT NULL, updated_at double precision, updated_by text)   -- event_subject
nodes(node text PRIMARY KEY, first_seen double precision, last_sample_ts double precision, last_seq bigint, boot_time double precision)
host_samples(node text NOT NULL, ts double precision NOT NULL, cpu double precision, app_cpu double precision, memory double precision,
             app_memory double precision, swap double precision, load1 double precision, PRIMARY KEY (node, ts))                               -- legacy host_metrics + node
events(id bigserial PRIMARY KEY, ts double precision NOT NULL, node text NOT NULL, severity text NOT NULL, source text NOT NULL,
       code text NOT NULL, message text NOT NULL, origin text NOT NULL DEFAULT 'health-service', envelope_id uuid UNIQUE)
CREATE INDEX events_ts ON events(ts);
rule_state(node text PRIMARY KEY, state jsonb NOT NULL, epoch bigint NOT NULL, updated_at double precision)
outbox(event_id bigint PRIMARY KEY REFERENCES events(id), subject text NOT NULL, attempts int NOT NULL DEFAULT 0,
       published_at double precision, last_error text)
dead_letter(id bigserial PRIMARY KEY, at double precision, kind text, key text, error text, raw bytea)
maintenance_runs(id bigserial PRIMARY KEY, started_at double precision, finished_at double precision, scope text, request jsonb,
                 status int, result jsonb, owners jsonb)        -- per-owner outcome of every clean, for audit and retry
```

History query (parity with `store.py:262-271`, SQLite -> PostgreSQL pitfalls fixed):
```sql
SELECT MIN(ts) AS t, AVG(cpu) AS cpu, MAX(cpu) AS cpu_max, AVG(app_cpu) AS app_cpu, MAX(memory) AS memory, MAX(app_memory) AS app_memory,
       MAX(swap) AS swap, AVG(load1) AS load1
FROM host_samples WHERE node = %s AND ts >= %s GROUP BY floor(ts / %s)::bigint ORDER BY t
```
- `floor(...)::bigint`, **not** `CAST(... AS INTEGER)`: SQLite truncates, PostgreSQL rounds to nearest, which would shift every bucket edge.
- `double precision` for every metric column: legacy SQLite REAL is an 8-byte double; a 4-byte `real` would change the JSON floats in the last digits.
- Column order of the result = legacy key order; JSON is produced from `dict(row)` with a `dict_row` factory.

Sizes: one node = 17,280 samples/day, 30 days about 518k rows, about 60-80 MB with the index. At 20 nodes about 1.5 GB: above 3 nodes enable
`HS_ROLLUP` (1-minute rollup table for ranges over 48 h; history beyond 48 h is then an aggregate of aggregates and no longer byte-identical; Q11).
Events: legacy production has 41 rows; negligible. Retention: `retention_days` (default 30, = `/api/status.retention_days`), hourly
`DELETE ... WHERE ts < cutoff` under `pg_try_advisory_lock(hashtext('health-service:prune'))`, also `dead_letter` and published `outbox` rows
after 7 days.

## 6. NATS

| Object | Status | Settings / use |
|---|---|---|
| KV `NODE_STATE` | **new (platform snippet)** | history 1, TTL 60 s, max value 256 KiB, max bucket 16 MiB, file, replicas 1 (3 on multi-node). Writers: node-agent. Readers: health-service |
| Stream `EVENTS`, subjects `si.v1.health.>` | exists (cycle 10) | health-service publishes `si.v1.health.event` (live) or `si.v1.health.shadow.event` (shadow). The bridge's `si.v1.health.sync` is never used by health-service |
| KV `SOURCE_STATE`, `SI_LEGACY_BRIDGE` | exist | read-only watch / get |

Permissions (only if per-user NATS permissions are ever enabled; today the chart has none): node-agent user put `$KV.NODE_STATE.>` only;
health-service user watch `$KV.NODE_STATE.>`, `$KV.SOURCE_STATE.>`, get `SI_LEGACY_BRIDGE.status`, publish `si.v1.health.event` and
`si.v1.health.shadow.event`, `_INBOX.>`.

## 7. API

### 7.1 Legacy endpoints (route `health-service`, OFF by default)

| Endpoint | Behaviour |
|---|---|
| `GET /api/health?range=` | Range clamp as legacy (`min(max(range or 900, 300), 30 d)`). Node = `?node=` (additive) else `HS_PRIMARY_NODE` else the first Ready node labelled `streaminsight.io/multicast=true` by name, else the first node by name (Q6). Body: the latest legacy-shaped report of that node + `history` + `events` + `range_s` + `receivers` + `inputs`, exactly the monolith's keys (`health.report` + `MonitorManager.health`). No sample yet -> `{"error": "...", "at": ...}` as legacy (UI shows "Waiting"). |
| `GET /api/interfaces` | `ipv4` list of the same node selection (primary multicast node), byte-identical shape `[{"name", "address"}]`. |
| `GET /api/status` | `{"streams": [...], "retention_days": N}`; streams in `spec.position` order (ties by CR name), only CRs of `streaminsight-ingest`; each item the selected KV value with the keys `pod, pod_uid, node, boot, cr_name, shadow, active, published_at, engine_hint, origin, polled_at, producer, cgroup, publisher_drops, probe_meta_failures, analysis_failures, truncated` removed (`rcvbuf_bytes` is KEPT, as legacy returns it: UI app.js:769; 1.0.1); disabled CR -> `{**public_config(spec), "status": "disabled"}`; enabled without a usable entry -> `{**public_config(spec), "status": "restarting"}`. `public_config` from a copy of `source_registry.crmap` (equality test). |
| `DELETE /api/database` | route `health-service-db`; section 8. |

Report fields and how each is produced (value-semantics changes are marked **S**; keys and JSON types never change):

| Key | Source |
|---|---|
| `at`, `hostname`, `platform`, `uptime_s`, `cpu{percent,cores,load}`, `memory{...}`, `swap{...}`, `interfaces[]` | NODE_STATE of the node (interfaces filtered, 3.3, **S**) |
| `version` | `HS_PRODUCT_VERSION` (chart `productVersion`, default = the health-service image version) **S** (Q9) |
| `service_uptime_s` | uptime of the answering health-service process **S** |
| `process{cpu_percent, rss_bytes, threads, pid}` | the answering health-service process (psutil, as legacy did for its own process) **S** |
| `process{tree_cpu_percent, tree_rss_bytes, tree_processes}` | sum over pods of `HS_APP_NAMESPACES` on that node: CPU from `usage_usec` deltas in % of all host cores (legacy definition), working set = `memory_current - inactive_file`; `tree_processes` = sum of `pids_current` **S** (tasks, not just processes) |
| `disks[]` | node disks of that node (agent) + PVC disks (`HS_DISKS`, default `Captures: si-media/captures`, `Uploads: si-media/uploads`, `Cache: media-inspector-cache`); `path` is a logical name such as `pvc:si-media/captures` **S** (no absolute paths, plan 7.3). NFS reports the whole share, as legacy reports the whole filesystem |
| `history[]` | section 5 query; `app_cpu`/`app_memory` = tree values in % of host |
| `events[]` | `events` of the node (and `cluster`) since `now - range`, merged with alarm-service `GET /v1/alarms?since=&codes=RECEIVER_RESTART,RECEIVER_DROPS,INPUT_FAILED,RECEIVER_BACKLOG,SRT_DROPPED,RIST_LOST,INPUT_RECONNECT&limit=500` mapped exactly as `store.health_events` (severity table, `source: "input <id>"`), newest first, 500 |
| `receivers[]` | one per enabled CR: `id, status` (as `/api/status`), `pid` = KV `receiver_pid` (the PID inside the pod; Q5), `cpu_percent`, `rss_bytes` = KV `receiver_cpu_percent`/`receiver_rss_bytes`, `lag_ms`, `sample_interval_s` from KV `metrics`, `socket_drops` = `socket_drops_total`, `restarts` (4.4), `telemetry_drops`, `telemetry_error`, `snapshot_age_s` = `now - published_at` (probe) or KV value (legacy) |
| `inputs{}` | as legacy over the composed streams; `running_analyses` = ts-analysis `/v1/analyses/stats.running` (cached 10 s); legacy-core's own running auto-analyses are not counted until they move (deviation **S**, disappears at cycle 16) |

Partial answers: alarm-service down -> events without merged alarms, header `X-SI-Partial: alarm-service`; PostgreSQL down -> latest report and
receivers from memory, `history: []`, `events: []`, `X-SI-Partial: health-db`; NODE_STATE stale (> 15 s) -> the stale report (the UI already says
"Health sample is stale" after 15 s). Never 5xx for `/api/health` while any sample exists (the UI page must keep working).

### 7.2 `/v1` (versioned contract `services/health-service/api/openapi.yaml`)

| Endpoint | Body |
|---|---|
| `GET /v1/health?range=&node=` | legacy report + `node`, `nodes[]` (name, ready, labels of interest, last sample age, CPU, memory, rmem_max, agent version), `receivers[]` with `pod`, `node`, `phase`, `reason`, `conditions`, `pod_cpu_cores`, `pod_working_set_bytes`, `container_restarts`; events with `node`, `origin` |
| `GET /v1/health/nodes`, `GET /v1/health/nodes/{node}` | node list; one node's full NODE_STATE-derived report incl. all kernel counters, softnet, sockstat, NIC extra counters, top pods by CPU/memory |
| `GET /v1/health/events?since=&until=&severity=&node=&code=&limit=` | own events only (no alarm merge) |
| `GET /v1/health/settings`, `POST /v1/health/settings` | `{event_subject: shadow|live}`, flags of 4.2.6; JSON-only, 400 on unknown keys |
| `GET /v1/interfaces?node=` | `{node: [{name, address}]}` for all nodes or one |
| `GET /v1/status?include=shadow` | composed items **with** the internal fields + `phase`, `reason`, `cr_name`, `engine`, `record` |
| `POST /v1/maintenance/clean` | same body and semantics as `DELETE /api/database`, answer adds `run_id` and `owners: [{name, status, deleted}]` |
| `GET /v1/maintenance/runs?limit=`, `GET /v1/maintenance/runs/{id}` | audit of cleans |
| `GET /v1/health/dead-letter`, `/healthz`, `/readyz`, `/metrics` | `/healthz`: API loop and (leader) tick progress within 30 s; `/readyz`: informers synced and NODE_STATE watch started (PostgreSQL is **not** a readiness condition: the legacy page must keep working without it) |

Compatibility: additive only within v1 (plan 4.4). The KV contract `si.node.state` v1 follows the same rule (tolerant reader both ways), so
node-agent N-1 and health-service N interoperate during a DaemonSet rollout.

### 7.3 Example of a legacy-shape check (G2)

Key-set equality is recursive: for `GET /api/health?range=900` from legacy-core (L, through its Service) and from health-service (H), the set of
key paths (list elements merged) and the JSON type at each path are equal. Allowed value differences are only the **S** rows above.

### 7.4 UI contract (for the later `/v1` web-ui; nothing in the current SPA changes)

- Time display: read **one** value, `GET /v1/notifications/settings` -> `timezone.effective` (IANA name), and format every epoch with
  `Intl.DateTimeFormat(undefined, {timeZone: effective, ...clockOptions()})`. Today `app.js:64-69` formats in the browser's zone; the Health page,
  the event table and the chart axis switch to `timeZone: effective`. Re-read the setting when the notifications page saves it, otherwise every 5 min.
- Health page: poll `GET /v1/health?range=&node=` every 5 s (as today); node selector from `nodes[]` when more than one node; banner when a node's
  sample age > 15 s or a node is not Ready; receivers table adds Pod / Node / Phase columns and shows `conditions` as chips; events table adds a
  Node column when more than one node exists.
- Clean-database dialog: unchanged request; show `owners[]` from `POST /v1/maintenance/clean` on partial failure with a Retry button (idempotent).
- Interfaces in the input dialog: `GET /v1/interfaces`; for multicast inputs list the interfaces common to all multicast nodes and warn when a
  name exists on only some of them (the operator pins `interface` through the `if-media` label, cycle 13).

## 8. Clean-database fan-out

Owners (chart `config.owners`, ordered): `legacy-core` (until cycle 16: legacy `DELETE /api/database`), `ts-analysis` (analyses), `alarm-service`
(alarms), `scte35-service` (scte35), `metrics-service` (metrics, pid_metrics, srt_metrics). Not purged (legacy parity: `clean_database` leaves
them): host samples, health events, notifications, catalog, PQ. Each owner entry maps the owner's `deleted` keys to legacy keys, e.g.
metrics-service `{"<raw table>": "metrics", "<pid table>": "pid_metrics", "<srt table>": "srt_metrics"}`, others dropped from the legacy shape
and kept in `/v1` `owners[]` (today source-registry and ts-analysis add raw owner keys, so the UI's total counts minute and dirty-rollup rows too).

| Scope | Flow | Errors (legacy texts) |
|---|---|---|
| validation | `confirmation == "DELETE"` else 400 `type DELETE to confirm database cleanup`; scope check; `stream_id` / `analysis_id` checks, all verbatim from `app.py:464-486` | as legacy |
| `analysis` | forward to ts-analysis `DELETE /api/database` (it owns analyses and forwards legacy ids itself); relay status and body | relayed |
| `stream` | `DELETE /v1/sources/{id}/history` on source-registry with `reset_counters`; relay its legacy-shaped answer (it already calls legacy or the probe and every history owner) | relayed (400 `unknown input`, 502 partial, 501 reset on probe until available) |
| `all` | 1. `GET ts-analysis /v1/analyses/stats` running > 0 -> 400 `wait for running analyses to finish before clearing the database` (nothing deleted). 2. `started = now`. 3. legacy-core `DELETE /api/database` (it checks its own running analyses and answers 400 itself; relay any non-200 and stop). 4. for each other owner `POST /v1/admin/purge {"confirmation": "DELETE", "scope": "all", "before_ts": started}`; sum mapped counts into `deleted`. 5. answer `{"deleted": {...}}` plus legacy's `warning` if it gave one. | owner failure -> 502 `<owner> is unavailable; records were partly deleted, retry` with `deleted` so far (ts-analysis text); retry is safe (purges are idempotent; `before_ts` protects rows written after the first attempt, except metrics-service, which ignores `before_ts` and truncates) |

Timeouts: legacy 120 s (VACUUM on a 2.6 GB SQLite), owners 30 s. One clean at a time: `pg_try_advisory_lock(hashtext('health-service:clean'))`,
else 409 `a database cleanup is already running`. Every run is stored in `maintenance_runs` (also failures). PostgreSQL down -> 503
`database unavailable` before anything is deleted (the audit row is the first write).

**ts-analysis 1.2.0** (additive, Q10): `POST /v1/admin/purge {confirmation, scope: "all", before_ts}` deletes its own non-running rows older than
`before_ts` and answers `{"deleted": {"analyses": n}}`; 409 if any own row is running. The interim `DELETE /api/database` facade stays (route
switched off in the cutover) for rollback. If 1.2.0 is not deployed, health-service's owner call gets 404 and the clean stops with the 502 text
before any service-native analysis is touched, so a mixed deployment never silently skips an owner.

## 9. Scaling signals and resource budget

| Component | Signal | Requests / limits | At 13 sources, 1 node | Re-check in cycle 14 |
|---|---|---|---|---|
| node-agent | 1 per node (configuration) | 20m / 48Mi; 200m / 128Mi | about 5 m CPU, 35 MiB [estimate] | scan cost at 250 pods per node |
| health-service | HPA CPU 70 %, 2..4 | 100m / 256Mi; 1 CPU / 512Mi | API about 10-30 m, RSS 100-150 MiB [estimate] | informer memory with 5,000 pods (about 10 KB per pod object: 50 MB per replica), SOURCE_STATE watch volume (13 x 2 s today; 5,000 sources x up to 64 KiB / 2 s is the same load the notifier and operator already take, so cycle 14 must measure it once for all three) |
| PostgreSQL | hard cap 5 per pod | 2 pods = 10, rollout 15, + migrate Job 1 | 24-29 of 100 in use (cycle 10), +10-16 | |
| NATS | 1 connection per agent + 1 per replica | KV 16 MiB | negligible | |
| Disk (PostgreSQL on local-path) | | about 80 MB per node per 30 d | | rollups above 3 nodes |

## 10. Gates and acceptance tests (`tests/cycle15/`)

All cluster drivers run in a pod (`si15-drv`, image with kubectl-free Python clients, in `streaminsight-ingest`), never as workstation loops;
read-only `kubectl exec` calls are retried (cycle 6 lesson). Scratch release `health-service-c15` in namespace `si-c15-scratch` with schema
`hs15scratch`, its own Lease, KV buckets `NODE_STATE_C15`, `SOURCE_STATE_C15` and its own event subject `si.v1.health.c15.event`; synthetic
samples are written by the driver into `NODE_STATE_C15`.

| Gate | Check | Pass |
|---|---|---|
| G0 preconditions | `NODE_STATE` exists with the settings of 6; EVENTS has `si.v1.health.>`; JetStream reserved total <= `maxSize`; role/database `health`; `pg_stat_activity` total < 70; notifier `NT_HEALTH_SUBJECT == si.v1.health.event`; notifier channels state recorded (see G4) | all true |
| G1 replay parity (unit) | 25 scripted sample sequences (each threshold up/down/hover, counter bursts inside and across the 60 s window, NIC down/up, disk low/recover, counter reset, reboot) through the **unmodified** `HealthSampler._detect` (fake store, patched `kernel_counters`, fake clock) and through the service engine | identical `(severity, source, code, message)` sequences; AST identity of vendored code |
| G2 `/api/health` keys | L vs H, ranges 300, 900, 3600, 86400, 2592000, 50 samples each, in-cluster | recursive key paths and JSON types equal; only **S** value differences |
| G2b history bytes | the same 30 d of synthetic rows loaded into a baseline SQLite `Store` and into `host_samples`; `host_series` vs the service query for 12 ranges | byte-identical JSON |
| G3 values | node-agent vs the node itself (read-only `ssh rulianov@192.0.2.105 cat /proc/net/snmp /proc/sys/net/core/rmem_max ...`) and vs legacy-core's `/api/health` | counters equal at the same moment (+/- one sample of increase); CPU within 5 points, memory within 1 point, load within 0.1, NIC byte counters monotonic and equal rate within 2 % |
| G4 RcvbufErrors -> event | a scratch hostNetwork pod opens a UDP socket with `SO_RCVBUF` 4096 on 127.0.0.1 and sends 10,000 datagrams to it without reading (increments host-wide `RcvbufErrors`). **Needs user approval** (it raises a real KERNEL_UDP_DROPS on the shared node, which legacy-core also logs; run only while the notifier has no enabled channel, or with the user's go-ahead) | one KERNEL_UDP_DROPS event from health-service on the shadow subject within 65 s, count equal to the counter delta; none on `si.v1.health.event` |
| G5 rules on synthetic samples (scratch) | HIGH_CPU after 3 samples >= 90 and `_OK` < 80; HIGH_MEMORY, SWAP_IN_USE, DISK_LOW, NIC_DOWN, OOM_KILL, HOST_REBOOT (boot change), counter decrease (no event), RMEM_MAX_LOW, NODE_STALE | expected events exactly once each |
| G6 `/api/status` | L vs H every 5 s for 1 h, 13 sources | order equal; key sets equal per item; `id, name, url, enabled, status` equal in >= 99 % of samples (the bridge copy is up to 2 s old); disabled/unknown handling equal on scratch CRs |
| G7 `/api/interfaces` | L vs H | byte-identical |
| G8 clean fan-out (scratch only) | stub legacy + scratch owners (alarm, scte35, metrics scratch schemas, ts-analysis 1.2.0 scratch): all scope paths, error texts, running-analysis refusal before any delete, owner down -> 502 naming it, retry completes, key mapping, 409 on a concurrent clean, run audit rows. **Never against staging legacy-core** (that deletes real history; needs approval) | all equal to legacy texts and expected counts; every owner purged |
| G9 shadow event parity (24 h, staging) | health-service shadow events vs legacy-bridge-events (legacy-core's sampler on the same node), per hour and code class (kernel, network, host) | codes equal per hour; counter-event counts within +/-1 per code per hour (sampling phase differs); no shadow event ever delivered by the notifier |
| G10 switch and rollback (scratch notifier) | bridge-events off + subject live: scratch notifier receives health-service events once each; rollback (subject shadow, bridge on) **does not replay** legacy events written while it was off (bridge cursor moved to `max(id)` first, section 12) | 0 duplicates, 0 replays |
| G11 leader | SIGTERM of the leader: `lease.released` <= 2 s, standby ticking <= 5 s; `kill -9`: takeover <= 20 s; during both, a HIGH_CPU condition in progress (scratch) is not re-fired, a counter burst is reported once, no outbox id published twice; a library replacing the SIGTERM handler is detected and repaired (unit) | all |
| G12 node-agent rollout and security | DaemonSet image change: sample gap <= 15 s, **no** event caused by the rollout; pod admitted; securityContext as 3.1; `journalctl -k` on the node (read-only) shows no new AppArmor `DENIED` for node-agent | all |
| G13 PostgreSQL cap | 1,000 requests, 40 concurrent, mixed routes | per-pod connections <= 5; total never above budget; 503 on pool exhaustion while the tick keeps running |
| G14 dependencies (scratch, NetworkPolicy by label) | NATS down, PostgreSQL down (refused and blackholed), alarm-service down, notifier down (timezone fallback), API server down | behaviour of 7.1 and 4.5; recovery in the same process, no restart |
| G15 poison | malformed NODE_STATE values (bad JSON, wrong schema, negative counter, NaN, 300 KiB) | `dead_letter` row each, engine continues, no event from bad data |
| G16 rollout/rollback | 6 rps in-cluster loop over the four legacy endpoints (scratch route) during helm upgrade, rollout restart, helm rollback | 0 non-2xx |
| G17 routes (staging, with approval) | routes ON: `X-Served-By: health-service` for the four paths; db route takeover order of section 12 (no window without an owner); OFF again | as designed |
| G18 resources | 1 h at 13 sources; scratch: 2,000 synthetic `SOURCE_STATE_C15` entries + 2,000 scratch CR stubs in a scratch namespace (CRs only, no pods) | health-service CPU < 100 m, RSS < 400 MiB; `/api/status` p95 < 200 ms; node-agent < 20 m / 64 MiB |
| G19 timezone | HOST_REBOOT text in `timezone.effective`; scratch notifier switched to `utc` -> next text in UTC; notifier down -> last known zone | all |

Plan acceptance mapping: "`/api/health` JSON has the monolith's keys" = G2/G2b; "`RcvbufErrors` increments become events" = G4 (+ G1/G5);
"clean-database purges every owner" = G8 (+ G17 route takeover).

## 11. Failure modes

| Failure | Effect | Handling |
|---|---|---|
| node-agent down on a node | no new samples for it | NODE_STALE event after 30 s (flag); `/api/health` serves the stale report; KV TTL 60 s removes the value; NODE_STATE missing -> legacy "Waiting for the first server sample" |
| Leader down | no events or history rows for <= 20 s | standby; samples during the gap are not stored (gap in the chart, as legacy while restarting); counter deltas are not lost (computed from the last persisted counters) |
| Two leaders briefly | duplicate evaluation | epoch fencing: the old leader's transaction fails; outbox ids unique |
| PostgreSQL down | no history/events, clean 503 | API answers from memory (7.1); the leader backs off and reloads state |
| NATS down | no samples, no publish | outbox accumulates; publish resumes in id order |
| alarm-service down | events without receiver alarms | `X-SI-Partial` |
| legacy-bridge-status stale | legacy-record sources frozen in `/api/status` | parity with the notifier: entries are served with their age; `snapshot_age_s` grows; UI shows "stale" after 5 s |
| API server down | informer caches stale | serve from cache; `/readyz` stays true after the first sync |
| Clock step on the node | sample `at` jumps | history keyed by ts; rules use sample time; a backwards step of more than 60 s resets `emitted` (no suppressed counter event for longer than the window) |

## 12. Rollout plan (strangler fig, routes OFF until G17)

Dependencies: cycles 10 (bridges, notifier timezone, EVENTS `si.v1.health.>`), 11 (registry fan-out), 12 (KV contract), 13 (operator status)
are deployed. Cycle 14 is not a prerequisite; its scale run should include health-service and node-agent once they exist.

1. **Platform (main session, serial)**: KV `NODE_STATE`; CNPG role `health` + database; NetworkPolicies (node-agent egress NATS only;
   health-service egress PostgreSQL, NATS, API server, the owner Services, legacy-core, notification-service); RBAC (section 13). Snippets in
   `archive/cycles-0-25:docs/cycle15-shared-snippets.md`.
2. **Images**: node-agent 1.0.0, health-service 1.0.0, ts-analysis 1.2.0 (Kaniko, ECR `streaminsight/node-agent`, `streaminsight/health-service`).
3. **node-agent** DaemonSet; check NODE_STATE values (G3).
4. **health-service** (2 replicas, `event_subject=shadow`, routes OFF); ts-analysis 1.2.0 upgrade (no route change). Scratch gates G1-G16, G18,
   G19; then the **24 h shadow** G9 on staging.
5. **Event switch** (needs the user's go-ahead, Q1): (a) record legacy `events` `max(id)`; (b) `helm upgrade legacy-bridge-events --set
   replicaCount=0`; (c) `POST /v1/health/settings {"event_subject": "live"}`; (d) verify one test event end to end on the scratch notifier first,
   then on staging (G10). Rollback: (c) back to `shadow`; set the bridge cursor to the current legacy `max(id)` (bridge `BRIDGE_START`-style reset
   of its `SI_LEGACY_BRIDGE` key, so it does not replay events from the off period), then `replicaCount=1`. The bridge release is uninstalled only
   after a 7-day soak and the user's approval, latest at cycle 16.
6. **Routes** (with approval, G17): enable `health-service` route (Exact paths beat legacy-core's PathPrefix `/` at once). For
   `/api/database`: enable `health-service-db` **first** (it loses the tie to the older `ts-analysis-db`, so nothing changes), then set
   ts-analysis `dbRoute.enabled=false`: the switch is atomic from the gateway's view. Gateway API breaks equal-specificity ties by the oldest
   route, then `{namespace}/{name}` ([Gateway API spec, summarized via search](https://deploy-preview-2691--kubernetes-sigs-gateway-api.netlify.app/reference/spec)
   **[single source]**). Rollback: re-enable `ts-analysis-db` (older, wins again) and disable `health-service`.
7. **Cycle 16**: legacy-core owner removed from `config.owners`; legacy-bridge-status and -events uninstalled; `/api/status` then composes only probe
   entries.

Versioning: `services/node-agent/VERSION`, `services/health-service/VERSION` 1.0.0; charts `deploy/node-agent/` 0.1.0, `deploy/health-service/`
0.1.0 (Deployment, Service, PDB, HPA, Role/RoleBindings, ServiceAccount, migrate Job pre-install/pre-upgrade, NetworkPolicy, two HTTPRoutes
default off, `db-init.sh`). N-1: health-service 1.0.x tolerates a missing `.pods` key and unknown fields; node-agent never depends on
health-service.

## 13. RBAC and security

- node-agent: no ServiceAccount token, no API access, no Secret, NATS credentials (if any) from a Secret mounted as a file.
- health-service ServiceAccount (namespace `streaminsight-ingest`): Role in each app namespace `pods` get/list/watch; Role in
  `streaminsight-ingest` `livesources` get/list/watch (no status write); Lease `health-service` get/create/update; ClusterRole `nodes`
  get/list/watch. **No `nodes/proxy`, no `pods/exec`, no Secrets.** Database credentials from the CNPG Secret `health-service-db`.
- Pod: non-root, read-only rootfs, no capabilities, seccomp RuntimeDefault, AppArmor RuntimeDefault (no child processes), PVC mounts read-only.
- The clean-database endpoint is destructive and unauthenticated (plan: no authentication, network isolation). The NetworkPolicy allows ingress
  to health-service only from the gateway and the tester's driver pod label.

## 14. Trade-offs

| Decision | Chosen | Alternatives | Why |
|---|---|---|---|
| Where rules run | health-service leader | in node-agent (as legacy) | persisted hysteresis, no re-fire on DaemonSet rollouts, one place to change thresholds, agent without database credentials; cost: a leader and a 1-20 s failover gap in history |
| Agent -> service transport | KV latest value | JetStream stream with cursors; HTTP push | no backlog to replay (only the newest sample matters; counters carry the deltas); same pattern as SOURCE_STATE; cost: a missed 5 s sample during failover is a gap in the chart |
| Network counters | hostNetwork | read-only hostPath of host `/proc` (plan text); Multus | hostNetwork gives the host namespace's `/proc/net` and sysfs without privileged reads of PID 1; cost: one host port (9479) per node |
| Per-pod accounting | cgroup files read-only | kubelet Summary API (`nodes/proxy`), metrics-server | no dangerous RBAC; 5 s resolution; works without metrics-server; cost: depends on cgroup v2 (all target platforms run it) |
| Bridge-status | keep to cycle 16 | fold the legacy poll into health-service | one writer, already tested, removed with legacy anyway |
| Fan-out home | health-service + ts-analysis 1.2.0 purge | leave it in ts-analysis's facade | plan ownership; the analysis service should not orchestrate other owners; cost: a small additive ts-analysis release |
| Legacy shape for a cluster | one node per request (primary multicast node) | sums over nodes | sums of CPU % or load are meaningless; the full cluster view is in `/v1` |
| Namespace | ingest (PVC mounts) | staging + an extra disk-probe component | fewer deployables; pod spec stays restricted-compatible |

## 15. Open questions for the user (with recommended defaults)

1. **Q1 Replace the health-event bridge in this cycle?** Today legacy-core's own sampler reports host problems, and a small bridge forwards them to
   notifications. After a 24-hour side-by-side check, the new health-service would take over and the bridge would be switched off (one step,
   reversible). Default: **yes, after the 24 h check, with your go-ahead for the switch.**
2. **Q2 Keep the input-status bridge until the end?** The bridge that copies legacy's input states into NATS stays until cycle 16, because those
   states exist only inside legacy-core. Default: **keep it** (moving it brings no benefit and adds risk).
3. **Q3 "Service started / stopped / crashed" events.** In the monolith these describe the one StreamInsight process. In Kubernetes there are
   about 20 services that restart independently during every update, so these messages would fire many times a day. Default: **no
   SERVICE_START/STOP; SERVICE_CRASH when a StreamInsight pod (not a probe; probes already raise RECEIVER_RESTART) restarts after a crash or
   out-of-memory kill; HOST_REBOOT kept per node.**
4. **Q4 New Kubernetes-aware warnings.** "Receive buffer limit too low on a multicast node" (catches a node that missed the 128 MiB setting) and
   "node agent silent" are new event types; "source cannot be scheduled" duplicates what the operator already reports. Default: **first two on,
   the third off.** New types show up in notifications with a generic title until the notifier learns them.
5. **Q5 What the "PID" column shows.** Legacy shows the receiver's process number. In pods, numbers restart per pod, so the plan suggested pod
   name and node instead. Changing the field type could break the old page. Default: **keep the in-pod number in the old page; show pod and node
   in the new `/v1` view.**
6. **Q6 Which node the old Health page shows when there are several nodes.** The old page can show only one machine. Default: **the node you
   name in the setting `primaryNode`, else the first multicast node**; all nodes are in `/v1`.
7. **Q7 Run health-service in the privileged `streaminsight-ingest` namespace?** It needs the media and cache volumes to report free disk
   space, and those live there. The pod itself asks for no privileges. Default: **yes** (as ts-analysis and media-catalog already do).
8. **Q8 Hide virtual network interfaces in the health table and NIC alarms.** Kubernetes creates one virtual interface per pod; listing them all
   would bury the real ports and raise false "interface down" events. Default: **show only physical ports, bonds and VLANs** (configurable).
9. **Q9 Version string shown as "StreamInsight x.y.z".** There is no single program version any more. Default: **the health-service version**,
   overridable with one setting (for example a platform release number).
10. **Q10 Small additive change to ts-analysis (1.2.0)** so the clean-database fan-out can ask it to delete its analyses like every other
    owner. Default: **yes.**
11. **Q11 Host history detail.** Keep every 5-second point for 30 days (exactly like legacy, about 80 MB per node); with more than three nodes
    switch long ranges to 1-minute summaries. Default: **as described.**
12. **Q12 Approval for test G4.** To prove that kernel UDP drops become events, the test deliberately causes a few thousand drops on the staging
    node; legacy-core will log the same event. Default: **run it while notifications have no enabled channel** (true today), otherwise only with
    your go-ahead.
13. **Q13 Thresholds.** Keep legacy's limits (CPU 90 %, memory 90 %, swap 50 %, disk 10 % free, one counter message per minute). On an
    88-core node, 90 % CPU means a node that is badly overloaded. Default: **keep them** (parity), adjustable later.
14. **Q14 Route switch.** Turning on the routes moves the Health page, the status poll every 5 s, the interface list and the clean-database
    dialog to the new service. Default: **only after all gates pass and with your go-ahead**, as in earlier cycles.

## Sources

- Pod Security Standards (baseline: no hostPath, no host namespaces, AppArmor RuntimeDefault/Localhost only): https://kubernetes.io/docs/concepts/security/pod-security-standards/
- RBAC good practices, `nodes/proxy` risk: https://kubernetes.io/docs/concepts/security/rbac-good-practices/
- k3s cgroup driver selection (user report, **single source**, layout-agnostic scan chosen because of it): https://github.com/k3s-io/k3s/discussions/7265 ; cgroup v2 in Kubernetes: https://kubernetes.io/docs/concepts/architecture/cgroups/
- sysfs net entries follow the mounting network namespace (**single source**, verified by G3): https://lore.kernel.org/all/20160609152039.GB2836@rei/T/
- Gateway API route tie-breaking (oldest route, then namespace/name) (**single source**, a spec preview build): https://deploy-preview-2691--kubernetes-sigs-gateway-api.netlify.app/reference/spec
- Local evidence: the files listed at the top; `archive/cycles-0-25:docs/cycle10-implementation.md` sections 4, 7, 9; `docs/design/cycle13-source-controller.md` sections 2, 7;
  `archive/cycles-0-25:docs/cycle13-implementation-notes.md` section 3; `deploy/README.md` 5.5.

## 16. Decisions (2026-11-09)

The user accepted the recommended defaults for all 14 questions in section 15 (Q1-Q14). Notably: G4 (deliberate UDP drops) is approved while notifications have no enabled channel; the ts-analysis 1.2.0 purge endpoint is approved; routes switch only after all gates pass and the user approves; `legacy-bridge-events` is replaced only with the user's go-ahead after the 24 h comparison.
