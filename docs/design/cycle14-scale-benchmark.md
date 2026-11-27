# Cycle 14: scale benchmark, design

| | |
|---|---|
| Status | DESIGN (2026-11-09, architect). Nothing built, deployed or run. Proposed shared-file edits: `archive/cycles-0-25:docs/cycle14-shared-snippets.md` (not applied). |
| Plan sections validated | 5.2 (kopf at 2,000+ CRs), 5.4 (per-pod resources), 5.5 (rollout pacing), 5.6, 5.7 (density, shared-packing threshold), 5.8 (control plane, datastore threshold), 6.4 (local disk per source), 8.3 (multicast socket lookup) |
| Inputs read | `CLAUDE.md`; `docs/migration-plan.md` 2.6, 5, 6.3-6.4, 8, 9 (cycles 9-15), 10.3, 12; `docs/design/cycle9-*`, `archive/cycles-0-25:docs/cycle10-deploy-notes.md`, `archive/cycles-0-25:docs/cycle10-implementation.md` (connection audit), `docs/cycle13-*`, `docs/cycle15-*`; code of `probe-worker` 1.1.0, `source-controller` 1.0.5, `health-service` 1.0.1 (`kubecache.py`), `alarm-service` 1.0.0, `metrics-service` 1.0.1, `notification-service` 1.0.3 (bounded pools); `deploy/probe-worker/pod-template.yaml`, `deploy/source-controller/*`, `deploy/platform/{nats,cnpg,crds}`; `tests/cycle9/07b-synthetic-2000.sh`, `tests/cycle13/common.sh` (`gen_up`) |
| Environment | single node `tsanalyzer` (192.0.2.105), k3s v1.36.5 (embedded SQLite/kine), 88 CPU / 64 GB, `max-pods=250`, `rmem_max=134217728` (done, plan 12.2), shared PostgreSQL `si-pg` (`max_connections=100`), shared NATS (JetStream `max_file_store` 3072 MiB, about 80 MiB unreserved after cycle 15), KEDA, Gateway, NFS. 13 real sources (legacy-core + 13 shadow probes) live on the same node. |

Citation convention as in the plan: **[single source]** = one source only, **[unverified]** = inference or prior knowledge that a gate below must confirm.

---

## 0. Decisions at a glance

| # | Decision | Why |
|---|---|---|
| D1 | Everything runs in **two new isolated namespaces**: `si-c14-bench` (real bench pods: probes, generators, tools) and `si-c14-cp` (control-plane objects on fake nodes). Both carry the label `streaminsight.io/bench=c14`, a **ResourceQuota** and are deleted at the end. | The 13 real sources and every real release stay untouched; the quota is an API-server-enforced backstop that works even if every bench process misbehaves. |
| D2 | A **private bench NATS** (one pod, JetStream on an `emptyDir` with `sizeLimit`) carries all bench telemetry, KV and commands. The shared NATS is **read only** (guard reads the 13 real sources' KV and `/jsz`). | Shared JetStream has about 80 MiB unreserved; 2,000 sources would also feed the real metrics writer and the real notifier. Same pattern as cycle 9 `si9s-nats`. |
| D3 | A **private bench operator** (same `source-controller` image, its own Deployment in `si-c14-bench`, `SC_NAMESPACE` = the bench namespace, `SC_NATS_URL` = bench NATS, its own Lease, probe template from a bench ConfigMap via the existing `SC_TEMPLATE_DIR`). | The real operator only watches `streaminsight-ingest`; nothing it owns can be touched. The template override sets the bench priority class and (in `si-c14-cp`) the fake-node toleration without changing the production template. |
| D4 | Bench pods run with a new **PriorityClass `si-bench` (value -1000, `preemptionPolicy: Never`)**. | The production probe template uses `si-probe` (100000): bench probes with that class could preempt real pods when the node is full. With -1000, any real pod preempts bench pods, never the reverse ([pod priority](https://kubernetes.io/docs/concepts/scheduling-eviction/pod-priority-preemption/)). |
| D5 | Density is driven by the **(c) loopback test input** (`file://` + in-pod pacer -> `udp://127.0.0.1`), not by network senders. (b) SRT is run at small scale only; (a) multicast uses a **dummy interface with multicast loopback** and never `bond0`. | One node: a co-located network generator would compete with the probes it measures (one `srt-live-transmit` caller per listener, so N senders for N probes). The loopback input keeps the real socket/kernel-timestamp path of the probe and puts the sender cost (about 1-5 % of a core) in the same pod, where it is measured and subtracted. |
| D6 | The **2,000-CR control-plane test runs on fake nodes (kwok)**, after a 1-node pilot. Without kwok approval it falls back to 2,000 CRs with at most H real pods (H = pod headroom), and the report says which criteria were extrapolated. | 2,000 Running pods cannot exist on one node with `max-pods=250` and about 100 pods already there. kwok is the Kubernetes SIG Scheduling/Scalability tool for exactly this (fake nodes and pods, real API server, real scheduler, real controller). |
| D7 | An **in-cluster guard** samples every 5 s, applies HOLD / ABORT thresholds (section 7) and runs the teardown itself; a **reaper CronJob** tears down if the guard's heartbeat stops; every stage has a **deadline**. No measurement or safety loop runs on the workstation. | Flaky workstation link (cycles 9-15 lesson). |
| D8 | **Pod ceiling**: total non-terminal pods on the node <= **225 unattended**, <= **235 only with user approval**; the kubelet limit 250 is never approached. | Caller's constraint: 235 including existing pods. 10-15 slots stay free for real rollouts (`maxSurge: 1`), CNPG/KEDA jobs and the bench's own tool pods. |
| D9 | Hard PostgreSQL connection caps for **alarm-service 1.1.0** and **metrics-service 1.1.0** (psycopg_pool, the notification-service 1.0.3 pattern), verified on scratch releases in the bench before the real releases are upgraded. Server-side `connectionLimit` per role as a backstop (platform snippet). | `max_connections=100` is shared; both services open connections per request with no cap (cycle 10 audit). |
| D10 | health-service D2 (LIST pods/nodes/LiveSources every 5 s per replica) is measured at 2,000 and 5,000 pods with a scratch health-service pointed at `si-c14-cp`; a decision rule switches it to watch informers. | Cycle 15 deferred this to cycle 14. |

---

## 1. Scope, non-goals, corrections to the plan text

**In scope:** acceptance criteria 1-6 and 8 of plan cycle 14; health-service D2 (cycle 15 implementation note 10); the PostgreSQL connection caps for alarm-service and metrics-service (cycle 10 open item); NATS/KV/watch load from 2,000 CRs; root-disk growth per source (plan 6.4); NFS mounts at density (plan 7.5).

**Not in scope:** criterion 7 (two nodes, deferred by the user); any change to real sources, legacy-core, real releases, routes or production; any notification channel; KEDA (bench workloads are fixed-size).

**Corrections and clarifications to the plan's cycle 14 text** (proposed as snippet 1 in `archive/cycles-0-25:docs/cycle14-shared-snippets.md`):

| Plan text | Reality / correction |
|---|---|
| "235 probes per node" density steps | 235 was "250 minus about 15 system pods". The node now carries the staging platform (about 100 pods, measured at G0). The bench pod headroom is **H = 225 - (non-terminal pods at G0) - 6 (bench infrastructure pods)**. Steps above H are not run; criterion 1 is evaluated at `min(predicted, H, resource budget)` and the rest is extrapolated from per-pod costs. Full 235-pod saturation needs approval A5. |
| "2,000 CRs reconciled to Running ... at 10 pods/s" | Impossible on one node without fake nodes (D6). |
| (a) multicast senders "on a separate host or node" | No separate host exists inside the cluster; a sender on `bond0` would put bench multicast on the production media VLAN. Replaced by dummy-interface loopback (section 4.1). |
| (c) `file://<key>?realtime=1` | Implemented as a gated test input (probe-worker 1.2.0, source-controller 1.1.0), section 5.1. Production images and CRs cannot use it. |
| `net.core.rmem_max` prerequisite | Already done (plan 12.2: 134217728). |
| Telemetry 2 h at 2,000 sources | TELEMETRY is capped at 2 GiB: at 1.25 KB/s/source that is about **14 min** of retention at 2,000 sources (18 GB would be needed for 2 h). The bench measures the real bytes/message; the deliverable states the retention/size rule. |

---

## 2. Safety model

### 2.1 Isolation

| Shared thing | How the bench is isolated | Residual exposure |
|---|---|---|
| 13 real sources, legacy-core | Different namespaces; bench never creates objects in `streaminsight-*`; bench URLs are loopback/in-namespace only; bench multicast never on `bond0` | CPU, memory, softirq, disk contention on the node: guarded (section 7) |
| Real operator / registry / gateway / notifier / health-service | All use namespaced Roles on `streaminsight-ingest` (checked: `deploy/*/templates/rbac.yaml`), so bench CRs/pods are invisible to them | **Nodes are cluster-scoped**: fake kwok nodes are visible to the real operator (harmless: no multicast label) and the real health-service (node list; possible `NODE_STALE` shadow events, see Q6) |
| Shared NATS | Bench uses its own NATS (D2). Guard reads only (KV get/watch, monitor port 8222) | one read-only KV watcher connection |
| Shared PostgreSQL | Only stage T (telemetry writer) and G10 (cap tests) touch it, each in its own scratch schema (`c14bench_metrics`, `c14bench_alarms`), dropped by teardown | connections (budget section 11) and about 2-3 GB of rows on `local-path` for under 1 h |
| kube-apiserver / kine | Rate limits (operator 10 creates/s; driver token buckets), staged ramp, guard thresholds | API latency for real controllers during C stages: guarded |
| Pod slots | ResourceQuota `pods` in `si-c14-bench` = H; driver refuses creates above the node ceiling | none above the ceiling |
| Priority | `si-bench` -1000, `preemptionPolicy: Never` (D4) | none: real pods preempt bench pods |
| Root disk | bench NATS and pods use `emptyDir` with `sizeLimit`; no `ringBuffer: disk` at scale; guard aborts at disk thresholds | image layers of two bench images (about 1.5 GB) |
| NFS | bench PVC `si-media` (1 Gi, default class) in `si-c14-bench`; probes write nothing unless a capture is requested (never in the bench) | one extra NFS mount per bench probe (measured: plan 7.5) |
| External | bench NetworkPolicy: egress only to the bench namespace, bench NATS, kube-apiserver, `si-pg-rw` (T/G10 pods only); no internet, no 192.0.2.159 | none |

### 2.2 What must NOT be run on this node

1. **No multicast sender on `bond0`** or any physical interface, and no IGMP join for bench groups on a physical interface (production media VLAN). Bench groups are `239.255.14.0/24`, sent only on the dummy interface `si-bench0` with TTL 0.
2. **No connection to real source URLs** (SRT/RIST sources allow 10 receivers and the shadow probes already use some; memory note). No traffic of any kind to 192.0.2.159.
3. **No writes to the shared TELEMETRY/EVENTS/KV**, to real LiveSources, to ProbeRollout `default`, to real releases' settings or routes. No notification channel enabled; the bench deploys no notifier.
4. **No k3s/kubelet/containerd restart or flag change** (`max-pods`, `--cluster-cidr`, kine/etcd), no PostgreSQL restart (`max_connections` change is a separate, approved maintenance item: Q4), no cordon/drain, no taint on the real node.
5. **No `stress-ng`/CPU burners, no host `tc`/iptables/nft changes, no Multus/macvlan install, no packet capture of real traffic.**
6. **No 50 Mb/s profile at full predicted density** (125 x 490 MiB = 61 GiB) and **no `ringBuffer: disk` at scale** (emptyDir on the root disk, plan 6.4); both are capped by the per-stage resource budget.
7. **No NodePort/LoadBalancer/per-source Services**; bench SRT generators use one ClusterIP Service per generator pod at most.
8. **No workstation-driven loops**; the workstation only starts the in-cluster driver and reads results.
9. **No public-registry image pulls at scale**: two bench images (from ECR) are pre-pulled once by a single pod with `IfNotPresent`.

### 2.3 Approval matrix

| ID | Item | Scope | Why approval | Default recommendation |
|---|---|---|---|---|
| **A1** | Setup packet: namespaces `si-c14-bench` and `si-c14-cp` (PSA privileged: probe template uses AppArmor Unconfined and hostNetwork for M), ResourceQuotas, PriorityClass `si-bench`, ClusterRole+Binding for the bench operator (`nodes` get/list/watch, same rules as `source-controller-<ns>`), ClusterRole `si-c14-metrics-reader` (`nonResourceURLs: [/metrics]` get) for in-cluster apiserver histograms, bench ECR repos `streaminsight/si-loadgen` and the `probe-worker:*-bench` tag. **Includes approval of its own teardown (L3).** | cluster-scoped | CLAUDE.md: platform changes serially by the main session | approve |
| **A2** | Node prep for stage M: `ip link add si-bench0 type dummy; ip link set si-bench0 multicast on up; ip addr add 198.18.14.1/32 dev si-bench0` (198.18.0.0/15 is the benchmarking range, [RFC 2544](https://www.rfc-editor.org/rfc/rfc2544) appendix C.2.2). Not persistent (gone at reboot); removed by L3. | node, sudo | node-level network change | approve; stage M is skipped without it |
| **A3** | Only if stage M shows `softnet_stat` drops caused by loopback bursts: raise `net.core.netdev_max_backlog` (default 1000) to 5000 for the duration, restore after. | node sysctl | node-level sysctl | decide when the data shows it; default: do not change, report the drops |
| **A4** | kwok v0.8.0 in-cluster (controller Deployment in `si-c14-cp`, its CRDs, ClusterRole, `stage-fast`), pilot with 1 fake node, then up to 5 fake nodes (`kwok.x-k8s.io/node=fake:NoSchedule`, allocatable pods 1,100 each). Removed by L3. | cluster-scoped, visible to node watchers | new cluster component; fake Node objects | approve, after G0 shows no DaemonSet tolerates the kwok taint |
| **A5** | 235-pod saturation (node ceiling raised from 225 to 235 for stage P/D top steps, at most 2 h) | node capacity | leaves only 15 slots for real rollouts | approve only for one 2 h window when no deploy is queued |
| **A6** | Stage T: about 3 GB of scratch rows in shared PostgreSQL for under 1 h, up to 4 extra connections (same as cycle 9 Q5, approved there in principle) | shared PG | shared data store | approve |
| **A7** | Deploy alarm-service 1.1.0 and metrics-service 1.1.0 (caps) to the real releases (rolling, `maxUnavailable: 0`) after G10 passes on scratch | real releases | changes running services | approve (deployer, normal cycle flow) |

**Runs unattended** once A1 is granted: G0, G1, stage P up to the 225 ceiling, stage D (all profiles within budget), stage S, C1 (2,000 CRs, at most H real pods), R (rollout of the real bench pods), G9/G10 on scratch releases, automatic L1/L2 teardown. With A2: stage M. With A4: C2-C4. With A6: stage T.

---

## 3. Topology

```
si-c14-bench (PSA privileged, quota pods=H, priority si-bench)
  c14-nats          bench NATS 2.15.2, JetStream emptyDir 4Gi: TELEMETRY (10 min / 1 GiB), EVENTS (1 h / 256 MiB), KV SOURCE_STATE_SHADOW,
                    SOURCE_STATE (ttl 90 s, 256 MiB), KV C14_RESULTS
  c14-operator      source-controller 1.1.0 image, SC_NAMESPACE=si-c14-bench (or si-c14-cp in stage C), SC_TEMPLATE_DIR=/bench-templates (ConfigMap),
                    config.testInputs=true, own Lease, 1 replica (2 for the failover check in C2)
  c14-driver        stage runner (si-loadgen `drive`): creates CRs / fixture pods / generators, enforces ceilings and deadlines, writes results
  c14-guard         thresholds + teardown (section 7); heartbeat in ConfigMap c14-guard
  c14-reaper        CronJob */2 min: teardown if the guard heartbeat is older than 90 s or the global deadline passed
  c14-nodeprobe     hostPID, hostNetwork, read-only hostPath (/sys/fs/cgroup, /proc via hostPID, /var/lib/rancher/k3s/server/db, /var/log/journal),
                    AppArmor Unconfined, CAP_SYS_PTRACE only (smaps_rollup of shims); publishes node samples every 5 s to bench NATS
  c14-collector     subscribes bench TELEMETRY/KV, scrapes nodeprobe, operator /metrics, apiserver /metrics (A1), bench NATS /varz /jsz, CNPG :9187;
                    writes per-stage summaries to KV C14_RESULTS and a JSONL file on a 2Gi PVC (nfs) for the report
  probe pods        created by c14-operator (stages D, S, R) or by the cycle 12 fixture renderer (stage M), image probe-worker:1.2.0-bench
  c14-gen-srt-*     stage S: SRT listener generators (si-loadgen), each serving 25 streams
  c14-mcast-tx      stage M: multicast sender, hostNetwork, sends on si-bench0 only
  c14-sleep-*       stage P: pods with `sleep` (overhead only)
si-c14-cp (PSA privileged, quota pods=5,100, pod-count quota only: fake pods carry the operator-sized requests but use no real resources)
  kwok-controller   (A4); fake nodes c14-kwok-0..4
  c14-kvsim         simulates N probes for pods on fake nodes: KV state every 2 s, telemetry 1 Hz, answers set_active
  c14-hs            scratch health-service 1.0.1 (namespaces=[si-c14-cp], KV = bench NATS, own schema hs14scratch, events to a bench subject)
  LiveSource CRs    2,000 (C2/C3), pods on fake nodes only
```

---

## 4. `si-loadgen` (new, test-only: `services/si-loadgen/`, image `streaminsight/si-loadgen`)

Python 3 (stdlib + nats-py), plus `srt-live-transmit` and `ffmpeg` from `si-media-base` for asset build and SRT. One image, sub-commands.

### 4.0 Shared building block: the TS asset and the pacer

- **Asset build** (at image build, Kaniko): `ffmpeg` encodes a 10 s CBR service per profile (testsrc2 + sine, H.264 + AAC, `-muxrate` = profile, `pcr_period 40`), stored in the image at `/opt/si-loadgen/ts/<mbps>.ts` (5, 20, 50 Mb/s: 6, 25, 63 MB). The SRT/RIST and multicast senders and the in-pod pacer all read these files, so no NFS reads happen at density.
- **Pacer** (`si-loadgen pace`): reads the file once into memory, emits 1316-byte datagrams (7 TS packets) at an exact rate (absolute-deadline scheduling, `clock_nanosleep`-style busy-free sleep, burst <= 8 datagrams), and on every loop **rewrites continuity counters per PID and adds the loop offset to PCR, PTS and DTS**, so the stream is continuous forever (no CC error, no PCR/PTS jump at the loop point). Null packets (PID 0x1FFF) pad to the target rate as `tests/cycle13/d_gen.py` does. A self-check mode (`--verify`) counts CC/PCR discontinuities in its own output; the gate subtracts these ("CC errors not present in the generator", criterion 1).
- Pacer output: one or many destinations (`--dest host:port` repeated), one socket per destination, same packets.
- Pacer CPU is reported by the probe's resource tracker per process (the probe already samples its child processes for KV `cgroup`); the collector subtracts the pacer process from the pod's CPU/RSS for the analysis-only figures.

### 4.1 (a) Multicast: dummy-interface loopback (stage M, needs A2)

- `c14-mcast-tx`: hostNetwork pod, `NET_RAW` (for `SO_BINDTODEVICE`), one process per 50 groups. Each socket: `IP_MULTICAST_IF` = 198.18.14.1 (`si-bench0`), `IP_MULTICAST_TTL` = 0, `IP_MULTICAST_LOOP` = 1, `SO_BINDTODEVICE si-bench0`. Groups `239.255.14.1..235`, port 5000 (common-port runs) or 5000+i (distinct-port runs), profile 5 Mb/s (packet rate matters more than bitrate for socket lookup).
- Why it is safe: with loopback enabled the kernel delivers a local copy to joined sockets on the host ([IP_MULTICAST_LOOP](https://man7.org/linux/man-pages/man2/IP_MULTICAST_LOOP.2const.html)); TTL 0 keeps it off any link (the default TTL of 1 already means "local network only", [IP_MULTICAST_TTL](https://man7.org/linux/man-pages/man2/IP_MULTICAST_TTL.2const.html); TTL 0 = host only is **[unverified]**); and the dummy driver discards everything transmitted ([dummy.c](https://codebrowser.dev/linux/linux/drivers/net/dummy.c.html), **[single source]**). The probes join on `si-bench0`, so their IGMP reports go to the dummy device, not to the switch.
- **Proof before load (G4 step 0, mandatory)**: with one sender and one probe for 60 s: `/proc/net/igmp` shows 239.255.14.x only on `si-bench0`; `bond0` and every physical NIC's TX packet counters grow by no more than their 60 s baseline (+-1 %); the `si-bench0` TX counters are recorded (with TTL 0 the kernel may not hand the datagrams to the device at all [unverified]); the probe's KV shows `running` and the right bitrate. Any bench group seen on a physical interface -> ABORT and L3 removal of `si-bench0`.
- Receivers: probe pods from the **cycle 12 fixture renderer** (`tests/cycle12/fixture/fixture.py`) with `interface: si-bench0`, namespace `si-c14-bench`, priority `si-bench`, owner = a bench CR (the bench operator is scaled to 0 during M, because its multicast check requires `streaminsight.io/if-media=si-bench0` on the node, which would conflict with the real `bond0` label). `bindGroupAddress` false/true per run (`PROBE_BIND_GROUP_ADDRESS`).
- Caveat recorded in the report: loopback multicast skips NIC/RSS/IRQ; softirq is raised on the sender's CPU (`netif_rx` backlog), so the result isolates the per-port socket-lookup cost (the question in plan 8.3) but not NIC interrupt cost.

### 4.2 (b) SRT listener senders (stage S)

- `srt-live-transmit` accepts **one caller per listener** ([srt-live-transmit docs](https://github.com/Haivision/srt/blob/master/docs/apps/srt-live-transmit.md)), so a generator needs one listener per probe.
- `c14-gen-srt-<k>` pod: one pacer process fanning out to 25 local UDP ports, 25 `srt-live-transmit udp://:60xx srt://:90xx?mode=listener&latency=120` processes, one ClusterIP Service with 25 UDP ports. Bench CRs: `srt://c14-gen-srt-<k>.si-c14-bench.svc:90xx` (class `cni`).
- Scale limited to 100 sources (4 generators) at 20 Mb/s: sender CPU (about 8-12 % of a core per stream from production `srt-live-transmit` figures, plan 2.6) is a cost the node pays twice in this setup. Generator CPU is measured and excluded from the probe figures; the stage gives the **SRT delta** (probe CPU/RSS with SRT minus the loopback-input figure at the same bitrate), which is then applied to the density table.

### 4.3 (c) Loopback test input (stages P-D, R, density)

- CR: `url: file:///opt/si-loadgen/ts/20.ts?realtime=1&mbps=20`, `interface: ""`, all required fields (as `tests/cycle15` `livesource_yaml` after the D-7 fix).
- source-controller 1.1.0 with `config.testInputs: true` classifies `file://` as class `cni` (no hostNetwork, no ports); with the default `false` it refuses with `ConfigValid=False TestInputDisabled`.
- probe-worker 1.2.0 with `PROBE_TEST_INPUTS=1` (set only in the bench `probe-worker-settings` ConfigMap) starts the pacer (`PROBE_TEST_PACER`, default `/opt/si-loadgen/bin/si-pace`, present only in the `-bench` image) as a supervised child sending to `127.0.0.1:<free port>`, and hands the **unmodified receiver child** `udp://127.0.0.1:<port>`. So the receiver uses the same socket path, `SO_RCVBUF`, kernel timestamps and drop counters as a real unicast input; only the NIC is missing. Without the env or without the pacer binary, `file://` is a `ConfigError` (production cannot use it).
- Image `probe-worker:1.2.0-<sha>-bench` = `FROM probe-worker:1.2.0-<sha>` + `COPY` si-loadgen pacer + TS assets. The production image is unchanged.

### 4.4 Probe simulator for fake nodes (`si-loadgen kvsim`, stages C2-C4)

- Watches pods in `si-c14-cp` (Role: pods get/list/watch). For every pod that kwok marks Running it behaves like probe-worker 1.1.0 on the bench NATS: KV `SOURCE_STATE_SHADOW`/`SOURCE_STATE` put every 2 s with the real value shape and size (taken from a real bench probe's KV entry in stage D, about 2-5 KB), telemetry 1 Hz on `si.v1.telemetry.sample.<source>` with the real message shape (cycle 9 `d_synth.py` shape), and answers `si.v1.probe.ctl.<pod_uid>.set_active`. It stops a pod's publications when the pod is deleted. So make-before-break rollouts on fake nodes complete exactly as on real ones.
- Sharded: one kvsim pod per 1,000 simulated sources (asyncio; 500 KV puts/s and 1,000 msg/s per pod).

### 4.5 Telemetry synthesizer (stage T)

Reuses `tests/cycle9/d_synth.py` (moved into si-loadgen as `synth`), same message shape, 2,000 sources x 1 Hz, spread over each second, ts = send time.

### 4.6 Driver, guard, collector, nodeprobe, reaper

All are si-loadgen sub-commands (`drive`, `guard`, `collect`, `nodeprobe`, `reap`). Section 6 lists what each measures; section 7 the guard; section 12 the teardown. The driver reads a stage plan (YAML in a ConfigMap), so a stage can be re-run alone (`STAGE=D20 si-loadgen drive`).

---

## 5. Code changes for the coder (cycle 14 branch)

| Service | Version | Change | Default behaviour change |
|---|---|---|---|
| `si-loadgen` | 0.1.0 (new) | section 4, chart `deploy/si-loadgen/` (bench infra: NATS, operator Deployment + template ConfigMap, guard, reaper, nodeprobe, collector, quotas, NetworkPolicy; values for both namespaces); `tests/cycle14/` gate scripts | n/a |
| `probe-worker` | 1.2.0 | `file://` test input behind `PROBE_TEST_INPUTS=1` + `PROBE_TEST_PACER` (4.3); `-bench` image variant (Dockerfile stage, `prepare-context.sh --bench`) | none (env unset) |
| `source-controller` | 1.1.0 | `config.testInputs` (bool, default false): `file://` -> class `cni`; refuse otherwise. Also expose `si_reconcile_e2e_seconds` (CR event -> action done) and `si_watch_events_total{kind}` | none |
| `alarm-service` | 1.1.0 | hard PostgreSQL cap (11.2) | adds 503 under pool exhaustion |
| `metrics-service` | 1.1.0 | hard PostgreSQL cap (11.2) | adds 503 under pool exhaustion |
| `health-service` | unchanged in this cycle | D2 measured; if G9 fails, 1.1.0 (watch informers) becomes a cycle 15 follow-up | none |

Template override (no code): `deploy/si-loadgen/bench-templates/pod-template.yaml` is generated by the chart from `deploy/probe-worker/pod-template.yaml` with exactly three changes: `priorityClassName: si-bench`, `namespace` placeholder, and (cp only) the kwok toleration + `nodeAffinity type In [kwok]`. A chart test asserts the diff is exactly that, so the bench measures the production template.

---

## 6. Measurement collection (all in-cluster)

| Measure | Where it comes from | Collector |
|---|---|---|
| Per-pod CPU, RSS, `memory.stat` (`anon`, `file`, `sock`, `kernel`), `memory.peak`, cpu throttling | cgroup v2 files of each bench pod under `/sys/fs/cgroup/kubepods.slice/...` (nodeprobe, 5 s); `sock` = "memory used in network transmission buffers" ([cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)) | nodeprobe |
| Per-process split inside a probe pod (supervisor, receiver child, pacer, srt tool) | probe KV `cgroup`/process fields (probe-worker 1.1.0 tracker) | collector (bench KV) |
| Receive-loop lag p50/p99, socket drops, CC/TEI/sync errors, bitrate | probe telemetry row (`receiver_lag_ms`, `socket_drops`, `cc_errors`...) on bench TELEMETRY | collector |
| Node: CPU by mode incl. softirq, per-CPU softirq share, `/proc/softirqs` NET_RX, `/proc/net/softnet_stat` (processed, dropped, time_squeeze), `/proc/net/snmp` Udp (InDatagrams, RcvbufErrors, InErrors), NIC counters, PSI (`/proc/pressure/{cpu,memory,io}`), MemAvailable, root-fs free | `/proc`, `/sys` (host via hostPID/hostPath) | nodeprobe |
| Per-pod overhead: `containerd-shim-runc-v2` PSS (`smaps_rollup`), pause container cgroup, k3s process CPU/RSS, containerd CPU/RSS | `/proc/<pid>` via hostPID (`CAP_SYS_PTRACE`, AppArmor Unconfined: cycle 11 saw `ptrace read` denials otherwise) | nodeprobe |
| k3s server CPU/RSS, kine `state.db` size and WAL | `/proc/<k3s pid>`, `stat` of `/var/lib/rancher/k3s/server/db/state.db*` (read-only hostPath) | nodeprobe |
| API latency: server side | `apiserver_request_duration_seconds` histogram by verb/resource from `/metrics` (ClusterRole in A1), scraped every 15 s, deltas per stage; also `apiserver_longrunning_requests` (watches), `apiserver_storage_objects` | collector |
| API latency: client side (always available) | driver/kvsim time every create/patch/delete/list they issue; token bucket waits excluded | driver |
| Pod create-to-running | `creationTimestamp` -> `status.containerStatuses[].state.running.startedAt` of each bench pod, and to "probe receiving" (first KV `running`) | collector |
| Operator: reconcile duration, queue depth, actions, API writes, limiter waits, e2e | operator `/metrics` (`si_reconcile_duration_seconds`, `si_reconcile_queue_depth`, `si_api_writes_total`, `si_limiter_wait_seconds`, new `si_reconcile_e2e_seconds`) | collector |
| Edit-to-action latency | driver patches a CR (`spec.limits.dfMs`) and times until the replacement pod exists / until KV shows the new pod active | driver |
| NATS load | bench NATS `/varz` (in/out msgs and bytes, CPU, mem), `/connz` per connection (each watcher's out bytes), `/jsz` (stream and KV bytes); shared NATS `/jsz` and `/varz` read-only for the guard | collector, guard |
| Metrics writer lag | scratch writer `metrics_writer_lag_seconds` + row count check (cycle 9 `d_lag.py`) | collector |
| PostgreSQL connections | CNPG exporter `cnpg_backends_total{usename,datname,application_name,state}` on the instance port 9187 ([CNPG monitoring](https://cloudnative-pg.io/docs/1.28/monitoring/), [default queries](https://github.com/cloudnative-pg/cloudnative-pg/blob/main/config/manager/default-monitoring.yaml)); fallback `SELECT usename, datname, count(*) FROM pg_stat_activity WHERE backend_type='client backend' GROUP BY 1,2` with the scratch metrics role (the session's existence, user and database are visible to every role, [PostgreSQL stats views](https://www.postgresql.org/docs/17/monitoring-stats.html)) | collector, guard |
| Root-disk growth per source | `statvfs` of `/` + `pg_total_relation_size` of the scratch schema + bench NATS `/jsz` bytes | collector |
| NFS mounts at density | `/proc/self/mountinfo` count of NFS mounts, mount time from pod events (`kubelet` `Started` - `Scheduled`), NFS client RPC stats (`/proc/net/rpc/nfs`) | nodeprobe |
| Real-source health (guard) | shared KV `SOURCE_STATE_SHADOW`/`SOURCE_STATE` for the 13 real CRs; real probes' `receiver_lag_ms`/`socket_drops` from the KV value; legacy-core `GET /api/status` in-cluster; restart counts of every non-bench pod on the node (pod list, read-only, existing namespaces) | guard |

Sampling: nodeprobe 5 s; scrapes 15 s; telemetry continuous. Each stage records a 10 min baseline before its first step and a 5 min tail after teardown of the step. Results: KV `C14_RESULTS` (latest summary per stage) and JSONL on the collector PVC; `tests/cycle14/report.py` turns them into the capacity table.

---

## 7. Guard: abort thresholds

Evaluated every 5 s on rolling windows. **HOLD** = the driver stops adding load and keeps the current step; the step resumes when the condition clears for 2 min (at most 2 HOLDs per stage, the third is ABORT). **ABORT** = teardown L1 at once (section 12), stage marked failed, the guard keeps watching until the node is back to baseline (+-10 % CPU, +-2 GiB memory, pods = baseline + bench infra).

Baselines are taken at G0 over 30 min (mean and p99 of each measure); thresholds below are absolute unless "over baseline".

| Resource | HOLD | ABORT | Notes |
|---|---|---|---|
| Node CPU busy (all CPUs, 60 s avg) | > 75 % | > 85 % for 30 s | of 88 CPUs |
| Softirq share on any one CPU (30 s) | > 60 % | > 80 % | protects the real multicast receivers |
| PSI cpu `some avg10` | > 20 | > 40 | |
| MemAvailable | < 12 GiB | < 8 GiB | kubelet hard eviction `memory.available<100Mi` [unverified for k3s] stays far away |
| PSI memory `full avg10` | > 1 | > 5 | |
| Root filesystem free | < 30 GB | < 22 GB or < 20 % | eviction `nodefs.available<10%`, `imagefs.available<15%` defaults [unverified for k3s] |
| Non-terminal pods on the node | >= 222 | >= 228 (>= 236 with A5) | driver hard ceiling 225 (235 with A5); quota in `si-c14-bench` |
| **Any real pod restarted, OOM-killed, evicted or Pending** (not in `si-c14-*`) | | **ABORT** | |
| **Real sources**: any of the 13 KV states leaves `running` (if running at baseline); any real probe `socket_drops` > 0 or `receiver_lag_ms` p99 > 50 ms over 60 s; legacy-core `/api/status` changes a stream from live to non-live | HOLD 30 s | ABORT after 30 s | SRT reconnects happen in production (933/day): the 30 s HOLD avoids aborting on a normal reconnect; two in one stage -> ABORT |
| Node `Udp RcvbufErrors` / `InErrors` delta, excluding bench sockets | | > 0 in 60 s above the G0 baseline rate | bench sockets are identified via `/proc/net/udp` inode -> bench pod |
| PostgreSQL client backends (sum, `si-pg`) | > 65 | > 80 | stage T/G10 stop their scratch writer/load first |
| Shared NATS: JetStream bytes used | grows > 20 MiB over baseline | grows > 50 MiB, or reserved > 3,040 MiB | the bench never writes there; growth means a leak |
| Bench NATS store | > 75 % of its 4 GiB emptyDir | > 90 % | |
| API mutating latency p99 (server histogram, or client side if A1 RBAC absent), 60 s | > 1 s | > 3 s, or > 5 HTTP 429/5xx in 60 s | SLO 1 s ([SIG Scalability SLOs](https://github.com/kubernetes/community/blob/master/sig-scalability/slos/slos.md)) |
| API LIST latency p99 (namespace scope), 60 s | > 5 s | > 15 s | SLO 30 s for namespace/cluster scope (same source) |
| k3s server process CPU (2 min avg) | > 6 cores | > 12 cores | cycle 11 burst peak 5.7 cores |
| kine `state.db` + WAL | > baseline + 1 GiB | > baseline + 2 GiB | |
| `/readyz` of the apiserver | | fails twice in 30 s | |
| Guard itself | | heartbeat older than 90 s -> reaper runs L1 | |
| Stage deadline | | stage time > plan + 50 % | driver and reaper |

---

## 8. Staged plan

Order is chosen so each stage needs only what earlier stages proved, and the risk grows step by step. Every step: create -> wait until all bench pods Running and probes `running` (timeout 10 min) -> 5 min settle -> hold -> record -> next. Admission rule for each step: `bench requests (CPU, memory) after the step <= min(quota, 0.8 x (node allocatable - non-bench requests at G0) - 8 CPU - 8 GiB)` and pods <= ceiling; otherwise the step is skipped and the stage's top step is the last admitted one.

| Stage | What | Steps | Hold | Needs | Unattended? |
|---|---|---|---|---|---|
| **S0** | G0 baseline + preconditions (read-only), 30 min | | 30 min | nothing | yes |
| **S1** | Infra up (bench NATS, operator at 0 CRs, guard, reaper, nodeprobe, collector), **G1 guard self-test**: synthetic breach (guard test mode lowers the pod threshold to baseline+3, driver creates 4 sleep pods) -> L1 teardown within 60 s; reaper test (guard paused) | | 20 min | A1 | yes |
| **P** | Per-pod overhead: `sleep` pods (si-loadgen image, 1m/8Mi requests) | 0, 25, 50, 100, min(150, H), H | 10 min each | A1 (A5 to fill to 235) | yes |
| **D5** | Density, loopback input, 5 Mb/s, 60 s ring | 10, 50, 100, 150, top | 30 min, top 2 h | A1 | yes |
| **D20** | same, 20 Mb/s | 10, 50, 100, top (budget) | 30 min, top 2 h | A1 | yes |
| **D50** | same, 50 Mb/s | 10, 25, 50, top (budget; about 60-80 expected) | 30 min, top 1 h | A1 | yes |
| **M** | Multicast lookup: step 0 proof (4.1), then 50 / 100 / min(235, H) sockets on one port, INADDR_ANY then group bind; plus 100 sockets on distinct ports | 7 runs | 10 min each | A1 + A2 | yes once step 0 passes |
| **S** | SRT callers 20 Mb/s | 10, 50, 100 | 30 min | A1 | yes |
| **R** | Rollout of the top D20 population (or 100 pods) at `maxUnavailable` 5 %: new image tag (re-tag of the same digest), then rollback | 1 rollout + 1 rollback | until done | A1 | yes |
| **C1** | 2,000 CRs, 1,900 `enabled: false` + up to 100 enabled loopback (real pods); then enable/disable waves; status writes, reconcile e2e, informer memory | 500, 1,000, 2,000 CRs | 15 min each | A1 | yes |
| **C2** | kwok pilot (1 fake node, 50 pods, 15 min: real pod networking and the 13 sources unchanged, no k3s/flannel errors above baseline), then 2,000 enabled CRs on 2 fake nodes at 10 pods/s; operator failover once (2 replicas) | 2,000 | 30 min steady | A1 + A4 | yes after pilot |
| **C3** | Rollout of 1,000 sources at 5 % on fake nodes (kvsim makes make-before-break real) + rollback | 1,000 | until done | A4 | yes |
| **C4** | health-service D2: scratch `c14-hs` (3 replicas, 5 s LIST) at 2,000 pods, then 5,000 pods (3,000 extra bare kwok pods created by the driver at 20/s) | 2,000, 5,000 | 20 min each | A4 | yes |
| **T** | Telemetry: 2,000 x 1 Hz into bench NATS, scratch metrics writer (1.1.0) on schema `c14bench_metrics` in shared PG, plus kvsim KV load (C2 population) and the operator/health-service watchers at the same time | 1 | 5 min warm + 30 min | A1 + A6 (+A4 for the combined KV load) | yes |
| **G10** | PG caps on scratch alarm-service 1.1.0 / metrics-service 1.1.0 releases in `si-c14-bench` | | 20 min | A1 (+A6 schemas) | yes |
| **Z** | Teardown L1 + L2, final-state check (G13) | | 20 min | A1 | yes; L3 by the main session |

Stages M, C2-C4 and T are skipped (not failed) when their approval is missing; the report then states the criterion as "not measured".

**Interplay with other cycles:** run S0 only after cycle 15's 24 h shadow comparison window has closed (earliest 2026-11-10 15:54 UTC, 2026-11-11 about 20:25 UTC on 1.0.1), because bench load can raise node UDP counters that cycle 15 G9 compares, and CLAUDE.md requires one cluster test at a time on a quiet node.

---

## 9. Gates (`tests/cycle14/`)

Each gate maps to a plan criterion (C1-C8). "Measured at N" means at the highest admitted step.

| Gate | Pass criterion |
|---|---|
| **G0 preconditions** | node Ready; pods on node counted, H computed and >= 50 (else stop and ask); 13 real CRs and 13 real probes `running`; legacy-core 13 streams; no DaemonSet tolerates `kwok.x-k8s.io/node` (else C2-C4 skipped); shared NATS reserved <= 2,992 MiB; PG backends <= 45; root-fs free >= 40 GB; no other cycle's cluster test running (no `si-c1*-scratch` load pods active); bench images present in ECR; baselines recorded |
| **G1 safety harness** | guard trips on the synthetic breach and L1 leaves 0 bench workload pods within 60 s; reaper does the same within 3 min with the guard paused; quota refuses pod H+1; a bench probe pod has priority -1000; bench NetworkPolicy blocks egress to 192.0.2.159 and to the internet (connect attempt from a tools pod fails) |
| **G2 per-pod overhead (C2)** | slope of (node used memory - bench container RSS) over pod count <= **25 MB per pod**; shim PSS per pod reported; (k3s + containerd CPU) increase at H pods <= **5 % of node CPU** scaled to 235 linearly; if above, the report gives the measured cost vs the shared-packing fallback |
| **G3 density (C1)** | for D5/D20/D50 at the top admitted step (target: plan 5.7 density +-10 % where admitted): for 2 h, **0 socket drops, 0 CC errors not produced by the generator, receive-loop lag p99 < 50 ms**; per-pod CPU and memory within 20 % of the cycle 13 model (75m + 9m x Mb/s; 75 Mi + 1.06 x ring + 10 Mi tool); `memory.stat sock` p99 reported (confirms or refutes the "kernel receive buffer charged to the cgroup" assumption, plan 5.4) |
| **G4 multicast (C3)** | step 0 isolation proof passes; softirq CPU per 50 sockets on one port, INADDR_ANY vs group bind, reported with packet rate; rule: if INADDR_ANY costs > **10 % of a core per 50 sources** more than group bind, `bindGroupAddress` becomes the default (plan edit); 0 socket drops on the bench probes at each run |
| **G5 SRT delta** | per-pod CPU/RSS delta of SRT caller vs loopback at 20 Mb/s reported; 0 drops/CC errors at 10/50/100 |
| **G6 control plane (C4)** | C2: 2,000 CRs -> 2,000 pods Running (fake) within **5 min** at 10 pods/s (about 200 s of pacing); API mutating p99 **< 1 s** per (resource, verb) for pods/livesources/status; k3s server CPU p95 **< 50 % of the control-plane budget** (default budget 8 cores, Q7) during the 30 min steady state; operator reconcile p99 **< 5 s** and edit-to-action p99 < 5 s at 2,000; leader failover at 2,000: takeover <= 20 s, 0 pod deletions, relist time reported; status writes per CR per 30 min at steady state reported against the 0.5 target (cycle 13 F-14). Failing the reconcile criterion triggers the Go controller-runtime fallback decision (plan 5.2). C1 without kwok: the same criteria for the CR side (status/reconcile at 2,000 CRs) and pods only up to H |
| **G7 rollout (C5)** | C3: 1,000 sources at 5 % complete within **30 min**, simulated gap per source <= 5 s, rollback complete within 30 min; R (real pods): rollout and rollback of the real bench population complete, **real telemetry gap <= 5 s** per source, 0 container restarts, never more than 5 % mid-replacement (sampled from operator metrics, not a 5 s pod poll: cycle 13 G12 open check) |
| **G8 telemetry (C6)** | T: writer lag p99 **< 5 s** and max < 5 s for 30 min at 2,000 x 1 Hz, 0 lost rows (3.6 M), bench NATS CPU/memory and bytes/message reported; KV load: puts/s, bytes/s, and per-watcher (operator, health-service, notifier-like passive watcher) CPU and memory at 2,000 sources reported; TELEMETRY retention at 2,000 sources computed from measured bytes |
| **G9 health-service D2** | at 2,000 and 5,000 pods: LIST pods p99, response bytes, k3s CPU attributable (step delta with c14-hs at 0 vs 3 replicas), c14-hs CPU/RSS. **Rule**: if at 5,000 pods the 3-replica poll costs > 1 core of k3s CPU, or LIST p99 > 1 s, or c14-hs RSS > 400 MiB, health-service must switch to watch informers before cycle 16 (follow-up recorded in the plan) |
| **G10 PG caps** | scratch alarm-service 1.1.0 and metrics-service 1.1.0, 1,000 requests at 40 concurrent per release on mixed routes (cycle 10 G13 pattern): per-pod connections (by `application_name`) **<= cap** at every 0.5 s sample; excess requests get 503 within the pool timeout, never a hang; leader/writer paths never starved (writer lag stays < 5 s during the burst); connections fall back to `min_size` after `max_idle`; server total stays < 65 |
| **G11 local disk (plan 6.4)** | bytes per source per hour for `samples_1s` (scratch schema) and NATS per source, compared with the 6.4 table; the per-source footprint is updated in the plan if off by > 25 % |
| **G12 no impact (whole run)** | 0 ABORTs caused by real-source criteria; over the whole run: 0 restarts/OOMs/evictions of non-bench pods; 13 real sources' KV continuity (gaps only explained by SRT reconnects also seen by legacy-core); shared NATS bytes unchanged within 5 MiB; real metrics/alarm tables contain no `c14`/`bench` source ids; no notifier delivery rows created; production untouched (not contacted) |
| **G13 teardown** | after L1+L2: 0 objects labelled `streaminsight.io/bench=c14` outside the two namespaces; schemas `c14bench_*` and `hs14scratch` dropped; bench NATS gone; node back to baseline (pods, MemAvailable +-2 GiB, root-fs +-2 GB not counting image layers); after L3 (main session): namespaces, PriorityClass, ClusterRoles, kwok and fake nodes, `si-bench0` gone; `kubectl get nodes` = 1 |
| **G14 deliverable (C8)** | capacity table (sources per node by profile and node shape), shared-packing threshold, datastore threshold (SQLite -> embedded etcd / external), TELEMETRY sizing rule, PG connection budget; all written as plan edits by the main session |

Criterion C7 (two nodes) stays deferred.

---

## 10. Control-plane and watch load from 2,000 CRs

What is generated at 2,000 sources (C2 + T together):

| Load | Source | Expected (to be measured) |
|---|---|---|
| Objects | 2,000 LiveSource + 2,000 Pods (+ 0 Secrets) + Events (rate-limited 5/s) | about 4,000 objects; `apiserver_storage_objects` and kine size recorded |
| Pod writes | create 10/s burst; kwok status updates (one per pod start); operator annotation patches | burst only; steady writes about 0 |
| CR status writes | operator, phase changes only (cycle 13: 1.04 per CR per 30 min found, target 0.5) | measured per 30 min |
| Watches | bench operator (LiveSources, Pods, Nodes, ProbeRollouts), kvsim (Pods), c14-hs (LIST every 5 s x 3 replicas: pods, nodes, LiveSources) | `apiserver_longrunning_requests`, LIST p99 and bytes |
| KV `SOURCE_STATE_SHADOW` | 2,000 keys x 1 put / 2 s = 1,000 puts/s x 2-5 KB = 2-5 MB/s in; each watcher (operator, c14-hs, a passive "notifier" watcher) receives the full stream | bench NATS `/connz` out bytes per watcher; watcher CPU/RSS |
| Telemetry | 2,000 msg/s x about 1.25 KB (row projection) = 2.5 MB/s in; one ordered consumer (writer) | lag, NATS CPU |
| Commands | `set_active` during C3 rollouts only | request-reply latency p99 |

The three KV watchers (operator, health-service, notifier) take the same load (cycle 15 design table); it is measured once here for all three and the per-watcher CPU is extrapolated to 5,000.

---

## 11. Shared PostgreSQL: measuring connections, and the hard caps

### 11.1 Measuring

- Server-side truth: `cnpg_backends_total` on `si-pg-1:9187` (no credentials, scraped by the collector and the guard; the bench NetworkPolicy allows egress to that port only; if the `streaminsight-data` ingress policy blocks it, fall back to the `pg_stat_activity` query with the scratch metrics role, which sees every session's user and database).
- Breakdown kept per `usename` (one role per service) and `application_name` (the capped services set `<service>-api`/`-ingest`/`-writer`).
- G0 records the steady per-role count for 30 min; G10 records the peak per role under load; the report fills the budget table below with measured numbers.

### 11.2 Hard caps (alarm-service 1.1.0, metrics-service 1.1.0)

Same design as notification-service 1.0.3 (`services/notification-service/src/notification_service/store.py`): `psycopg_pool.ConnectionPool`, lazily opened, `min_size=1`, `max_size=cap`, `timeout` -> `PoolTimeout` -> HTTP **503** `{"error": "database busy; try again"}` with `Retry-After: 1`, `max_idle` 120 s, `max_lifetime` 1800 s, `check=ConnectionPool.check_connection`, `search_path` set in `configure`, `application_name` per pool. Separate pools for request threads and for the background path, so an API burst can never starve ingest.

| Service / process | Today | 1.1.0 cap per pod | Env / chart value |
|---|---|---|---|
| alarm-service api (HPA 2..6) | new connection per operation, unbounded `ThreadingHTTPServer` | **3** (api pool), timeout 5 s | `AS_DB_POOL_MAX=3`, `AS_DB_POOL_TIMEOUT_S=5`; chart `db.poolMax`, `db.poolTimeoutSeconds` |
| alarm-service ingest (1 replica) | per operation | **2** (bg pool: cursor + batch) | `AS_DB_POOL_MAX=2` in the ingest Deployment |
| metrics-service api (HPA 2..6) | idle pool of 4 (`MS_DB_POOL`), extra connections opened when empty: no cap | **3**, timeout 5 s; `MS_DB_POOL` kept as an alias of the idle minimum | `MS_DB_POOL_MAX=3`, `MS_DB_POOL_TIMEOUT_S=5` |
| metrics-service writer (1 replica) | persistent applier connection + per-operation others | **3** (applier, anti-entropy, partitions) | `MS_DB_POOL_MAX=3` |

Also in both: a bounded in-flight request limit in the HTTP server (`*_HTTP_MAX_INFLIGHT`, default 32 per pod; above it 503 at once), so threads do not pile up behind the pool. Chart guard: `helm template` fails when `poolMax x autoscaling.maxReplicas + poolMax (surge) + 2 (migrate Job)` exceeds `db.roleBudget` (default alarms 28, metrics 30, the worst cases of 11.3 rounded up), and the same number is proposed as the role's `connectionLimit` (snippet 3).

### 11.3 Budget against `max_connections=100`

| Role | Steady (G0 measures) | Worst case with caps (HPA max + surge + Job) |
|---|---|---|
| alarms | | api 6 x 3 + 3 + ingest 2 + 2 + Job 2 = 27 |
| metrics | | api 6 x 3 + 3 + writer 3 + 3 + Job 2 = 29 |
| notify (capped 5) | 8-12 (cycle 10) | 3 x 5 + Job 2 = 17 (+5 scratch) |
| health (capped 5) | | 5 x 5 + Job 2 = 27 |
| scte35 (soft pool 4, **no hard cap**) | | unbounded (6 pods) |
| catalog, analysis, pq, mediabatch, mediainspector (**connection per operation, no cap**) | | unbounded |
| superuser / CNPG instance manager / exporter | 3-5 | 3 reserved + about 3 |

The capped worst case of the four capped services alone is about 100: **caps make the risk visible but do not close it**. Recommendation (Q4): (1) caps in alarm and metrics now (this cycle); (2) the same pattern for scte35, catalog, analysis, pq, media-batch and media-inspector in cycle 16 hardening (a shared `si-pgpool` helper); (3) `connectionLimit` per role as a server-side backstop; (4) raise `max_connections` to 200 in a maintenance window (one CNPG restart, about 30 s of DB unavailability for every service; PostgreSQL memory cost small on 64 GB) **or** add a CNPG `Pooler` (PgBouncer) when the second node arrives. The bench reports the measured steady and peak per role so the user can choose.

---

## 12. Rollback and cleanup (`tests/cycle14/99-cleanup.sh`, also the guard's and reaper's teardown)

Design rules: idempotent; **dry run by default** (prints every target), `--execute` to act; every target must carry `streaminsight.io/bench=c14` **and** be in `si-c14-bench`/`si-c14-cp` (or be one of the named cluster-scoped objects of A1/A2/A4); it refuses to act if a target is outside that set; each level ends with a verification that lists anything left.

| Level | Who / when | Actions | Time |
|---|---|---|---|
| **L1 workload stop** | guard on ABORT, reaper on lost heartbeat/deadline, driver at the end of each stage; unattended | scale `c14-operator` to 0; delete bench probe/sleep/generator/kvsim pods by label with `gracePeriodSeconds: 5` at 50/s (delete pods before CRs so no make-before-break starts); scale `c14-mcast-tx`, `c14-gen-srt-*` to 0; stop the T synthesizer and the scratch writer; set ConfigMap `c14-guard` `state=aborted` | < 60 s for 225 pods; kwok pods < 3 min |
| **L2 bench data** | end of run (Z) or after an ABORT once the stage is analysed; unattended (pre-approved with A1) | delete LiveSources in both namespaces (pods are already gone), Helm releases of scratch services, bench NATS (and its emptyDir), PVCs `si-media`/`c14-results` **after** the collector has copied the results to `tests/cycle14/.local/` (gitignored); `DROP SCHEMA c14bench_metrics, c14bench_alarms, hs14scratch CASCADE` (names checked against an allow-list) | 5 min |
| **L3 cluster-scoped** | main session, once, under A1/A2/A4 | delete kwok fake nodes (bound fake pods are garbage-collected), kwok Deployment, CRDs, ClusterRoles; PriorityClass `si-bench`; ClusterRoles/Bindings `source-controller-si-c14-*`, `si-c14-metrics-reader`; namespaces `si-c14-bench`, `si-c14-cp`; on the node (sudo, A2): `ip link del si-bench0` and, if A3 was used, restore `netdev_max_backlog`; ECR bench tags may stay (immutable, small) | 10 min |

Rollback of the code changes: probe-worker 1.2.0 and source-controller 1.1.0 are not deployed to the real releases by this cycle (only the bench uses them); alarm-service/metrics-service 1.1.0 roll back with `helm rollback <release> <rev>` (no schema change).

---

## 13. Expected duration

| Block | Wall time | Attended? |
|---|---|---|
| Coding (si-loadgen, probe-worker 1.2.0, source-controller 1.1.0, alarm/metrics 1.1.0, charts, gates) + local tests | 1.5-2 days | coder |
| Build (4 images, Kaniko) + A1 setup by the main session | 1 h | main session |
| S0 + S1 (G0, G1) | 1 h | unattended |
| P | 1 h | unattended |
| D5 + D20 + D50 | about 11 h (4 x 30 min + 2 h, x 2, + D50 shorter) | **unattended overnight block** |
| M (with A2) | 1.5 h | unattended after step 0 |
| S | 1.5 h | unattended |
| R | 0.5 h | unattended |
| C1 | 1 h | unattended |
| C2-C4 (with A4) | 3 h | pilot watched by the tester, then unattended |
| T + G10 | 1.5 h | unattended |
| Z + report | 1 h | tester |
| **Cluster total** | **about 23 h of run time over 2-3 days** | |

---

## 14. Deliverables (written into the plan by the main session)

1. Capacity table: sources per node by profile (5/20/50 Mb/s; SRT/loopback/multicast) for this node shape (88 CPU / 64 GB) and normalised per 1 CPU / 1 GiB, with the binding constraint per row; measured per-pod overhead.
2. Shared-packing threshold: the per-source request below which one pod per source wastes more than X % (from G2 slope), restated as a bitrate x ring rule.
3. Datastore threshold: object count / pod count at which k3s SQLite reaches the G6 limits, extrapolated from 2,000 and 5,000 pods (C2, C4); the trigger for embedded etcd.
4. `bindGroupAddress` default (G4).
5. TELEMETRY sizing rule (bytes/source/s measured) and the retention at the current 2 GiB.
6. PostgreSQL connection budget (section 11.3 filled with measured numbers).
7. health-service D2 verdict (G9).
8. Updated per-source disk footprint (G11).

---

## 15. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Bench CPU/softirq starves the real multicast receivers (legacy-core and the 13 shadow probes) | medium | real drops | priority -1000, guard per-CPU softirq and UDP error thresholds, staged ramp, 30 s HOLD/ABORT |
| H is small (many staging pods): density criteria not reachable | high | criterion 1 partly extrapolated | stated per row in the capacity table; A5 for one 2 h window |
| Memory budget: 64 GB shared with the staging platform; D50 limited to about 60-80 pods | high | D50 extrapolated | admission rule; extrapolation from per-pod slope |
| kwok fake nodes confuse cluster-wide node watchers (real health-service lists them; k3s flannel/kube-router see nodes without annotations) | medium | shadow `NODE_STALE` events; log noise | 1-node pilot with checks; G0 DaemonSet check; L3 removes them; Q6 |
| Loopback multicast differs from NIC multicast | certain | G4 answers socket-lookup cost only | stated; NIC cost belongs to the multi-node follow-up |
| `file://` input differs from a real network input (no NIC, no jitter) | certain | per-pod CPU slightly low | SRT delta (stage S) and cycle 12 real-input figures applied as correction |
| API server / kine overload during C2/C4 affects real controllers (KEDA, CNPG, operator) | medium | slow real reconciles | 10/s creates, HOLD at 1 s p99, ABORT at 3 s; C4's 5,000-pod step only after 2,000 is clean |
| Guard bug fails open | low | unprotected load | G1 self-test, independent reaper, quota, stage deadlines |
| Shared PG: stage T rows and connections | low | disk, connections | A6, scratch schema dropped, guard PG thresholds; 87 GB free root disk (cycle 9) |
| Conflicts with cycle 15 24 h shadow or other queued cluster tests | medium | polluted comparisons | S0 after the cycle 15 window; one cycle at a time (CLAUDE.md) |
| NFS: 225 extra mounts of a bench PVC | low | NFS server load | mounts share one connection per node [unverified, measured]; no captures in the bench |

---

## 16. Trade-offs

| Decision | Alternative | Why this one |
|---|---|---|
| Loopback test input for density | real network generators | single node: a generator costs as much CPU as it measures; loopback keeps the probe's socket path and isolates analysis cost (plan's own intent for (c)) |
| Private bench NATS and operator | scratch CRs in `streaminsight-ingest` with the real operator (cycle 13 style) | 2,000 CRs/pods next to the 13 real ones would load the real operator, gateway and notifier and use the shared JetStream budget (80 MiB left) |
| kwok for 2,000 Running pods | 2,000 CRs with at most H real pods only | criterion 4/5 need Running pods; kwok exercises the real API server, scheduler and operator. Cost: a cluster-scoped tool for a few hours (A4) |
| Template override by ConfigMap (`SC_TEMPLATE_DIR`) | a `probePodPatch` config key in the operator | no production code change; a chart test pins the diff |
| Negative PriorityClass | default priority 0 | 0 equals most real pods: no preemption either way; -1000 lets real pods win |
| Caps via psycopg_pool | PgBouncer now | caps are local and already proven in notification-service; a pooler is a new platform component better added with the second node |
| Dummy interface for multicast | Multus/macvlan or a second host | needs only a non-persistent node link (A2); no CNI change; nothing reaches the media VLAN |

---

## 17. Open questions (recommended defaults in bold)

1. **Q1 Approvals.** A1 (setup incl. its teardown), A2 (dummy interface), A4 (kwok), A6 (shared-PG scratch rows): **approve all four**; A3 only if the data asks for it; A5 (235-pod window): **approve one 2 h window during D5 when no deploy is queued**; A7 after G10.
2. **Q2 Pod ceiling.** Unattended ceiling **225 total pods on the node**; 235 only under A5.
3. **Q3 Bench probe CPU limit.** Production probes have no CPU limit. **Keep none** (fidelity); the guard and quota protect the node. Alternative: 4x request.
4. **Q4 PostgreSQL connections.** **Caps in alarm/metrics now; `connectionLimit` per role now; caps in the six other DB services in cycle 16; decide `max_connections` 200 (maintenance restart) after G0/G10 numbers**.
5. **Q5 Run window.** **Start S0 after the cycle 15 24 h shadow window closes and its 10b/G17 decisions are done**; run D stages overnight.
6. **Q6 kwok and the real health-service.** Fake nodes will appear in the real health-service node list and may raise `NODE_STALE` events on the **shadow** subject (no notifier channel is enabled). **Accept for the C-stage window (about 3 h); the report lists the events**. Alternative: skip kwok and accept extrapolated criteria 4/5.
7. **Q7 Control-plane CPU budget** for "k3s server CPU under 50 % of its allocation": k3s runs as a host process with no allocation. **Budget = 8 cores (about 9 % of the node); pass = p95 < 4 cores at steady 2,000**.
8. **Q8 D50 extent.** **Stop at the memory admission rule (expected 60-80 pods) and extrapolate**; do not free memory by touching real workloads.
9. **Q9 Results retention.** **Keep raw JSONL under `tests/cycle14/.local/` (gitignored) and commit only the summary report**.
10. **Q10 scte35 cap.** Same unbounded pattern as metrics-service. **Add it to cycle 16 hardening, not this cycle** (keeps this cycle's deploy surface to two services).

---

## Sources

- Local: files listed in the header table; `archive/cycles-0-25:docs/cycle15-implementation.md` D2 and note 10; `archive/cycles-0-25:docs/cycle10-implementation.md` connection audit; `archive/cycles-0-25:docs/cycle15-deploy-notes.md` (NATS budget 2,992 of 3,072 MiB, PG peak 43, CNPG `connectionLimit` field present).
- [srt-live-transmit](https://github.com/Haivision/srt/blob/master/docs/apps/srt-live-transmit.md): one caller per listener **[single source]**.
- [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html): `memory.stat sock`; socket buffers tracked by the memory controller.
- [IP_MULTICAST_TTL](https://man7.org/linux/man-pages/man2/IP_MULTICAST_TTL.2const.html), [IP_MULTICAST_LOOP](https://man7.org/linux/man-pages/man2/IP_MULTICAST_LOOP.2const.html); TTL 0 = host only **[unverified]**, proven by G4 step 0.
- [Linux dummy driver source](https://codebrowser.dev/linux/linux/drivers/net/dummy.c.html): discards transmitted packets **[single source]**.
- [RFC 2544](https://www.rfc-editor.org/rfc/rfc2544): 198.18.0.0/15 for benchmarking (prior knowledge; not re-fetched).
- [kwok in-cluster](https://kwok.sigs.k8s.io/docs/user/kwok-in-cluster/) (page 2025-10-31), [kwok nodes and pods](https://kwok.sigs.k8s.io/docs/user/kwok-manage-nodes-and-pods/) (taint `kwok.x-k8s.io/node=fake:NoSchedule`, toleration + affinity), [kwok releases](https://github.com/kubernetes-sigs/kwok/releases) (v0.8.0, 2026-06-23, images up to Kubernetes v1.36.1).
- [SIG Scalability SLOs](https://github.com/kubernetes/community/blob/master/sig-scalability/slos/slos.md): mutating p99 1 s, read-only resource 1 s / namespace-cluster 30 s, pod startup 5 s.
- [Pod priority and preemption](https://kubernetes.io/docs/concepts/scheduling-eviction/pod-priority-preemption/): negative values allowed, `preemptionPolicy: Never`, default priority 0.
- [Node-pressure eviction](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/): default hard thresholds **[unverified for k3s; prior knowledge, the fetched page was truncated]**.
- [PostgreSQL 17 statistics views](https://www.postgresql.org/docs/17/monitoring-stats.html): session existence, user and database visible to every role.
- [CNPG 1.28 monitoring](https://cloudnative-pg.io/docs/1.28/monitoring/) (port 9187, no TLS by default), [CNPG default monitoring queries](https://github.com/cloudnative-pg/cloudnative-pg/blob/main/config/manager/default-monitoring.yaml) (`backends` by usename, datname, application_name, state).
- [k3s resource profiling](https://docs.k3s.io/reference/resource-profiling) (server CPU is the limit; from the plan).

## Decisions (2026-11-09)

The user approved A1, A2, A4 and A6 (namespaces/quotas/PriorityClass/bench roles/ECR repos incl. teardown; temporary `si-bench0` dummy interface; kwok fake nodes; ~3 GB scratch rows in shared PostgreSQL for under 1 h). A3, A5 and A7 are not yet approved. Run window: after cycle 15's 24 h shadow window and its switch decisions.
