# StreamInsight: clean install on a new Kubernetes cluster (no legacy monolith)

Audience: an operator installing StreamInsight release 1.5 (`PROFILE=legacy-free`) on an empty cluster. There is no `legacy-core` and no `legacy-bridge` in this install.
Reference environment: one k3s node `tsanalyzer` (Kubernetes v1.36.5+k3s1, Ubuntu 26.04). Everything marked `(inferred, verify)` or `(verify)` was derived from the repository and not confirmed on a cluster.

**Status of this guide.** Two things have been run:

- On the reference k3s node, the legacy-free profile was deployed (project notes; release 1.5 to 1.8), but not from an empty cluster by this procedure.
- On 2026-11-26 the guide was followed on two worker nodes of a shared RKE2 cluster (RKE2 v1.36.2, Rocky Linux 9.5, canal CNI; log in `docs/install-guide-test-log.md`). Verified there: an 18-release legacy-free install from the private ECR, with the platform steps run by hand (not through `install.sh`); the functional checks of sections 7 and 9 through the API (port-forward); drills that delete our own pods (section 8); and a clean removal, proved by an empty diff against a baseline taken before the install. The test used a trial admission policy for node pinning and fixture storage provisioners that a real site replaces.

Not verified by either run: Gateway routing, `net.core.rmem_max` and `max-pods`, multicast and listener probes, a real NFS CSI driver, node drain or node loss, PostgreSQL failover after a node crash, XLSX import, notification delivery, the SFTP/FTP/SMB upload servers, the UI in a browser, and a real `install.sh` run from scratch on a k3s node. The full list is in section 13.

**Not k3s?** Read sections 2.3, 3.2, 3.5, 3.6, 5 and 8 first: `install.sh` mistakes RKE2 for k3s, `node-agent` is rejected on hosts without AppArmor, and 12 of the 18 charts cannot be pinned to nodes by a value.

Where a script and a document disagree, this guide follows the script and says so. Defects found while writing are listed in section 14.

Conventions used below:

- Every `kubectl` and `helm` command passes the kubeconfig explicitly. The kubeconfig contents are never printed and never written to a file of this repository.
- `<acct>` is the AWS account id (reference: 123456789012). `REG` is the image registry prefix, reference `123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight`.
- Run all commands from the repository root. Scripts do `cd` themselves, so the working directory only matters for relative paths you type.

---

## 1. What you get and architecture

Eighteen Helm releases (the `legacy-free` table of `deploy/si-release.sh`) on top of a platform layer (PostgreSQL, NATS JetStream, KEDA, Gateway API, a RWX storage class).

| Release | Namespace | What it does |
|---|---|---|
| web-ui | streaminsight-staging | Static single-page UI served by unprivileged nginx |
| source-registry | streaminsight-staging | Input configuration API (`/api/streams`, `/api/inputs/export|import|apply`); owns the `LiveSource` custom resources. Primary mode, no follower in this profile |
| source-controller | streaminsight-staging | The operator: creates one probe pod per `LiveSource`, sizes it, rolls out image changes. 2 replicas, one leader |
| probe-gateway | streaminsight-staging | HTTP to NATS request-reply gateway for per-source commands (thumbnail, capture, record, trigger, group capture) |
| probe-worker | streaminsight-ingest | Shared objects only: ServiceAccount, settings ConfigMap, DaemonSet `probe-worker-node` (slot directory, image pre-pull). The probe pods themselves are created by source-controller |
| alarm-service | streaminsight-staging | Alarm store and queries (`/api/alarms*`, `/v1/alarms`) |
| scte35-service | streaminsight-staging | SCTE-35 event store and queries |
| metrics-service | streaminsight-staging | Telemetry writer, 1 s raw and 1 min rollups, history queries |
| notification-service | streaminsight-staging | Teams, Slack, Telegram, email notifications; runtime time zone setting; leader elected, 2 replicas |
| report-service | streaminsight-staging | Live-stream reports (PDF/XLSX/CSV/HTML) |
| media-catalog | streaminsight-ingest | File library, uploads (single request and tus), downloads, capture metadata, deletes |
| media-ingest | streaminsight-ingest | Remote ingest sources, inbox, optional SFTP/FTP/SMB upload server pods |
| ts-analysis | streaminsight-ingest | Transport-stream file analysis (API plus KEDA ScaledJob worker) |
| media-batch | streaminsight-ingest | Alignment, caption extraction, audio levels (API plus two ScaledJobs) |
| media-inspector | streaminsight-ingest | Video Inspector (index, frames, metrics, MP4 proxies; API plus ScaledJob) |
| pq-service | streaminsight-ingest | Picture-quality comparisons (VMAF/PSNR/SSIM) and reports (API plus ScaledJobs) |
| node-agent | streaminsight-ingest | DaemonSet (hostNetwork, port 9479): node CPU, memory, NICs, UDP counters into NATS KV |
| health-service | streaminsight-ingest | `/api/health`, `/api/interfaces`, `/api/status`, health events, clean-database fan-out |

Platform (from `deploy/platform/`): CloudNativePG operator (namespace `cnpg-system`) and one PostgreSQL 17 cluster `si-pg` (namespace `streaminsight-data`, one database and one role per service); NATS JetStream (one server, `streaminsight-data`); KEDA (namespace `keda`); a Gateway API `Gateway` named `streaminsight` in `streaminsight-staging`; CRDs `livesources.streaminsight.io` and `proberollouts.streaminsight.io`; a ValidatingAdmissionPolicy `si-source-secrets-guard`; PriorityClass `si-probe`.

How it fits together: clients reach the Gateway, whose listener is bound to one hostname (`GATEWAY_HOSTNAME`). Each service owns an `HTTPRoute` for its paths; there is no catch-all route, so an unknown path gets the controller's 404. The source-registry stores each input as a `LiveSource` custom resource (namespace `streaminsight-ingest`); the source-controller starts exactly one probe pod per source. Probes receive UDP multicast (hostNetwork on a labelled node) or SRT/RIST callers (pod network), publish telemetry, alarms, SCTE-35 events and state to NATS, and record captures to the shared RWX volume `si-media`. The services keep their data in PostgreSQL and on RWX volumes. KEDA starts one Kubernetes Job per queued batch item (analysis, PQ, alignment, proxies). There is no authentication anywhere in the application: expose the Gateway only on a management network (`deploy/README.md` section 2.3).

---

## 2. Requirements

### 2.1 Software

| Item | Reference value | Requirement |
|---|---|---|
| Kubernetes | v1.36.5+k3s1 | 1.30 or newer (ValidatingAdmissionPolicy GA, `archive/cycles-0-25:docs/deployment-guide.md` 2.1); older untested |
| Helm client | v4.3.1 | `--reset-then-reuse-values` needs Helm 3.14 or newer; Helm 3 untested |
| kubectl client | v1.37.2 | within one minor of the server |
| Workstation tools | | `bash`, `curl`, `jq`, `openssl` (db-init scripts), `python3` (`si-release.sh status`, `fix-nfs-csidriver.sh`), `aws` CLI v2 with an existing profile (ECR), `git` |
| Gateway API CRDs and controller | v1.6.1 standard, Traefik 3.7.13 (k3s bundled) | a conformant controller with HTTPRoute **method matching** (media-catalog `DELETE /api/capture` vs probe-gateway `POST /api/capture`); other controllers untested |
| metrics-server | k3s bundled | needed by the HPAs |
| A NetworkPolicy-enforcing CNI | k3s kube-router | the charts ship NetworkPolicies; canal (RKE2) enforced them with no problem seen; other CNIs untested |
| Egress to public registries and chart repos | | `cloudnative-pg.github.io`, `nats-io.github.io`, `kedacore.github.io`, `ghcr.io` (PostgreSQL, CNPG, KEDA images), Docker Hub (`natsio/nats-box`, `nats`, `busybox:1.36.1`, `nginxinc/nginx-unprivileged`). `install.sh` has no mirror option: mirrored registries need manual edits (inferred, verify) |

Tested stack (RKE2 test, 2026-11-26): Kubernetes v1.36.2+rke2r1 with canal; Helm v4.0.4 (works; the reference above is 4.3.1); kubectl v1.31.3 against the 1.36 server (works, although it is more than one minor away).

### 2.2 Sizing

No minimum size was measured for the legacy-free install. The numbers below are from the repository (cite in parentheses).

| Item | Number | Source |
|---|---|---|
| Reference node | 88 CPU, 64 GB RAM, root disk 54 GB with about 37 GB free | `archive/cycles-0-25:docs/deployment-guide.md` 2.7, `deploy/platform/README-storage.md` |
| Fixed pods at 13 sources (strangler install, includes legacy-core 2 CPU / 4 GiB request and 14 probe pods) | staging about 2.6 CPU / 4 GiB; ingest about 11.5 CPU / 15 GiB; data about 0.5 CPU / 1 GiB (sum of requests) | `archive/cycles-0-25:docs/deployment-guide.md` 2.7. Legacy-free was not measured |
| One probe pod | CPU request = 75 m + 9 m x Mb/s; memory request = 75 MiB + 1.06 x (captureSeconds x Mb/s / 8) + 10 MiB; memory limit = request + 512 MiB; example 20 Mb/s with a 60 s ring: 255 m CPU / 244 MiB request, 756 MiB limit; no CPU limit | `deploy/source-controller/values.yaml` (`config.model`) |
| Media link | about 20 Mb/s per input, 235 inputs about 4.7 Gb/s | `deploy/README.md` 2.3 |
| Burst jobs (KEDA, idle when no work) | pq-worker request 6 CPU / 6 Gi, limit 16 Gi (max 1 at a time); media-batch worker 2 CPU / 1 Gi (limit 4 Gi), audio 1 CPU / 512 Mi; media-inspector proxy 4 CPU / 1 Gi (max 4); ts-analysis worker 1 CPU / 1 Gi (limit 4 Gi, max 4) | chart `values.yaml` of each service, `docs/release-1.0.md` release 1.6 |
| media-inspector API | 2 to 4 replicas (HPA), request 2 CPU / 2 Gi each | `deploy/media-inspector/values.yaml` |
| Root-disk budget for PostgreSQL and NATS (node-local class) | about 22 GB usable for up to about 100-120 sources; PostgreSQL 8Gi data + 2Gi WAL, NATS 4Gi (JetStream `maxSize` 3500Mi); local-path enforces no quota | `deploy/platform/README-storage.md`, `docs/migration-plan.md` 6.4 |
| RWX volumes (defaults) | `si-media` 500Gi, `media-batch-data` 20Gi, `media-inspector-cache` 40Gi, `pq-service-results` 10Gi, `report-service-files` 5Gi; optional `pg-dumps` 20Gi | chart values, `deploy/media-catalog/storage/si-media.yaml` |
| PostgreSQL | `max_connections` 100 (peak seen 43 in the strangler install); notification, health, report, alarm and metrics services cap their pools; other DB services do not | `archive/cycles-0-25:docs/deployment-guide.md` 8.1 |

Observed footprint of the 18-release legacy-free install on two 72-CPU workers (RKE2 test, no probes besides two SRT inputs at 20 Mb/s): 59 pods in total, and no CPU or memory pressure on those nodes. This is one observation on large nodes, not a minimum.

A pod running a 6 CPU request does not fit on a small node: lower `worker.resources.requests.cpu` of pq-service (a quoted string, section 12) if the node has fewer CPUs.

### 2.3 Single node versus multi-node

| Role | Single node (reference) | Multi-node (data recipe and API checks tested on two RKE2 workers; multicast, drain and node loss not tested) |
|---|---|---|
| Control plane | k3s server, SQLite datastore | 3 servers with embedded etcd (`docs/migration-plan.md` 10.3) |
| Media/probe nodes | the one node: labels `streaminsight.io/multicast=true`, `streaminsight.io/if-media=<NIC>`, sysctl, `max-pods=250`, a 10 GbE media NIC for multicast | every node that receives multicast or hosts probes needs the same settings. Size by the probe formula in 2.2 (inferred, verify) |
| Batch/API nodes | same node | any node (state is on RWX storage and PostgreSQL) |
| Data | PostgreSQL 1 instance and NATS 1 replica on `local-path` (node-bound) | Verified recipe (two workers, `docs/install-guide-test-log.md`). The shipped files are single-node, so edit them before the platform step. PostgreSQL: in `deploy/platform/cnpg/cluster.yaml` set `instances: 2` (3 with three nodes) and add under `spec`: `affinity: {enablePodAntiAffinity: true, topologyKey: kubernetes.io/hostname, podAntiAffinityType: required}`. NATS values: `config.cluster: {enabled: true, replicas: 3}` and `podTemplate.topologySpreadConstraints: {kubernetes.io/hostname: {maxSkew: 1, whenUnsatisfiable: ScheduleAnyway}}`. In `deploy/platform/nats/streams.yaml` replace `--replicas 1` by `--replicas 3` and `"num_replicas":1` by `"num_replicas":3` (7 occurrences). Use 3 NATS members even on two nodes: a 2-member JetStream cluster has no fault tolerance (see below). |

Limit of this recipe: with two nodes, the 3 NATS members sit 1 + 2 (soft spread). A lost pod is survived by both PostgreSQL and NATS (section 8). A lost node is not necessarily survived: if the node with two NATS members goes away, JetStream loses its quorum, and a 2-instance PostgreSQL has one instance left, which CloudNativePG should promote (not measured, section 8). With three nodes, use 3 PostgreSQL instances and one NATS member per node.

Pinning to a subset of nodes (shared cluster):

| Question | Answer |
|---|---|
| Which charts have a `nodeSelector` value? | Only source-controller, notification-service, health-service, report-service, node-agent and probe-worker (the DaemonSet), plus the platform charts (CNPG, KEDA, NATS) |
| Which have none? | web-ui, pq-service, media-batch, media-inspector, media-catalog, ts-analysis, alarm-service, scte35-service, metrics-service, source-registry, probe-gateway and media-ingest (12 of 18), and also the probe pods and the KEDA jobs |
| What to do on a shared cluster | Use a namespace-scoped admission policy that adds the nodeSelector to every Pod of the three StreamInsight namespaces (the RKE2 test used a MutatingAdmissionPolicy bound by namespace label), or taint the nodes you do not want used. Chart change proposed in section 14 (D19) |

Node-pinned components and why:

| Component | Pinning | Why |
|---|---|---|
| Multicast probe pods | `hostNetwork`, nodeSelector `streaminsight.io/multicast=true` and `streaminsight.io/if-media=<LiveSource.spec.interface>` (condition `NoMulticastNode` when no node matches) | the pod network does not carry multicast; the node must receive the group on that NIC (IGMP join, link speed) |
| Listener probe pods (SRT/RIST listener, unicast UDP) | nodeSelector hostname plus `streaminsight.io/listener=true`, ports 20000-29999 per node | clients connect to `<node ip>:<port>`. Untested on a real node (`archive/cycles-0-25:docs/deployment-guide.md` 2.4) |
| SRT/RIST caller probe pods (class `cni`) | no node selector. The pod template is baked into the probe-worker/source-controller image and mounts hostPath `/var/lib/streaminsight/thumbnail-slots` (type `Directory`) on whatever node the scheduler picks | outbound only. The path is not a chart value: `probe-worker` `nodePrep.hostDir` changes only the DaemonSet. DaemonSet `probe-worker-node` creates the directory only on nodes labelled `streaminsight.io/multicast=true` or `streaminsight.io/probe=true`, so every node that may run a probe needs one of those labels AND the default path. Confirmed on two workers: probes landed on both. A site that redirects the path (as the RKE2 test did, with an admission policy) must do it for the probe pods too |
| node-agent | DaemonSet on every node, host port 9479 | samples that node; reads `nodeDisks` hostPaths and cgroups |
| PostgreSQL, NATS | PV of `local-path` (RWO, node-local) | fsync latency: NFS p99 67-75 ms against 0.4 ms local (`archive/cycles-0-25:docs/deployment-guide.md` 2.3) |
| Everything on `si-media`, `media-*`, `pq-*`, `report-*` claims | not pinned | RWX NFS |

What changes on multi-node: keep the RWX class for media (no hostPath for state; verified: pods on two nodes with different uids wrote to the same RWX claim); move PostgreSQL and NATS to replicated instances (recipe above); set `relocate.enabled=true` on the source-controller (chart default `false`, "true with >= 2 nodes"; the operator accepted it in the RKE2 test, but relocation itself was not exercised). The charts have preferred pod anti-affinity only for notification-service, health-service, report-service and source-controller; all other Deployments have none. Observed on two workers: every 2-replica Deployment still ended up with one pod on each worker (default scheduler spread), which is not a guarantee.

Not highly available even on multi-node as shipped (single-node files): PostgreSQL (`instances: 1`), NATS (1 replica, `num_replicas 1` in streams; fixed by the recipe above), CNPG operator, KEDA operator and metrics server (1 replica each), the NFS server, media-ingest (`replicaCount: 1`, max 2), and each probe pod (one receiver per source; a replacement is make-before-break only for planned rollouts).

---

## 3. Prepare the cluster

Scope key: **node** = changes one node's OS or kubelet; **cluster** = cluster-scoped objects; **ns** = namespaced objects.

### 3.1 Workstation

```bash
export KUBECONFIG=<path to a kubeconfig file you can read>
```

```bash
export REG=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight
```

```bash
export GW_HOST=<the hostname you will give GATEWAY_HOSTNAME>
```

```bash
kubectl --kubeconfig=$KUBECONFIG get nodes
```

Helper functions used later (paste once per shell):

```bash
si_curl() { curl -H "Host: $GW_HOST" "$@"; }
```

```bash
si_nats() { kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data exec deploy/nats-box -- nats --server nats://nats:4222 "$@"; }
```

### 3.2 Node settings (node scope; run by someone with sudo on every media/probe node)

| Setting | Value | Why |
|---|---|---|
| `net.core.rmem_max` | `134217728` | probes ask for 128 MiB receive buffers; pods cannot set `net.core.*` |
| kubelet `max-pods` | `250` | one pod per source; default is 110 |
| Node labels | `streaminsight.io/multicast=true`, `streaminsight.io/if-media=<NIC name>` | multicast probes and `probe-worker-node` |
| Optional label | `streaminsight.io/probe=true` | probe nodes without multicast |
| Optional label | `streaminsight.io/listener=true` | only for nodes that host listener inputs |

The NIC name in `if-media` must equal the `interface` of the input (`LiveSource.spec.interface`), otherwise the source stays unscheduled.

```bash
echo 'net.core.rmem_max=134217728' | sudo tee /etc/sysctl.d/90-streaminsight.conf
```

```bash
sudo sysctl --system
```

k3s only (adds a line under the existing `kubelet-arg:` list; if the file has no `kubelet-arg:` key, add the key by hand), then restart:

```bash
sudo sed -i '/^kubelet-arg:/a\  - "max-pods=250"' /etc/rancher/k3s/config.yaml
```

```bash
sudo systemctl restart k3s
```

On RKE2 or any other distribution, set `max-pods` in that distribution's kubelet configuration (the key and file differ; verify against its documentation). In the RKE2 test these node changes were not allowed, so `allocatable.pods` stayed at 110 and `net.core.rmem_max` was not checked: both are unverified for the install (section 13).

```bash
kubectl --kubeconfig=$KUBECONFIG label node <NODE> streaminsight.io/multicast=true streaminsight.io/if-media=<NIC> --overwrite
```

Check:

```bash
kubectl --kubeconfig=$KUBECONFIG get node <NODE> -o jsonpath='{.status.allocatable.pods}{"\n"}'
```

Expected: `250`. `ssh <node> sysctl net.core.rmem_max` expected: `net.core.rmem_max = 134217728`.

AppArmor check (k3s on Ubuntu 26.04 reference only): `dmesg | grep -c 'apparmor="DENIED" operation="signal"'` on the node. The reference node needs `appArmorProfile: Unconfined` for PostgreSQL, Kaniko, probes, and the PQ/media workers (`archive/cycles-0-25:docs/deployment-guide.md` 0.2 A). If the count is 0 on your nodes, install with `APPARMOR_UNCONFINED=false` (section 5) and see the defect about incomplete propagation (section 14, D6).

Hosts without AppArmor (RHEL, Rocky, Alma; check `cat /sys/module/apparmor/parameters/enabled`): the kubelet rejects every pod that asks for `appArmorProfile: RuntimeDefault` (`Cannot enforce AppArmor: AppArmor is not enabled on the host`, pod status `AppArmor`). The `node-agent` chart hardcodes `RuntimeDefault` (`deploy/node-agent/templates/daemonset.yaml`, line 62), so `helm install node-agent --wait` hangs for the whole timeout (5 min). In the RKE2 test the node-agent release still took 257 s, against 14 minutes for all 18 releases. Pods with `Unconfined` start normally (ts-analysis worker Jobs and media-inspector ran on Rocky), and so did probe pods with the profile omitted (source-controller `config.apparmorUnconfined=false`). There is no values override for node-agent: `APPARMOR_UNCONFINED=false` does not reach it. Options until the chart is fixed (section 14, D16): a mutating admission policy that removes the field from the node-agent pods in `streaminsight-ingest` (what the test did), or edit the chart as proposed in D16 (not tested, verify).

### 3.3 Namespaces and priority class (cluster scope)

Needed before the pull secret (section 4). `install.sh` re-applies both idempotently.

```bash
kubectl --kubeconfig=$KUBECONFIG apply -f deploy/namespaces.yaml
```

Creates `streaminsight-staging` (PSA `baseline`, warn/audit `restricted`), `streaminsight-ingest` (PSA `privileged`: hostNetwork probes, hostPath, root init containers, AppArmor Unconfined), `streaminsight-data` (PSA `privileged`: PostgreSQL and NATS), `streaminsight-build` (PSA `privileged`: Kaniko, holds the ECR push credential). All carry `app.kubernetes.io/part-of=streaminsight`, which the Gateway uses to admit routes.

`cnpg-system` and `keda` are not in this file: Helm creates them (`--create-namespace`) during the platform step. If you pin pods by namespace label (section 2.3), create them yourself with the label before the platform step. If you applied a modified copy of `deploy/namespaces.yaml`, do not apply the original afterwards (and `install.sh` does): a later client-side apply of the original drops the labels you added.

`si-probe` (`deploy/platform/priorityclasses.yaml`) is `preemptionPolicy: PreemptLowerPriority` with value 100000. On a cluster shared with other teams a Pending probe can evict their pods that run at priority 0. Use `preemptionPolicy: Never` in the copy you apply (the RKE2 test did; with `Never` a probe waits for room instead of evicting). Then `install.sh` would re-apply the original, so apply the platform steps by hand (section 5).

### 3.4 Storage (cluster scope)

You need two kinds of class:

- **Fast RWO** class for PostgreSQL and NATS (reference: `local-path`; node-local or block; never NFS). Variable `FAST_STORAGE_CLASS`.
- **RWX** class for media (reference: `nfs`, provisioner `nfs.csi.k8s.io`, server `192.0.2.38`, share `/tsanalyzer`, `mountOptions nfsvers=4.1`, `mountPermissions "0777"`). Variable `RWX_STORAGE_CLASS`.

A cluster without any StorageClass (a test cluster) needs a fast RWO class (any local-path provisioner with a node directory) and an RWX class. Verified in the RKE2 test: Rancher local-path-provisioner for RWO, and an in-cluster nfs-ganesha server with an external provisioner as RWX across two nodes (mount `nfs4 vers=4.1`, one pod with uid 65534 and one with uid 10001 wrote to the same claim). The provisioner refuses claims larger than its free space, so lower `SI_MEDIA_SIZE` (section 6.1). The kubelet needs the NFS client (the nodes had it). This is a fixture, not the NFS CSI path below.

Properties the RWX class must have: ReadWriteMany; writable by uid 65534 (the `si-media-init` Job) and by the non-root service users (uid 10001); for NFS, the export root-squashes to 65534 and the class sets `mountPermissions: "0777"`; the CSIDriver `nfs.csi.k8s.io` must have `fsGroupPolicy: None` (immutable field; without it PostgreSQL-like 0700 directories fail with `applyFSGroup failed`). `deploy/platform/storage/fix-nfs-csidriver.sh` deletes and re-creates the CSIDriver with that field (new NFS mounts fail for about one second while it is missing).

`install.sh` can do all of it with `INSTALL_NFS_CSI=true INSTALL_NFS_STORAGECLASS=true NFS_SERVER=<ip> NFS_SHARE=<path>` (section 5). The chart install from `raw.githubusercontent.com` and whether the chart could set `fsGroupPolicy` itself were not verified (`deploy/platform/versions.env`, `README-storage.md`).

Keep exactly one default StorageClass. k3s re-applies a `local-path` default, so after the NFS class is the default run:

```bash
kubectl --kubeconfig=$KUBECONFIG patch sc local-path -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"false"}}}'
```

Using your own PVs (a disk, a specific export): pre-create the PV and point it at the claim. Dynamic provisioning is the default; binding rules for a static PV: its `storageClassName`, access mode and the namespace/name in `claimRef` must match the claim, and its capacity must be at least the claim's size (or lower the size in the values). The claims the install creates:

| Claim | Namespace | Mode | Default size | Set the class / size with | Holds |
|---|---|---|---|---|---|
| `si-media` | streaminsight-ingest | RWX | 500Gi | `RWX_CLASS`, `SI_MEDIA_SIZE` (`SI_MEDIA_VOLUME` binds by PV name) | captures, uploads, PQ files |
| `pq-service-results` | streaminsight-ingest | RWX | 10Gi | `results.storageClassName`, `results.size` | PQ results |
| `media-batch-data` | streaminsight-ingest | RWX | 20Gi | `data.storageClassName`, `data.size` | alignment, captions, audio cache |
| `media-inspector-cache` | streaminsight-ingest | RWX | 40Gi | `data.storageClassName`, `data.size` | proxies, indexes, signatures |
| PostgreSQL `si-pg` data/WAL, NATS | streaminsight-data | RWO | 8Gi+2Gi, 4Gi | `FAST_STORAGE_CLASS` in `deploy/platform/site.env` | database and JetStream |

Example: an NFS export for `si-media`, bound only to that claim (a static PV with a class name no provisioner serves):

```yaml
apiVersion: v1
kind: PersistentVolume
metadata: { name: si-media-pv }
spec:
  capacity: { storage: 2Ti }
  accessModes: [ReadWriteMany]
  persistentVolumeReclaimPolicy: Retain          # Retain keeps your data when the claim is deleted
  storageClassName: si-static
  mountOptions: [nfsvers=4.1]
  nfs: { server: 10.0.0.10, path: /exports/streaminsight }
  claimRef: { namespace: streaminsight-ingest, name: si-media }
```

```bash
kubectl --kubeconfig=$KUBECONFIG apply -f si-media-pv.yaml
RWX_CLASS=si-static SI_MEDIA_VOLUME=si-media-pv deploy/si-release.sh media-storage
```

For the three chart-created RWX claims use one PV each (`claimRef.name` = `pq-service-results`, `media-batch-data`, `media-inspector-cache`, same class) and run `install` with `RWX_CLASS=si-static`. The share must let uid 65534 and the service users write (NFS: export so that root-squash maps to 65534, or `0777`). SQLite-backed volumes and PostgreSQL stay on fast local or block storage, never NFS. A claim that stays `Pending` means a binding rule is off: `kubectl -n streaminsight-ingest describe pvc <name>` names the reason. The charts have no "use this existing claim" switch for created claims, so pre-binding through the PV is the supported way. Standard Kubernetes binding; not tried on the reference cluster (UNVERIFIED).

### 3.5 Gateway API and controller

`install.sh` requires the Gateway API CRDs `gateways.gateway.networking.k8s.io` and `httproutes.gateway.networking.k8s.io` to exist (cluster scope). On k3s they belong to the `traefik-crd` Helm release: **do not apply upstream CRDs over them**. On any other cluster install the Gateway API standard CRDs and a controller yourself (no manifest for that is in this repository), with: HTTP entrypoint port equal to `GATEWAY_PORT` (container port, Traefik default 8000), request-body limit off, read/write timeouts off (50 GiB uploads; the app enforces the cap `max_upload_bytes` 53687091200).

On k3s, `install.sh` applies `deploy/platform/gateway/traefik-config.yaml` (a `HelmChartConfig` in `kube-system`: enables the Gateway API provider, sets read/write timeouts to 0 s and idle 300 s on `web` and `websecure`) and waits for `deploy/traefik`. It only does so when the CRD `helmchartconfigs.helm.cattle.io` exists.

**RKE2 caution.** That CRD is also shipped by RKE2, so `install.sh` mistakes RKE2 for k3s. On the RKE2 test cluster `install.sh --dry-run` printed `helmchartconfig.helm.cattle.io/traefik created (dry run)` in `kube-system`. A real run would create a HelmChartConfig for a Traefik that does not exist there and then fail at `rollout status deploy/traefik`; on a cluster with a real `rke2-traefik` it would reconfigure the owner's Traefik. Do not run `install.sh` on RKE2 or on any cluster that has its own ingress. See section 5.

### 3.6 Site values to edit before installing

| File | What to set |
|---|---|
| `deploy/platform/site.env` (or environment) | `GATEWAY_HOSTNAME` (default is the reference name `streaminsight.example.org`: **set your own**), `GATEWAY_CLASS`, `GATEWAY_PORT`, `FAST_STORAGE_CLASS`, `RWX_STORAGE_CLASS`, `INSTALL_NFS_CSI`, `INSTALL_NFS_STORAGECLASS`, `NFS_SERVER`, `NFS_SHARE`, `INSTALL_PGDUMP_CRONJOBS`; `APPARMOR_UNCONFINED` in `versions.env` |
| `deploy/site/notification-service.values.yaml` | `config.serverTimezone`, `networkPolicy.apiServerCidrs` (addresses the Kubernetes API answers on: `kubectl get endpoints kubernetes`), `networkPolicy.exceptCidrs` (pod and service CIDRs) |
| `deploy/site/health-service.values.yaml` | `config.serverTimezone`, `networkPolicy.apiServerCidrs`, `networkPolicy.nodeCidrs` (one /32 per node), `networkPolicy.gatewayNamespace` (namespace of the Gateway controller pods) |
| `deploy/site/node-agent.values.yaml` | `nodeDisks` (reference: `/var/lib/rancher/k3s/storage`; managed clusters: `nodeDisks: []`) |
| `deploy/site/media-ingest.values.yaml` | `networkPolicy.apiServerCidrs` (without it the pod crash-loops), `networkPolicy.gatewayNamespace` (chart default blocks the Gateway: 502), `config.publicHost`, `uploadServers.ftp.masqueradeAddress` (required for FTP passive mode), the SFTP and SMB image repositories and tags (reference registry, tag `1.0.0-7d187c7`) |

Multi-node and shared-cluster notes for these files:

- On a cluster with several control-plane nodes `apiServerCidrs` must list every address of `kubectl get endpoints kubernetes` (three in the RKE2 test); `nodeCidrs` takes one /32 per node that can run the pods.
- In `media-ingest.values.yaml` the three upload servers (SFTP, FTP, SMB) are enabled, and the chart default `serviceType: LoadBalancer` creates three LoadBalancer Services with 20 passive-FTP ports at install time. On a cluster with a load-balancer controller that requests real addresses. Set `uploadServers.sftp.enabled`, `uploadServers.ftp.enabled` and `uploadServers.smb.enabled` to `false` unless you want them. Do not switch to `uploadServers.serviceType: ClusterIP`: the template then renders `externalTrafficPolicy: Local`, which a ClusterIP Service rejects (verified with `helm template`; defect D20 in section 14).
- `node-agent.values.yaml` `nodeDisks` is a hostPath on each node: point it at a directory that exists on your nodes, or `[]`.

`si-release.sh` passes `deploy/site/notification-service.values.yaml`, `health-service.values.yaml`, `node-agent.values.yaml` and `media-ingest.values.yaml` with `-f`. These files are tracked in git: edit a copy or commit your own change, and do not leave site edits mixed with a release upgrade.

---

## 4. Access to images

Images are tagged `<semver>-<sha7>` in one repository per service, `streaminsight/<service>`, immutable tags. Nobody outside account 123456789012 can pull the reference ECR. Choose one path.

### 4.1 Path A: pull from ECR with a pull secret

For a principal that can read ECR (`ecr:GetAuthorizationToken`, `ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`) in `us-east-1`:

```bash
deploy/si-release.sh pull-secret
```

Creates or refreshes Secret `ecr-pull` (docker-registry) in `streaminsight-staging` and `streaminsight-ingest` from `aws ecr get-login-password`. It calls the AWS CLI on the machine that runs the script, so that machine needs ECR credentials. The script passes the token with `--docker-password=`: it is visible in `ps` on that host for the duration of the call (D18). From a shared host create the secret from stdin instead: build a `dockerconfigjson` document on a trusted machine (the ECR token, never written to a file) and pipe it in, once per namespace (`streaminsight-staging` and `streaminsight-ingest`; the RKE2 test used this):

```bash
<command that prints the dockerconfigjson document> | kubectl --kubeconfig=$KUBECONFIG -n <ns> create secret generic ecr-pull --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/dev/stdin
```

**The token lasts 12 hours**; after that new pods (KEDA jobs, restarted probes, scale-ups) fail with `ImagePullBackOff`. Keep it fresh by one of:

- k3s: a kubelet credential provider (`image-credential-provider-*` keys in `/etc/rancher/k3s/config.yaml`; the reference cluster uses this and it was not inspected; the provider binary is not in this repository). Then run the install with `PULL_SECRET=` (empty).
- Not on AWS: CronJob template `deploy/platform/registry/ecr-refresh.yaml.tmpl` (every 6 h; needs a Secret `ecr-refresh-aws` with a dedicated IAM user key that you create in `streaminsight-build`; never run, UNVERIFIED):

```bash
sed -e 's|__ECR_REGISTRY__|<acct>.dkr.ecr.us-east-1.amazonaws.com|' -e 's|__AWS_REGION__|us-east-1|' deploy/platform/registry/ecr-refresh.yaml.tmpl | kubectl --kubeconfig=$KUBECONFIG apply -f -
```

- EKS: the node role pulls from ECR; use `PULL_SECRET=`.

`PULL_SECRET` adds `imagePullSecrets[0].name=<secret>` to every release, including `probe-worker`, whose ServiceAccount hands it to the probe pods the operator creates. Public images (PostgreSQL, NATS, KEDA, nginx, busybox) need no secret.

### 4.2 Path B: mirror to your own registry

Copy the exact tags of the manifest (`deploy/release/release-1.5.env`) plus the two upload-server images (`media-ingest-sftp`, `media-ingest-smb`, tag in `deploy/site/media-ingest.values.yaml`). The source needs read access to ECR (`ecr:GetAuthorizationToken`, `ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`). The list is generated from the manifest, so it also works for an empty cluster. The repository name equals the release name with `_` replaced by `-` (UNVERIFIED for every service: check `images.txt` against ECR before copying).

```bash
#!/usr/bin/env bash
# mirror-streaminsight-images.sh  (changes nothing on any cluster)
set -euo pipefail
. deploy/release/release-1.5.env
SRC_REG=${REG_DEFAULT%/streaminsight}                      # <acct>.dkr.ecr.us-east-1.amazonaws.com
DST_REG=${DST_REG:?e.g. registry.example.com/streaminsight} # your registry prefix, no trailing slash
: > images.txt
for v in $(compgen -A variable TAG_); do
  svc=${v#TAG_}; echo "${REG_DEFAULT}/${svc//_/-}:${!v}" >> images.txt
done
# the two upload servers (tag from deploy/site/media-ingest.values.yaml)
echo "${REG_DEFAULT}/media-ingest-sftp:1.0.0-7d187c7" >> images.txt
echo "${REG_DEFAULT}/media-ingest-smb:1.0.0-7d187c7"  >> images.txt
sort -u -o images.txt images.txt; cat images.txt

# 2a. crane
aws ecr get-login-password --region us-east-1 | crane auth login "$SRC_REG" -u AWS --password-stdin
# crane auth login <your registry> ...   (your own login here)
while read -r img; do crane copy "$img" "${DST_REG}/${img#${REG_DEFAULT}/}"; done < images.txt
# 2b. or skopeo (all architectures, keeps digests)
# SRC_CREDS="AWS:$(aws ecr get-login-password --region us-east-1)"
# while read -r img; do skopeo copy --all --src-creds "$SRC_CREDS" "docker://$img" "docker://${DST_REG}/${img#${REG_DEFAULT}/}"; done < images.txt
```

Offline or air-gapped site: copy to a directory or archive instead and carry it across: `skopeo copy --all "docker://$img" "dir:<path>/<name>"` on the connected host, then `skopeo copy --all "dir:<path>/<name>" "docker://${DST_REG}/<name>:<tag>"` inside (UNVERIFIED; the commands are standard skopeo). `si-media-base` is only needed when you build images (4.3). Destination repositories need not be immutable. Then:

```bash
REG=registry.example.com/streaminsight PULL_SECRET=<your secret or empty> deploy/si-release.sh plan
```

and edit the two image repositories in `deploy/site/media-ingest.values.yaml`. Images of running probes are replaced through source-controller `probeImage` (section 10.2).

### 4.3 Path C: build with Kaniko in the cluster

Needs an ECR-capable AWS profile; `deploy/kaniko/build.sh` hard-codes `<acct>.dkr.ecr.us-east-1.amazonaws.com` and creates the ECR repository (immutable) when missing. Builds run as Jobs in `streaminsight-build` with `appArmorProfile: Unconfined` (`APPARMOR_UNCONFINED=true` default; set it empty off k3s). Requires `envsubst` on the workstation.

```bash
deploy/kaniko/create-aws-secret.sh
```

Creates Secret `kaniko-aws` in `streaminsight-build` from your AWS profile (it contains AWS credentials, possibly a session token; it expires with the session; delete it when done).

```bash
deploy/kaniko/mirror-kaniko.sh
```

Optional: mirrors the pinned Kaniko image (`ghcr.io/osscontainertools/kaniko@sha256:0c0b6c02...`, v1.29.0) into ECR; needs `crane`. Without it the build pulls from ghcr.io.

Build the base image first, then each service. Every Dockerfile defaults `BASE_IMAGE` to the reference ECR digest, so pass your own:

```bash
deploy/kaniko/build.sh si-media-base services/si-media-base 1.0.0
```

```bash
services/<svc>/prepare-context.sh
```

```bash
deploy/kaniko/build.sh <svc> build-context/<svc> <semver>-<sha7> --build-arg BASE_IMAGE=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base:1.0.0
```

`<semver>` is `services/<svc>/VERSION`. Most `prepare-context.sh` scripts archive a **baseline commit** of `./src` (default in the script, override with `BASELINE=<sha>`); the baseline must exist in your clone. The services to build for this profile are the 18 releases of section 1, plus `media-ingest-sftp` and `media-ingest-smb` (`services/media-ingest/images/{sftp,smb}`, build arg `BASE_IMAGE=debian:bookworm-slim@sha256:<digest>`; context is the image directory). A build that you run yourself produces new tags: copy `deploy/release/release-1.5.env` and put your tags in it (section 6.2). The full Kaniko loop was derived from the scripts and **not run** for all 18 services on an empty cluster.

Kaniko prints `failed to create fsnotify watcher: too many open files` at the end of the log. Ignore it: the script decides by Job status and by the digest in ECR. If the log stream ends early the script says `checking Job status`.

---

## 5. Install the platform

One idempotent script installs, in this order (`deploy/platform/install.sh`):

| # | Step | Scope | Changes |
|---|---|---|---|
| 1 | `deploy/namespaces.yaml` | cluster | the four namespaces (3.3) |
| 2 | `priorityclasses.yaml` | cluster | PriorityClass `si-probe` (100000, preempting; on a shared cluster use `preemptionPolicy: Never`, section 3.3) |
| 3 | CRDs `livesources`, `proberollouts` (server-side apply, wait for `established`) and `policies/si-source-secrets-guard.yaml` | cluster | ValidatingAdmissionPolicy limiting the registry's Secret writes to label `streaminsight.io/component=source-passphrase` |
| 4 | optional NFS CSI driver 4.13.6 in `kube-system` and `fix-nfs-csidriver.sh` (`INSTALL_NFS_CSI=true`) | cluster | Helm release `csi-driver-nfs`; recreates CSIDriver `nfs.csi.k8s.io` |
| 5 | optional StorageClass from `storage/nfs-storageclass.yaml.tmpl` (`INSTALL_NFS_STORAGECLASS=true`) | cluster | class `$RWX_STORAGE_CLASS`, default if `NFS_DEFAULT_CLASS=true` |
| 6 | check Gateway API CRDs exist | cluster | read-only |
| 7 | k3s only: `gateway/traefik-config.yaml` and wait for Traefik | cluster (`kube-system`) | Traefik redeploys with the Gateway API provider on |
| 8 | Gateway `streaminsight` in `streaminsight-staging` (class, port, hostname patched in), wait for the GatewayClass `Accepted` | ns | one HTTP listener bound to `GATEWAY_HOSTNAME`, admits routes from namespaces labelled `part-of=streaminsight` |
| 9 | CloudNativePG 0.29.1 (operator 1.30.1) in `cnpg-system` | cluster + ns | operator Deployment, CRDs |
| 10 | `cnpg/create-role-secrets.sh` | ns | Secrets `<role>-db-credentials` (random, never printed, existing kept) for pq, mediabatch, mediainspector, analysis, catalog, alarms, scte35, metrics, notify, health |
| 11 | Cluster `si-pg` (1 instance, PostgreSQL 17.7, 8Gi + 2Gi WAL on `FAST_STORAGE_CLASS`; AppArmor Unconfined kept only if `APPARMOR_UNCONFINED=true`), wait `Ready` up to 600 s | ns | PostgreSQL |
| 12 | optional `pg_dump` CronJobs (`INSTALL_PGDUMP_CRONJOBS=true`) | ns | see section 10.3 |
| 13 | NATS 2.15.2 (1 replica, 4Gi PVC, JetStream `maxSize` 3500Mi) then Job `nats-streams-bootstrap` | ns | streams `TELEMETRY` (2 h, 2 GiB), `EVENTS` (7 d, 768 MiB; subjects `si.v1.scte35.>`, `analysis.>`, `alarm.>`, `health.>`); KV buckets `SI_LEGACY_BRIDGE`, `SOURCE_STATE_SHADOW`, `SOURCE_STATE`, `NODE_STATE`, `SOURCE_DETAIL` |
| 14 | KEDA 2.21.0 in `keda` | cluster | operator, metrics server, admission webhooks |

Two KV buckets are legacy leftovers (`SI_LEGACY_BRIDGE`, `SOURCE_STATE_SHADOW`) that the legacy-free install still creates and health-service still reads.

**Do not run `install.sh` on RKE2 or on any cluster that has its own ingress.** It applies `gateway/traefik-config.yaml` whenever the CRD `helmchartconfigs.helm.cattle.io` exists, and RKE2 ships that CRD (section 3.5, defect D17). Run the steps of the table above one by one instead (each row names the file or chart; the exact commands the RKE2 test used are not in this repository, so read `deploy/platform/install.sh` and copy its command for each row). A flag `SKIP_TRAEFIK_CONFIG=true` is proposed in D17 but does not exist in the script today (verify before use).

**No Gateway controller on the cluster** (no GatewayClass): `install.sh` has no switch to skip the Gateway and stops at `kubectl wait gatewayclass/<class>` (300 s, rows 6 to 8) before CNPG, NATS and KEDA (read from the script; the real script was not run). Skip rows 6 to 8 and run rows 9 to 14 by hand. A flag `INSTALL_GATEWAY=false` is proposed in D17 and does not exist today (verify). Routes are still created by the charts (16 HTTPRoutes in the RKE2 test), but without a Gateway nothing accepts them and the services are reachable only by `kubectl port-forward`.

Multi-node edits before rows 11 and 13: PostgreSQL `instances` and anti-affinity, NATS cluster values and stream replicas (section 2.3). The `Expected` lines below (`INSTANCES 1`, one NATS member) are for the single-node files.

Look first (still reads the cluster: it checks for the Gateway API CRDs):

```bash
KUBECONFIG=$KUBECONFIG deploy/platform/install.sh --dry-run
```

Then run it with your site values (example: NFS provisioned by the script, no AppArmor workaround):

```bash
GATEWAY_HOSTNAME=$GW_HOST FAST_STORAGE_CLASS=local-path RWX_STORAGE_CLASS=nfs INSTALL_NFS_CSI=true INSTALL_NFS_STORAGECLASS=true NFS_SERVER=<ip> NFS_SHARE=<export path> APPARMOR_UNCONFINED=false KUBECONFIG=$KUBECONFIG deploy/platform/install.sh
```

`GATEWAY_HOSTNAME` set to an empty string leaves the listener without hostname (the script warns). With no catch-all route in this profile the risk is smaller than in the strangler install, but any other site on that ingress IP would then also reach these routes.

Verify:

```bash
kubectl --kubeconfig=$KUBECONFIG get ns -l app.kubernetes.io/part-of=streaminsight -L pod-security.kubernetes.io/enforce
```

Expected: build, data, ingest `privileged`; staging `baseline`.

```bash
kubectl --kubeconfig=$KUBECONFIG get crd livesources.streaminsight.io proberollouts.streaminsight.io
```

```bash
kubectl --kubeconfig=$KUBECONFIG get validatingadmissionpolicy,validatingadmissionpolicybinding si-source-secrets-guard
```

```bash
kubectl --kubeconfig=$KUBECONFIG get gatewayclass
```

Expected: your class, `ACCEPTED True`.

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-staging get gateway streaminsight
```

Expected: `PROGRAMMED True` and an `ADDRESS`. Point DNS (or `/etc/hosts`) for `$GW_HOST` at that address.

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data get cluster.postgresql.cnpg.io si-pg
```

Expected: `INSTANCES 1`, `READY 1`, `Cluster in healthy state`, primary `si-pg-1`. With the 2-instance recipe: `INSTANCES 2`, `READY 2` (113 s from apply to Ready in the RKE2 test).

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data get secret | grep -c db-credentials
```

Expected: `10`.

```bash
si_nats stream ls
```

Expected: `EVENTS`, `TELEMETRY`.

```bash
si_nats kv ls
```

Expected: `NODE_STATE`, `SI_LEGACY_BRIDGE`, `SOURCE_DETAIL`, `SOURCE_STATE`, `SOURCE_STATE_SHADOW`.

```bash
kubectl --kubeconfig=$KUBECONFIG -n keda get pods
```

Expected: `keda-operator`, `keda-operator-metrics-apiserver`, `keda-admission-webhooks` Running.

If the Cluster never reaches Ready: `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data describe cluster si-pg` (managed-role errors point to missing role Secrets; `applyFSGroup failed` points to 3.4; `could not signal for checkpoint` points to AppArmor, section 12).

---

## 6. Install StreamInsight

### 6.1 With `deploy/si-release.sh` and `PROFILE=legacy-free`

What the profile does (read from the script): installs the 18 releases of section 1 in the order of the manual table below; runs the service's `db-init.sh` before each chart that has a database; sets every route ON (there is no other upstream); source-registry in `primary` mode with no follower; every probe records (`record=probe`, operator `shadowDefault=false`); alarm-service `publishRecorded=true`; all legacy URLs and fallbacks off; health-service clean-database owners are the four native services; media-catalog learns the in-use checkers right after probe-gateway; source-controller gets `probeImage=$REG/probe-worker:<TAG_probe_worker>`. Every release is installed with `helm upgrade --install ... --wait`. Nothing is written to disk and no credential is printed or stored by the script. `--dry-run` or `plan` print every command (with `printf %q`) without running anything. Note: the printed `helm` and `kubectl` commands contain the kubeconfig **path** (not its contents); remove it before pasting output anywhere (section 14, D12).

Settings (environment variables, from the script header):

| Variable | Default | Meaning |
|---|---|---|
| `PROFILE` | `strangler` | must be `legacy-free` here (default would install legacy-core and five bridges) |
| `MANIFEST` | `deploy/release/release-1.5.env` for legacy-free | release tags |
| `REG` | `REG_DEFAULT` of the manifest (reference ECR) | registry prefix |
| `PULL_SECRET` | `ecr-pull` | imagePullSecret added to every release; empty means none |
| `RWX_CLASS` | `nfs` | RWX class for `si-media`, pq results, media-batch data, media-inspector cache |
| `REPORT_CLASS` | `$RWX_CLASS` | class of report-service's 5Gi claim `report-service-files` |
| `FAST_CLASS` | `local-path` | not used by the legacy-free table (it belonged to legacy-core) |
| `SI_MEDIA_SIZE` | `500Gi` | size of `si-media`. Set it below the free space of the RWX backend: a provisioner with limited space refuses 500Gi (the RKE2 test used `50Gi`) |
| `SI_MEDIA_VOLUME` | empty | bind `si-media` to this existing PV |
| `APPARMOR_UNCONFINED` | `true` | only reaches `probe-worker` (section 14, D6) |
| `AWS_REGION`, `ECR_REGISTRY` | `us-east-1`, from `REG` | `pull-secret` only |

Commands: `plan`, `pull-secret`, `media-storage`, `install [release ...]`, `upgrade [release ...]`, `status`. `--dry-run` must be the first argument. `KUBECONFIG` must be exported even for a dry run.

Steps:

1. Pull secret (skip with `PULL_SECRET=` when nodes pull without it):

```bash
deploy/si-release.sh pull-secret
```

2. Media volume. Creates PVC `si-media` (RWX) and Job `si-media-init` in `streaminsight-ingest`, which creates `captures uploads pq/references pq/outputs pq/inbox/{references,encodes,other} .staging` as mode 0777 owned by uid 65534 (image `busybox:1.36.1` from Docker Hub). It must complete **before** any service that mounts `si-media`, otherwise the kubelet creates the directories as `nobody` mode 0755 and the services cannot write (waits 180 s):

```bash
PROFILE=legacy-free RWX_CLASS=nfs SI_MEDIA_SIZE=500Gi deploy/si-release.sh media-storage
```

Lower `SI_MEDIA_SIZE` if the RWX backend has less free space. If the Job fails with `chmod: .: Operation not permitted`, the export root is not owned by uid 65534 (section 12, D21).

3. Edit the four site files (3.6), then look at the plan:

```bash
PROFILE=legacy-free RWX_CLASS=nfs deploy/si-release.sh plan
```

In the RKE2 test `plan` printed 18 installs and a server-side `helm install --dry-run=server` of all 18 charts returned `pending-install` in 34 s.

Expected shape (for each release):

```text
== install web-ui  web-ui:1.9.3-af75523
+ helm --kubeconfig <path> upgrade --install web-ui deploy/web-ui -n streaminsight-staging --set image.repository=<REG>/web-ui --set image.tag=1.9.3-af75523 --set imagePullSecrets[0].name=ecr-pull --set route.enabled=true --wait
```

and `+ deploy/<chart>/db-init.sh` lines before database-backed charts.

4. Install everything (the list is the whole profile; a failure stops the script, re-running is safe because every step is `upgrade --install` and every `db-init.sh` is idempotent):

```bash
PROFILE=legacy-free RWX_CLASS=nfs deploy/si-release.sh install
```

Measured in the RKE2 test (`RWX_CLASS=nfs APPARMOR_UNCONFINED=false`, two workers): 14 minutes 3 seconds for all 18 releases, of which `node-agent` took 257 s because the kubelet rejected its pods (section 3.2, D16); `pq-service` took 90 s, the others 10 to 50 s. Without the node-agent problem about 9 minutes. After `install`, `status` showed desired equal to running for all 18.

Install a subset (names are the release names of section 1; the dependency order of the table below still applies):

```bash
PROFILE=legacy-free deploy/si-release.sh install web-ui pq-service
```

5. Status (desired tag from the manifest against the tag of the running Helm release):

```bash
PROFILE=legacy-free deploy/si-release.sh status
```

Expected, one row per release, columns `RELEASE NAMESPACE DESIRED RUNNING` with the namespace shown without the `streaminsight-` prefix, for example `web-ui   staging   1.9.3-af75523   1.9.3-af75523`; a missing release shows `not installed`.

### 6.2 Pinning tags

The tags are in `deploy/release/release-1.5.env` (`TAG_<release with - replaced by _>=<semver>-<sha7>`, plus `APP_VERSION` and `REG_DEFAULT`). To pin your own set, copy the file, change the tags, and pass it:

```bash
cp deploy/release/release-1.5.env deploy/release/my-site.env
```

```bash
PROFILE=legacy-free MANIFEST=deploy/release/my-site.env deploy/si-release.sh plan
```

Tags in ECR are immutable: a fix is a new tag, never a re-push. Tags in the shipped manifest at this commit:

```text
web-ui 1.9.3-af75523            pq-service 1.4.0-c9f48f5        media-batch 1.2.3-c60947d
media-inspector 1.3.1-75a61ce   media-catalog 1.5.0-ae0f650     ts-analysis 1.4.2-75a61ce
alarm-service 1.2.0-f814381     scte35-service 1.1.0-f814381    metrics-service 1.2.0-f814381
notification-service 1.2.2-bf11292  health-service 1.2.0-bf11292  source-registry 1.2.0-59a07b5
probe-gateway 1.4.1-1ba9971     probe-worker 1.4.0-1ba9971      source-controller 1.2.0-59a07b5
node-agent 1.0.0-378807b        media-ingest 1.0.0-f814381      report-service 1.0.0-f814381
```

(`docs/release-1.0.md` documents releases 1.0 to 1.8; the `release-1.5.env` file already carries the later tags of releases 1.6 to 1.8, see section 14, D9.) The upload-server images are not in the manifest (D3).

### 6.3 Expected result

After `install` completes:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-staging get deploy
```

Expected Ready: web-ui 2/2, source-registry-api 2/2 (HPA), probe-gateway 2/2, source-controller 2/2, alarm-service-api 2/2 and `alarm-service-ingest` 1/1, scte35-service-api and `-ingest`, metrics-service-api and `-writer` 1/1, notification-service 2/2, report-service 2/2.

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get deploy
```

Expected Ready: pq-api, media-batch-api, media-inspector-api, media-catalog-api, ts-analysis-api (2 each, HPAs), media-ingest 1/1, health-service 2/2; DaemonSets `probe-worker-node` (one per node labelled multicast or probe) and `node-agent` (one per node). No `legacy-*` pod must exist.

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get scaledjob
```

Expected `READY True` for pq-worker, pq-report, media-batch-worker, media-batch-audio, media-inspector-proxy, ts-analysis-worker (names as in the charts; verify in your cluster).

Per-service verification is in section 9.

### 6.4 Manual install, per service (without the script)

Common form (the script's exact form). `<img>` equals the release name except where noted; add `--set 'imagePullSecrets[0].name=ecr-pull'` when you use a pull secret:

```bash
helm --kubeconfig $KUBECONFIG upgrade --install <release> deploy/<chart> -n <namespace> --set image.repository=$REG/<img> --set image.tag=<tag> <flags> --wait
```

Run `deploy/<chart>/db-init.sh` first where the table says so (`KUBECONFIG` exported; `DRY_RUN=1` prints the plan; each script reuses the `<role>-db-credentials` Secret, adds the managed role to `si-pg` if missing, applies a `Database` CR, and creates the app Secret `<name>` with key `uri` in the service namespace). The pre-install hook Job (`migrate`) needs that Secret. `NOLEG` below means `--set-string config.legacyUrl= --set config.legacyFallback=false --set config.antiEntropySeconds=0`. The **chart defaults** still point at legacy-core (`legacy.claimName: legacy-core-data`, `legacyUrl: http://legacy-core...`), so the flags are mandatory, not optional (D8).

| # | Release (chart, namespace) | db-init and app Secret | Flags (legacy-free) | Depends on |
|---|---|---|---|---|
| 0 | `si-media` PVC and Job | none | `deploy/si-release.sh media-storage` | RWX class, namespaces |
| 1 | web-ui (`web-ui`, staging) | none | `--set route.enabled=true` | Gateway |
| 2 | pq-service (ingest) | yes, `pq-db` | `--set legacy.claimName=si-media --set route.enabled=true --set results.storageClassName=<rwx>` | si-media, PostgreSQL, KEDA, NATS |
| 3 | media-batch (ingest) | yes, `media-batch-db` | `--set legacy.claimName=si-media --set route.enabled=true --set data.storageClassName=<rwx>` | same |
| 4 | media-inspector (ingest) | yes, `media-inspector-db` | `--set legacy.claimName=si-media --set route.enabled=true --set data.storageClassName=<rwx>` | same |
| 5 | media-catalog (ingest) | yes, `media-catalog-db` | `--set route.enabled=true --set-string config.legacyUrl=` | si-media |
| 6 | ts-analysis (ingest) | yes, `ts-analysis-db` | `--set legacy.claimName=si-media --set route.enabled=true --set dbRoute.enabled=false --set-string config.legacyUrl=` | NATS stream `EVENTS` |
| 7 | alarm-service (staging) | yes, `alarm-service-db` | `--set route.enabled=true NOLEG --set config.publishRecorded=true` | NATS |
| 8 | scte35-service (staging) | yes, `scte35-service-db` | `--set route.enabled=true NOLEG` | NATS |
| 9 | metrics-service (staging) | yes, `metrics-service-db` | `--set route.enabled=true NOLEG` | NATS `TELEMETRY` |
| 10 | source-registry (staging) | none | `--set route.enabled=true --set config.mode=primary --set follower.enabled=false --set rbac.write=true --set-string config.legacyUrl=` | CRDs, policy |
| 11 | probe-gateway (staging) | none | `--set route.enabled=true --set-string config.legacyUrl= --set config.historyUrl=http://metrics-service-api.streaminsight-staging.svc.cluster.local` | metrics-service, NATS |
| 11b | media-catalog upgrade: in-use checkers | none | `helm upgrade media-catalog deploy/media-catalog -n streaminsight-ingest --reset-then-reuse-values --set-json 'config.inUseUrls=["http://ts-analysis-api.streaminsight-ingest.svc.cluster.local","http://probe-gateway.streaminsight-staging.svc.cluster.local"]'` | 6, 11 |
| 12 | probe-worker (ingest) | none | `--set appArmorUnconfined=<true on k3s/Ubuntu 26.04, else false>` | PriorityClass `si-probe`, node labels |
| 13 | source-controller (staging) | none | `--set replicaCount=2 --set config.shadowDefault=false --set probeImage=$REG/probe-worker:<TAG_probe_worker>` | 12, CRDs, KV buckets |
| 14 | notification-service (staging) | yes, `notify-service-db` | `-f deploy/site/notification-service.values.yaml --set route.enabled=true --set config.agentVersion=<APP_VERSION>` | NATS |
| 15 | node-agent (ingest) | none | `-f deploy/site/node-agent.values.yaml` | KV `NODE_STATE` |
| 16 | health-service (ingest) | yes, `health-service-db` | `-f deploy/site/health-service.values.yaml --set route.enabled=true --set dbRoute.enabled=true --set config.eventSubject=live` and `--set-json config.owners=[...]` (below) | 6, 7, 8, 9, 15 |
| 17 | media-ingest (ingest) | yes, `media-ingest-db` | `-f deploy/site/media-ingest.values.yaml --set route.enabled=true` | si-media, media-catalog, pq-service |
| 18 | report-service (staging) | yes, `report-service-db` | `--set route.enabled=true --set files.storageClassName=<rwx>` | 7, 8, 9, 14, 16, 10 |

`config.owners` for health-service (clean-database fan-out), as in the script:

```text
[{"name":"ts-analysis","url":"http://ts-analysis-api.streaminsight-ingest.svc","kind":"purge","map":{"analyses":"analyses"}},{"name":"alarm-service","url":"http://alarm-service-api.streaminsight-staging.svc","kind":"purge","map":{"alarms":"alarms"}},{"name":"scte35-service","url":"http://scte35-service-api.streaminsight-staging.svc","kind":"purge","map":{"scte35":"scte35"}},{"name":"metrics-service","url":"http://metrics-service-api.streaminsight-staging.svc","kind":"purge","map":{"samples_1s":"metrics","pid_1m":"pid_metrics","srt_1m":"srt_metrics"}}]
```

Notes that apply to manual and scripted installs:

- Namespaces: the staging namespace is PSA `baseline`; it rejects `appArmorProfile: Unconfined`, so source-controller's own pod runs without it (its probe pods in `streaminsight-ingest` use `config.apparmorUnconfined`, default true).
- `config.idBase` of ts-analysis (1000000) and of alarm-service and scte35-service (1000000000) must never be lowered after go-live.
- integers in values files must be plain digits; KEDA `requests.cpu` values must stay quoted strings (section 12).
- Every database service has a pre-install/pre-upgrade migrate hook Job; it fails with `Secret not found` if `db-init.sh` was not run (section 12).
- Probe pods are created only by source-controller. Never `kubectl apply` a probe pod.

---

## 7. First run

The application has **no login and no accounts**: anyone who can open the UI can change configuration (`docs/design/cycle18-admin-page.md`, recommendation "no application login"). The "Admin" tab is a settings page, not an access boundary. Restrict access at the network level. There is no admin account to create.

Open `http://$GW_HOST/` (DNS or `/etc/hosts` pointing at the Gateway address). Plain `http://<ip>/` returns the controller's 404 because the listener is bound to the hostname. Without DNS:

```bash
GW=$(kubectl --kubeconfig=$KUBECONFIG -n streaminsight-staging get gateway streaminsight -o jsonpath='{.status.addresses[0].value}')
```

```bash
si_curl -s -o /dev/null -w '%{http_code}\n' http://$GW/
```

Expected: `200`.

### 7.1 Time zone

Default display zone for notifications and health is `America/New_York` (`config.serverTimezone` in the two site files). It is a runtime setting, no restart: `utc`, `server` (the zone in `config.serverTimezone`, default mode) or `zone:<IANA>`. Through the Gateway (route is ON in this profile):

```bash
si_curl -s http://$GW/v1/notifications/settings | jq .timezone
```

```bash
si_curl -s -X POST http://$GW/v1/notifications/settings -H 'Content-Type: application/json' -d '{"timezone":"zone:Europe/Paris"}'
```

`timezone.effective` is the IANA name the other components follow (health-service re-reads it every 5 minutes). The UI itself does not yet read the setting; PQ report times use `report.timezone` of pq-service (default UTC). Source: `archive/cycles-0-25:docs/deployment-guide.md` 6.2. Verified in the RKE2 test: `POST` of `{"timezone":"zone:Europe/Paris"}` returned 200 with effective `Europe/Paris`; resetting to `server` gave `America/New_York`.

### 7.2 Import inputs from an XLSX (or add them one by one)

On an empty cluster there are no inputs. The `LiveSource` list is empty:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get livesources
```

Export the inputs from an existing StreamInsight or monolith that has them (read-only; the passphrase column is never exported):

```bash
curl -s -o inputs.xlsx 'http://<other host>/api/inputs/export?format=xlsx'
```

The XLSX import was not run in the RKE2 test (UNVERIFIED); the test added two SRT caller inputs with `POST /api/streams` instead (below), and the `LiveSource` reached phase Running in 9 s.

Import in the UI: Admin > Inputs > Import inputs, choose the file (max 2 MiB), review the preview (rows and actions), confirm the import (the API needs `confirmation: "IMPORT"`). API equivalent: `POST /api/inputs/import` with the raw workbook as the body returns a preview with a `revision`; then `POST /api/inputs/apply` with JSON `{"rows": [...], "confirmation": "IMPORT", "revision": "<revision>"}` (1 to 1000 rows). In this profile the source-registry (primary mode) creates each input as a `LiveSource` with `engine=probe` and `record=probe`; the probe pod starts within seconds. Inputs that are recording or have an armed trigger are refused on update.

The workbook carries no passphrases. For each SRT/RIST source with a passphrase, edit the input in the UI (Overview > input > edit) or `POST /api/streams` with the passphrase; the registry stores it in a Secret named like the `LiveSource` (`ls-<slug>-<hash>`, label `streaminsight.io/component=source-passphrase`). Required fields of `POST /api/streams`: `name`, `url` (scheme `udp://`, `rtp://`, `srt://` or `rist://`); optional `id`, `interface`, `enabled`, `expected_bitrate_bps`, `bitrate_tolerance_percent`, `capture_seconds` (`archive/cycles-0-25:docs/deployment-guide.md` 6.3).

For a multicast input `interface` must equal the value of the node label `streaminsight.io/if-media`.

There is no importer for a monolith `config.json` as a file, and none for remote ingest sources, upload-server accounts or PQ report templates (`docs/design/cycle16-legacy-retirement.md` 6.3, question 2): re-enter those in the UI. Import of a monolith `notifications.json` exists as a one-shot Helm option (`import.enabled=true`, `import.fileSecret=<Secret you create>`, `deploy/notification-service/values.yaml`); it was designed, and not run by this guide.

Check:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get livesources
```

Expected: one row per input, `ENGINE probe`, phase Running once the pod runs; `kubectl ... get pods -l app.kubernetes.io/name=probe-worker` shows one pod per enabled source (label as in `archive/cycles-0-25:docs/deployment-guide.md` 6.3). A source with no matching node shows condition `NoMulticastNode` (`kubectl ... describe livesource <name>`).

### 7.3 Notification settings

Notifications start **globally disabled** with no destinations. In the UI: Admin > Notifications: add a destination (Telegram, Teams, Slack, SMTP or Microsoft Graph email), add a rule, use the test button for that destination only, then switch the global switch on. Webhook URLs and bot tokens are kept only in Secret `si-notify-webhooks` (namespace `streaminsight-staging`, created empty and kept on uninstall); never put them in values files or git. Rules on alarms only fire because this profile sets alarm-service `config.publishRecorded=true`. Delivery status:

```bash
si_curl -s http://$GW/v1/notifications/status | jq '{status, leader}'
```

Expected: `status` ok and one leader. In the RKE2 test the reply showed a leader, `nats: true` and an empty outbox; the `status` field was not captured (UNVERIFIED), and no destination was configured, so delivery was not tested. Email limits: at most one email per minute per destination (`docs/release-1.0.md` release 1.1). Email destinations make monolith 0.14.x and notification-service 1.0.x switch all notifications off: not relevant to a new install.

### 7.4 First capture

UI: Overview > the input card > Capture. Modes: buffer (a snapshot of the rolling buffer), record (with a duration or until stopped), trigger. API (from `src/streamscope/app.py`):

```bash
si_curl -s -X POST http://$GW/api/capture -H 'Content-Type: application/json' -d '{"stream_id":"<id>","mode":"record","duration_s":30}'
```

Expected: HTTP 202 (the status of this POST was not recorded in the RKE2 test; the capture itself worked: two 74,997,712-byte files from a 30 s group capture). Stop early:

```bash
si_curl -s -X POST http://$GW/api/capture/stop -H 'Content-Type: application/json' -d '{"stream_id":"<id>"}'
```

When the recording ends the file appears in the library (`/api/library` is the content-based list the UI uses; `/api/files` is the older extension-based listing), and an analysis starts automatically (`analyze` defaults to true); its id is 1,000,000 or higher (`/api/analyses`). Failure to analyze usually means `config.analyzeUrl` or ts-analysis is down (section 12).

Download and delete (verified in the RKE2 test; the paths are absolute paths as listed by the library):

```bash
si_curl -s -o capture.ts "http://$GW/api/capture/download?path=<absolute path>"
```

```bash
si_curl -s -X DELETE http://$GW/api/capture -H 'Content-Type: application/json' -d '{"path":"<absolute path>"}'
```

The query parameter is `path=`, not `name=`. Library files (uploads included) are removed with `DELETE /api/library/file` and the same JSON body `{"path": ...}`. The thumbnail of a probe answers HTTP 202 at the first request and a JPEG (HTTP 200) afterwards.

### 7.5 Group capture with two inputs

UI: Capture dialog of the main input > Add companion stream > pick the second input (optionally a label such as Source or Output) > Start. Both inputs record from one shared start instant into two files with the same stamp and a group suffix `-g<6 hex>`; the Group captures strip has one Stop all button. API: add `"companions":[{"stream_id":"<second id>","label":"Output"}]` to the capture body above. Stop with `group_id` (`docs/design/cycle30-multi-capture.md`):

```bash
si_curl -s -X POST http://$GW/api/capture/stop -H 'Content-Type: application/json' -d '{"stream_id":"<main id>","group_id":"<gid>"}'
```

Limits: companions must be existing, enabled inputs; at most 4 members; one recording per input. Measured on the lab cluster with two 10 Mb/s multicast inputs for 60 s: start skew 0.2 ms, equal file sizes (`docs/design/cycle30-cluster-results.md`).

### 7.6 Upload with the details dialog

UI: choose the file (TS Analyzer or the upload control of the library); a details dialog opens (name, ID, description, role, tags); the upload starts on Upload or Upload and analyze (the cycle 32 redesign was reverted to this pattern in web-ui 1.9.3, `docs/release-1.0.md`). Uploads go through media-catalog (tus 1.0.0 at `/v1/uploads` with chunks; fallback single request `POST /api/upload`), cap 50 GiB, resumable after a page refresh. Check:

```bash
si_curl -s http://$GW/api/library | jq '.files | length'
```

The response is `{"roots":[...],"files":[...],"facets":...,"truncated":...}`; `jq 'length'` alone returns the number of keys (4), not of files. Check also that the file is listed in the UI (the UI was not opened in the RKE2 test). Through the API (tus), the metadata `role` must be one of `reference`, `encode`, `capture`, `other`, and `target` one of the `upload_targets` of `/api/library` (`uploads`, `pq-references`, `pq-outputs`, `pq-inbox`). Verified in the test: `POST /v1/uploads` returned 201, `PATCH` of 8,999,936 bytes returned 204 with header `X-SI-Analysis-Id`, and the analysis completed. The details dialog itself was not tested. The server-side content check rejects non-TS files on the TS target for tus clients.

Optional SFTP/FTP/SMB upload servers: Admin > Upload servers (media-ingest chart, pods enabled from the UI; LoadBalancer ports through k3s ServiceLB; FTP passive range 30000-30019; not tested; on other clusters see 3.6 and D20 before leaving the site values at their defaults). `packaging/upload-servers/` is a bare-host systemd helper for a non-Kubernetes host and is not used in this install.

---

## 8. Multi-node notes

Tested on two worker nodes of a shared RKE2 cluster (`docs/install-guide-test-log.md`); the install and the pod-level drills below were run there. Node drain, loss of a whole node, multicast relocation and listener probes were not (section 13). What to check when you add a node:

| Check | Command or rule |
|---|---|
| Node settings applied (3.2) on every node that may host probes | `sysctl net.core.rmem_max`, `kubectl get node <n> -o jsonpath='{.status.allocatable.pods}'`, labels (sysctl and `max-pods` were not verified in the RKE2 test; labels were) |
| `probe-worker-node` and `node-agent` DaemonSets have one pod per intended node | `kubectl -n streaminsight-ingest get ds` (verified: one pod per node on two workers) |
| `streaminsight.io/if-media` label equals the NIC name used by inputs on that node | `kubectl get node --show-labels` |
| RWX class reachable from the new node and writable by uid 65534 and 10001 | schedule a test pod with `si-media` (verified from both workers in the RKE2 test) |
| Image pull works from the new node (4.1 token refresh) | `kubectl get pods -o wide` (verified: no `ImagePullBackOff` on either worker) |
| PostgreSQL and NATS: replicated (2.3 recipe) or node-local `local-path` | with the single-node files, a node loss makes both unavailable until the node returns |
| `max_connections` stays 100 | more replicas mean more connections |
| NetworkPolicy CIDRs (`apiServerCidrs`, `nodeCidrs`) include the new node addresses and every control-plane address | `deploy/site/health-service.values.yaml` (verified: 4 NetworkPolicies, no blocked traffic seen, with the three master addresses and the two worker /32s) |
| `relocate.enabled` of the source-controller | default `false`; `true` with 2 or more nodes. The operator accepted `true` with no crash; relocation itself was not exercised (needs drain or cordon) |
| Pods are spread over the nodes | `kubectl get pods -A -o wide`; every 2-replica Deployment had one pod per worker by default scheduler spread (no anti-affinity in most charts, so no guarantee) |

Failure drills. Only own pods were deleted; no drain, cordon or taint. The numbers come from one run each on a 72-CPU-per-node, lightly loaded test cluster (RKE2 v1.36, two workers, a trial admission policy for node pinning, an NFS-ganesha provisioner for RWX, `si-media` 50Gi, PostgreSQL with 2 instances, NATS with 3 members and R3 streams, two SRT inputs at 20 Mb/s). Do not read them as guarantees for another cluster; sources of variation are named in the rows.

| Drill | Command | Expected / documented | Measured (RKE2 test) |
|---|---|---|---|
| Delete one probe pod | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest delete pod <probe pod>` | the operator recreates it; the recording or trigger of that source ends, other sources are unaffected (`docs/design/cycle30-multi-capture.md`); `terminationGracePeriodSeconds` 90 | replacement pod Ready 3.8 s (make-before-break: a new pod with the suffix `-b`; the LiveSource stayed Running); the source status showed `running` at 3.9 s, but the status can be stale for up to its TTL, so this bounds the pod, not the telemetry. Another run placed the replacement on the other worker: probes move between nodes |
| Probe image change for all probes | section 10.2 | about 95 s paced for all probe pods (`docs/release-1.0.md` release 1.7); rollout is 5 % at a time (`maxUnavailablePercent`); 1,000 sources rolled in 2.76 min on fake pods | not measured on multiple nodes |
| Leader pod of source-controller deleted | `kubectl ... delete pod <Lease holder>` | takeover target <= 20 s | other replica took the Lease in 3.0 s; Deployment 2/2 again in 4.3 s |
| Leader pod of notification-service deleted | same | hand-over 8-17 s (`archive/cycles-0-25:docs/deployment-guide.md` 5.12, 7.2) | other replica became leader in 8.2 s; 2/2 in 8.4 s |
| Leader pod of health-service deleted | same | hand-over 8-17 s | not measured in the RKE2 test (single node only) |
| Drain a node | `kubectl --kubeconfig=$KUBECONFIG drain <node> --ignore-daemonsets --delete-emptydir-data` | PDBs exist for several services (`minAvailable: 1`); multicast probes of that node cannot move to a node without the labels; with node-local PVs PostgreSQL and NATS stay down | **not measured** |
| Loss of a whole node | power off or isolate the node | with the 2-node recipe: if it is the node with two of three NATS members, JetStream loses quorum; PostgreSQL has one instance left | **not measured** |
| NATS: delete the pod that leads `TELEMETRY` (3 members, R3) | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data delete pod nats-0` (the pod that leads the stream: `si_nats stream info TELEMETRY`) | JetStream files are on the PVC; probes and services reconnect | the stream was usable on a new leader after 2.1 s; no failed `stream info` poll; sequence numbers stayed contiguous (messages 545 to 639), so no message loss; the replacement pod was Ready after 41 s (graceful shutdown). A second run (`nats-2`): leader moved to `nats-0`, sequence continuous, not timed |
| PostgreSQL primary pod deleted (2 instances) | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data delete pod si-pg-1` | with 2 or more instances CNPG promotes a replica; a PostgreSQL outage longer than about 90 s restarts an alarm ingest pod, which resumes from its cursor (`deploy/README.md` 5.7) | `si-pg-2` was promoted at 185.4 s and the `si-pg-rw` endpoint moved at 185.5 s; the old primary kept serving until 184 s; cluster healthy 2/2 at 198 s. See the note below |

PostgreSQL pod delete takes about 185 s to promote. CloudNativePG waits out a smart shutdown of the old primary, 180 s by default, before it promotes the replica; the old primary kept serving for 184 s. The application sees failed reads around the switch: in the test one API read failed (a 3 s poll between 184 and 188 s), `scte35-service-ingest` restarted 2 times, and `health-service` logged `PoolTimeout` and connection timeouts. All of it healed by itself. The CloudNativePG documentation has a cluster setting for this wait; the test log does not say how to set it, so look up the field for operator 1.30.1 (verify) before you shorten it, and test the effect. A node crash is a different case from a pod delete and was **not measured**.

Do not drain the only media/probe node while a recording is running.

---

## 9. Verify

Run after section 6. Define `GW` as in section 7. All 23 rows were run in the RKE2 test except rows 4 (Gateway) and 5 (routes only created, not accepted: no Gateway controller there); the observed values are in `docs/install-guide-test-log.md` section 3. With no Gateway, reach the services by `kubectl port-forward` and use `127.0.0.1` in place of `http://$GW` and no Host header.

| # | Check | Command | Expected |
|---|---|---|---|
| 1 | No legacy objects | `helm --kubeconfig $KUBECONFIG list -A \| grep -c legacy` | `0` |
| 2 | All Helm releases deployed | `helm --kubeconfig $KUBECONFIG list -A` | 18 StreamInsight releases `deployed`, plus `cnpg`, `keda`, `nats`, optional `csi-driver-nfs` |
| 3 | No unhealthy pods | `kubectl --kubeconfig=$KUBECONFIG get pods -A \| grep -E 'streaminsight\|keda\|cnpg' \| grep -v -E 'Running\|Completed'` | no output |
| 4 | Gateway programmed | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-staging get gateway streaminsight` | `PROGRAMMED True` |
| 5 | Routes accepted, none is `/` catch-all (RKE2 test: 16 HTTPRoutes created, 15 services plus `health-service-db`; acceptance not verified) | `kubectl --kubeconfig=$KUBECONFIG get httproute -A` | one route per service that has a route (web-ui, pq-service, media-batch, media-inspector, media-catalog, ts-analysis, alarm-service, scte35-service, metrics-service, source-registry, probe-gateway, notification-service, health-service, media-ingest, report-service); no route named `legacy-core` |
| 6 | UI | `si_curl -s -o /dev/null -w '%{http_code}\n' http://$GW/` | `200` |
| 7 | Application health (not `/healthz`) | `si_curl -s -o /dev/null -w '%{http_code}\n' http://$GW/api/health` | `200` |
| 8 | Status composition | `si_curl -s http://$GW/api/status \| jq '.streams \| length'` | number of enabled inputs (`0` on an empty install) |
| 9 | Route coverage | `si_curl -s -o /dev/null -w '%{http_code}\n' http://$GW/api/alarms/summary` and `/api/scte35/facets`, `/api/analyses`, `/api/files`, `/api/pq/files`, `/api/reports`, `/api/ingest`, `/api/notifications` | HTTP 200 for `/api/alarms/summary`, `/api/scte35/facets`, `/api/analyses`, `/api/files`, `/api/pq/files`, `/api/notifications`, `/api/metrics`, `/api/library`; `/api/reports` and `/api/ingest` answer a JSON 404 from the service (`{"error":"unknown report route"}`, `{"error":"not found"}`), while the Gateway controller's own 404 is plain text `404 page not found`. `GET /api/streams` has no list route (404 on probe-gateway and source-registry); the stream list is in `/api/status`. `/api/interfaces` returned an empty list `[]` in the RKE2 test (cause not investigated). Exact paths and codes for all 18 services not verified |
| 10 | PostgreSQL | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data get cluster.postgresql.cnpg.io si-pg` | `Cluster in healthy state` |
| 11 | Databases applied | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data get database.postgresql.cnpg.io` | 12 rows (pq, mediabatch, mediainspector, catalog, analysis, alarms, scte35, metrics, notify, health, ingest, report), `APPLIED true` (12 rows, all applied, in the RKE2 test) |
| 12 | Migrate hook Jobs | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get job` | `Complete` (kept per chart TTL). In the RKE2 test the hook Jobs were already cleaned up 14 minutes after the install and only `si-media-init` was left |
| 13 | KEDA ScaledJobs | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get scaledjob` | `READY True` |
| 14 | HPAs have metrics | `kubectl --kubeconfig=$KUBECONFIG get hpa -A` | targets filled, not `<unknown>` |
| 15 | NATS | `si_nats stream ls` and `si_nats kv ls` | section 5 |
| 16 | NATS node sampling | `si_nats kv status NODE_STATE` | one key per node (plus `<nodekey>.pods`), refreshed every 5 s |
| 17 | media volume | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get pvc` | `si-media`, `media-batch-data`, `media-inspector-cache`, `pq-service-results` Bound; `report-service-files` Bound in staging |
| 18 | Operator lease | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-staging get lease` | one holder for source-controller and one for notification-service |
| 19 | Source state (after importing an input) | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get livesources` | `ENGINE probe`, Running |
| 20 | Telemetry flows | `si_nats stream info TELEMETRY` | message count increases while a source is running |
| 21 | Probe image equals manifest | `helm --kubeconfig $KUBECONFIG get values source-controller -n streaminsight-staging -a \| grep probeImage` | `probeImage` ends with `TAG_probe_worker` |
| 22 | Releases at the manifest tags | `PROFILE=legacy-free deploy/si-release.sh status` | desired equals running for every row |
| 23 | No legacy traffic | `si_nats stream info EVENTS \| grep -i subjects` | subjects `si.v1.scte35.>`, `analysis.>`, `alarm.>`, `health.>` only (observed in the RKE2 test); no `si.v1.legacy` subject |

Smoke test of the full path: add one input, wait for the probe pod, open its thumbnail (`si_curl -s http://$GW/api/streams/<id>/thumbnail -o t.jpg`), run a 30 s capture (7.4), check the analysis and the Alarms and Health pages.

---

## 10. Upgrade and rollback

### 10.1 Services

```bash
PROFILE=legacy-free deploy/si-release.sh status
```

```bash
PROFILE=legacy-free deploy/si-release.sh --dry-run upgrade pq-service
```

```bash
PROFILE=legacy-free deploy/si-release.sh upgrade pq-service web-ui
```

`upgrade` runs `helm upgrade <rel> deploy/<chart> -n <ns> --reset-then-reuse-values --set image.repository=... --set image.tag=<manifest tag> [pull secret] --wait`. Without names it upgrades all 18. It does not run `db-init.sh` and does not re-apply `-f` site files (they were stored with the first install). Never use plain `--reuse-values` (a key added to a chart since the last release then renders empty; `archive/cycles-0-25:docs/deployment-guide.md` 0.2 B).

Order when releases depend on each other: platform first (CRDs with `kubectl apply --server-side`, NATS streams with `kubectl --kubeconfig=$KUBECONFIG apply -f deploy/platform/nats/streams.yaml` after deleting the finished bootstrap Job), then the data owner, then consumers. Migrations run as the pre-upgrade hook and are additive and idempotent (N-1 rule).

Rollback:

```bash
helm --kubeconfig $KUBECONFIG history <release> -n <namespace>
```

```bash
helm --kubeconfig $KUBECONFIG rollback <release> <revision> -n <namespace>
```

`helm rollback` also restores that revision's `route.enabled` and other values: check `helm get values <release> -n <namespace>` afterwards. Revision numbers from the lab (web-ui rolled back with `helm rollback web-ui <rev-1>`) are in `docs/release-1.0.md`.

### 10.2 Probes (bare pods owned by source-controller)

Probe pods are not Helm-managed. After upgrading `probe-worker` (the chart's shared objects) point the operator at the new probe image; `si-release.sh install` sets it, `si-release.sh upgrade` does not (D1):

```bash
helm --kubeconfig $KUBECONFIG upgrade source-controller deploy/source-controller -n streaminsight-staging --reset-then-reuse-values --set probeImage=$REG/probe-worker:<new tag> --wait
```

The operator then replaces every probe pod, make-before-break, 5 % at a time, in about 95 s on the lab cluster (`docs/release-1.0.md` release 1.7). Alternatively a `ProbeRollout` object named `default` in `streaminsight-ingest` overrides the image at run time and is paced; only that name is read:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest apply -f - <<'EOF'
apiVersion: streaminsight.io/v1alpha1
kind: ProbeRollout
metadata:
  name: default
spec:
  image: <acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker:<new tag>
EOF
```

Check progress: `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get proberollout`. Rollback of probes: set the previous image the same way. Stop the operator without losing pods: `--set replicaCount=0` on source-controller (pods keep running, nobody reconciles them). Do not apply CRD changes with Helm: `kubectl --kubeconfig=$KUBECONFIG apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml` (the registry's "reset counters" needs `status.restartHandledAt` in the CRD or it times out with 504).

### 10.3 Backup and restore

What holds state:

| State | Where | How to back up |
|---|---|---|
| PostgreSQL (12 databases) | `si-pg`, PVCs `si-pg-1`, `si-pg-1-wal` | optional logical dumps (below) or CNPG barman example |
| Role and app Secrets | `<role>-db-credentials` (data ns), `<service>-db` | Secret handling of your cluster; a restored cluster needs the same passwords or fresh `db-init.sh` runs |
| Input configuration | `LiveSource` CRs and passphrase Secrets (label `streaminsight.io/component=source-passphrase`) in `streaminsight-ingest` | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get livesources -o yaml` and the Secrets |
| Notification and ingest secrets | `si-notify-webhooks` (staging), `si-ingest-sources`, `si-upload-accounts` (ingest) | Secret handling |
| Media and caches | NFS: `si-media`, `media-batch-data`, `media-inspector-cache`, `pq-service-results`, `report-service-files` | storage-level backup of the export |
| NATS JetStream | PVC `nats-js-nats-0` | not backed up; streams are transient (2 h, 7 d); KV state is rebuilt by the running probes and services |

Logical dumps (optional, written and **not run**, UNVERIFIED): `INSTALL_PGDUMP_CRONJOBS=true` at platform install, or

```bash
sed -e 's|__RWX_STORAGE_CLASS__|nfs|' -e 's|__SIZE__|20Gi|' deploy/platform/cnpg/backup/pgdump-cronjobs.yaml.tmpl | kubectl --kubeconfig=$KUBECONFIG apply -f -
```

Two CronJobs (`pg-dump`, 02:15 ingest and 02:30 staging) dump with `pg_dump -Fc` into RWX PVC `pg-dumps`, 14 days retention. They cover ten databases: the `ingest` and `report` databases are not covered (D4). A dump on the same storage is not disaster recovery: copy the PVC off-site. Test run:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest create job --from=cronjob/pg-dump pg-dump-now
```

Restore one database into the empty one created by `db-init.sh`: `pg_restore -d "$URI" --clean --if-exists --no-owner /dumps/<db>-<stamp>.dump` from a pod that mounts `pg-dumps` and has the app Secret `uri` as `URI`. A PITR option with WAL archiving (barman-cloud plugin and cert-manager) is an example only: `deploy/platform/cnpg/backup/scheduledbackup.example.yaml`. No restore was rehearsed.

Restore NFS data from the storage backup, and make sure `si-media-init` has run (directory modes).

### 10.4 What not to do

- Do not `helm upgrade` without `--reset-then-reuse-values` (or `--reuse-values` at all).
- Do not lower `config.idBase` (ts-analysis, alarm-service, scte35-service) after go-live.
- Do not `kubectl apply` a probe pod or edit one by hand; edit the `LiveSource` through the API.
- Do not re-push an existing image tag (ECR is immutable); build a new tag.
- Do not apply upstream Gateway API CRDs over k3s's `traefik-crd`; do not attach a body-size middleware to the Gateway (uploads of 50 GiB).
- Do not add request-reply subjects (`si.v1.probe.cmd.>`) to a JetStream stream; it would answer them with a PubAck.
- Do not put PostgreSQL or SQLite on NFS; do not enable probe `ringBuffer: disk` on a small root disk.
- Do not create thousands of files in `captures/` on a slow shared export (a 2000-file metadata storm stalled every probe on the node; `deploy/README.md` 5.6).
- Do not delete `si-media` or other kept PVCs without a backup (they have `helm.sh/resource-policy: keep` and `reclaimPolicy: Delete`).
- Do not use `DELETE /api/database` (Admin > Maintenance > Clean database) casually: it is destructive and unauthenticated.
- Do not write the kubeconfig, AWS credentials or database passwords into files, values or chat.

---

## 11. Uninstall and clean up

There is no uninstall command in `si-release.sh` (D10). Reverse order, derived from `archive/cycles-0-25:docs/deployment-guide.md` 7.5 and adapted to the legacy-free profile; this sequence was run on the RKE2 test cluster with the additions marked below and returned the cluster to its baseline (empty diff of cluster-scoped objects, pods, workloads, Helm releases, node spec and labels, namespace labels). It was not run on k3s. Timing of that order: LiveSource delete to no probe pods 5 s, 18 `helm uninstall` 29 s, Database and Cluster delete 5 s, namespace delete 49 s. Take backups first (10.3).

1. Remove the sources while the operator still runs, so it deletes the probe pods:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest delete livesources --all
```

2. Wait for `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest get pods` to show no probe pods. Then uninstall the releases (routes are chart objects and go with them), one command per release, in this order: `report-service`, `media-ingest`, `health-service`, `node-agent`, `notification-service`, `source-controller`, `probe-worker`, `probe-gateway`, `source-registry`, `metrics-service`, `scte35-service`, `alarm-service`, `ts-analysis`, `media-catalog`, `media-inspector`, `media-batch`, `pq-service`, `web-ui`:

```bash
helm --kubeconfig $KUBECONFIG uninstall <release> -n <namespace>
```

3. Leftover jobs, pods and Secrets of the application:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest delete job,pod -l app.kubernetes.io/part-of=streaminsight
```

Kept on purpose by `helm uninstall`: Secret `si-notify-webhooks`, `si-ingest-sources`, `si-upload-accounts`; PVCs `media-batch-data`, `media-inspector-cache`, `pq-service-results`, `report-service-files` (`helm.sh/resource-policy: keep`); PVC `si-media` and Job `si-media-init` (not part of any release); optional `pg-dumps` PVCs. Deleting a PVC deletes its data when the class `reclaimPolicy` is `Delete` (both `nfs` and `local-path`).

Delete the PVCs (`si-media`, `media-batch-data`, `media-inspector-cache`, `pq-service-results`, `report-service-files`, `nats-js-nats-*`, `si-pg-*`) while the storage provisioner is still running, otherwise a dynamic PV stays behind. The charts create two ClusterRole and ClusterRoleBinding pairs (`source-controller-streaminsight-staging`, `streaminsight-ingest-health-service-nodes`); `helm uninstall` removed them (verified), no extra step.

4. Databases and PostgreSQL: delete the `Database` CRs (this drops nothing unless a CR has `databaseReclaimPolicy: delete`; check), the app Secrets (`<service>-db`, `<role>-db-credentials`), then the cluster:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-data delete cluster.postgresql.cnpg.io si-pg
```

5. NATS and platform operators:

```bash
helm --kubeconfig $KUBECONFIG uninstall nats -n streaminsight-data
```

```bash
helm --kubeconfig $KUBECONFIG uninstall keda -n keda
```

```bash
helm --kubeconfig $KUBECONFIG uninstall cnpg -n cnpg-system
```

The NATS PVCs (`nats-js-nats-0`, and `-1`, `-2` with 3 members) and all stream data remain until the PVCs are deleted. `helm uninstall cnpg` leaves 11 CRDs (`*.postgresql.cnpg.io`). Delete them after all Clusters are gone:

```bash
kubectl --kubeconfig=$KUBECONFIG delete crd $(kubectl --kubeconfig=$KUBECONFIG get crd -o name | grep postgresql.cnpg.io)
```

The namespaces `cnpg-system` and `keda` were created by `helm --create-namespace` and are not in `deploy/namespaces.yaml`, so step 10 does not remove them:

```bash
kubectl --kubeconfig=$KUBECONFIG delete ns cnpg-system keda
```

6. Cluster-scoped objects:

```bash
kubectl --kubeconfig=$KUBECONFIG delete validatingadmissionpolicybinding,validatingadmissionpolicy si-source-secrets-guard
```

```bash
kubectl --kubeconfig=$KUBECONFIG delete crd livesources.streaminsight.io proberollouts.streaminsight.io
```

```bash
kubectl --kubeconfig=$KUBECONFIG delete priorityclass si-probe
```

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-staging delete gateway streaminsight
```

7. k3s: `kubectl --kubeconfig=$KUBECONFIG delete -f deploy/platform/gateway/traefik-config.yaml` removes the Traefik overrides (k3s redeploys Traefik). The project left it in place when it cleaned the lab cluster, which is harmless.

8. Image build leftovers, and the AWS credential in the cluster:

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-build delete secret kaniko-aws
```

```bash
kubectl --kubeconfig=$KUBECONFIG -n streaminsight-build delete job --all
```

9. Optional objects if you created them: `ecr-pull` Secrets in staging and ingest, the rendered `ecr-refresh` manifest, `pg-dump` CronJobs and `pg-dumps` PVCs.

10. Namespaces last (deletes everything left in them):

```bash
kubectl --kubeconfig=$KUBECONFIG delete -f deploy/namespaces.yaml
```

What stays after a full clean-up: node sysctl (`/etc/sysctl.d/90-streaminsight.conf`), kubelet `max-pods`, node labels (remove with `kubectl label node <n> streaminsight.io/multicast- streaminsight.io/if-media-`), the hostPath directory `/var/lib/streaminsight` on probe nodes, PVs with `Retain`, NFS directories of released claims, the `nfs` StorageClass and the `csi-driver-nfs` release (and the changed CSIDriver), Gateway API CRDs and Traefik (not ours), Helm repo entries, and the ECR repositories and images (delete with `aws ecr delete-repository --force` only if wanted).

---

## 12. Troubleshooting

| Symptom | Cause | Command / fix |
|---|---|---|
| `curl http://<gateway ip>/` returns the controller's `404 page not found` while pods are healthy | The listener is bound to a hostname; the request had another Host (also why in-cluster calls to the Traefik Service URL returned 404 and broke `config.filesUrl`/`analyzeUrl` defaults, fixed in chart 0.3.4) | `curl -H "Host: $GW_HOST" http://<ip>/api/health` or DNS; `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-staging get gateway streaminsight -o yaml` |
| `/healthz` returns 404 through the Gateway | `/healthz` is a pod liveness path not routed by any chart | use `/api/health` |
| After an upload or capture, no analysis starts, or `capture` is empty in analyses | a service called the Gateway URL without the Host header (cycle 29/32 fix) | check `config.analyzeUrl` of media-catalog (`http://ts-analysis-api.streaminsight-ingest.svc.cluster.local/api/analyze`) and `config.filesUrl` of ts-analysis (`http://media-catalog-api.streaminsight-ingest.svc/api/files`) with `helm get values -a` |
| `ImagePullBackOff` with `no basic auth credentials` after about 12 h | ECR token in `ecr-pull` expired | `deploy/si-release.sh pull-secret`, or the refresh in 4.1 |
| `ImagePullBackOff` right after install | wrong `REG`, tag missing, no pull secret in that namespace | `kubectl --kubeconfig=$KUBECONFIG -n <ns> describe pod <pod>`; `aws ecr describe-images --repository-name streaminsight/<svc> --image-ids imageTag=<tag> --region us-east-1` |
| ECR refuses a push of an existing tag | repositories are IMMUTABLE | build a new `<semver>-<sha7>`; update the manifest |
| Kaniko log ends with `failed to create fsnotify watcher: too many open files` or `timed out` | node inotify limit; harmless | ignore; trust the Job status and `aws ecr describe-images` (the script already does) |
| Kaniko `failed to execute command: permission denied` | containerd AppArmor profile denies signals | `APPARMOR_UNCONFINED=true` (default) and namespace `streaminsight-build` (privileged) |
| Kaniko `lstat /workspace/baseline` fails | wrong context (the service directory instead of the output of `prepare-context.sh`) | run `services/<svc>/prepare-context.sh` and pass `build-context/<svc>` |
| Kaniko build: `BASE_IMAGE` pulled from the reference ECR fails | Dockerfile default points at the reference account | pass `--build-arg BASE_IMAGE=<your si-media-base>` |
| `helm upgrade` fails with a server-side-apply conflict on a ScaledJob | KEDA rewrites `requests.cpu` as a string; a bare number conflicts | write CPU as a quoted string (`"6"`), use `--reset-then-reuse-values`; rolling back to a pre-fix pq-service revision needs `--force-conflicts` |
| ScaledJob never starts a Job, or the Job Pending | KEDA not ready, or the node cannot fit the request (pq-worker 6 CPU / 6 Gi) | `kubectl --kubeconfig=$KUBECONFIG -n keda get pods`; `kubectl ... describe job <job>`; lower the request |
| A number such as `1000000` renders as `1e+06` and a migrate Job crashes | YAML number became a float | plain digits in values files (charts use `int64 \| quote`) |
| `helm install` fails in the migrate hook: Secret not found | `db-init.sh` not run, or its Secret name differs from `database.secretName` | run `deploy/<chart>/db-init.sh`; keep `APP_SECRET` equal to `database.secretName` |
| Cluster `si-pg` never Ready | managed-role password Secrets missing | `deploy/platform/cnpg/create-role-secrets.sh`; `kubectl ... describe cluster si-pg` |
| PostgreSQL pod stuck in `Init`: `applyFSGroup failed ... permission denied` | CSIDriver `fsGroupPolicy` is not `None` (NFS root squash) | `deploy/platform/storage/fix-nfs-csidriver.sh` |
| PostgreSQL crash loop: `could not signal for checkpoint: Permission denied`, `apparmor="DENIED"` in `dmesg` | containerd default AppArmor profile (k3s, Ubuntu 26.04) | keep `podSecurityContext.appArmorProfile: Unconfined` (`APPARMOR_UNCONFINED=true`); not storage |
| Non-root pods cannot write on NFS (`cache.mkdir`, `Permission denied`) | class lacks `mountPermissions: "0777"`, or `si-media-init` did not run before the pods started | fix the class; delete and re-apply the Job: `deploy/si-release.sh media-storage` (harmless to re-run) |
| PVC `Pending` | no default or wrong class, RWX provisioner missing | `kubectl --kubeconfig=$KUBECONFIG get sc` (one default); describe the PVC; CSI driver pods in `kube-system` |
| pod events mention fsGroup | with `fsGroupPolicy: None` the kubelet does not apply `fsGroup` on NFS; probe pods use `fsGroupChangePolicy: OnRootMismatch` so a large `si-media` is not walked at every start (`archive/cycles-0-25:docs/cycle12-implementation-notes.md` D8) | no action unless the pod stays in `Init` (then see the `applyFSGroup failed` row). I found no documented harmless fsGroup warning (section 13) |
| Warnings `would violate PodSecurity "restricted"` at install | staging has warn/audit `restricted`; warn only | ignore; enforcement is `baseline` |
| `LiveSource` never gets a pod, condition `NoMulticastNode` | no ready node with `streaminsight.io/multicast=true` and `streaminsight.io/if-media=<interface>` | `kubectl --kubeconfig=$KUBECONFIG -n streaminsight-ingest describe livesource <name>`; labels (3.2) |
| Probe pod Pending (any class) | `max-pods` too low (about 110), CPU, or `si-probe` preemption | `kubectl ... describe pod`; `allocatable.pods` |
| Packet drops on a probe | `net.core.rmem_max` below 134217728 | node sysctl (3.2) |
| After upgrading probe-worker the probes still run the old image | `si-release.sh upgrade` does not set `probeImage` (D1) | section 10.2 |
| Large upload hangs or is cut at 60 s | Gateway read/write timeout | `traefik-config.yaml` (k3s); other controllers: disable timeouts; no body-size middleware |
| media-catalog container OOM-killed on uploads over about 1 GiB | NFS dirty pages charged to the cgroup | fixed in 1.0.2 (fsync every 128 MiB); do not lower the 1Gi limit or the window |
| Probes, readiness probes and pods time out under heavy file creation | NFS metadata storm | do not create thousands of files in `captures/` |
| `remaining connection slots are reserved` | PostgreSQL `max_connections` 100 reached | `pg_stat_activity` grouped by `application_name`; scale down the offender |
| Notifications never arrive | global `enabled` false, no rule, alarm-service `publishRecorded` false, notifier not leader | `si_curl -s http://$GW/v1/notifications/status`; `helm get values alarm-service -n streaminsight-staging -a \| grep publishRecorded` |
| media-ingest crash-loops or the Gateway answers 502 for `/api/ingest` | `networkPolicy.apiServerCidrs` empty or `gatewayNamespace` wrong | edit `deploy/site/media-ingest.values.yaml` and upgrade |
| notification-service or health-service cannot reach the Kubernetes API | `apiServerCidrs` in the site file wrong | `kubectl --kubeconfig=$KUBECONFIG get endpoints kubernetes`; edit the site file |
| health-service reports no nodes | node-agent not running or KV `NODE_STATE` missing | `kubectl ... -n streaminsight-ingest get ds node-agent`; `si_nats kv ls` |
| `reset counters` on clean-database returns 504 | CRD without `status.restartHandledAt`, or an old source-controller | re-apply the CRD (10.2), use source-controller >= 1.2.0 |
| UI loads but an `/api/...` path returns the controller's 404 | the service's route is not enabled or not Accepted (there is no catch-all) | `kubectl --kubeconfig=$KUBECONFIG get httproute -A`; `kubectl ... describe httproute <name>`; `helm get values <rel> -a \| grep -A3 route` |
| `helm rollback` turned a route off | rollback restores the old revision's `route.enabled` | check `helm get values` after every rollback |
| Source-controller crash-loop on startup | unknown key in the operator ConfigMap (the operator stops on an unknown key) | `kubectl ... logs deploy/source-controller` |
| `si-media-init` fails with `chmod: .: Operation not permitted` | the export root is not owned by uid 65534 | the directory is already 0777; use a Job without `.` in `chmod` (the RKE2 test did) or fix ownership on the server (D21) |
| `helm install node-agent --wait` hangs; pod status `AppArmor`, event `Cannot enforce AppArmor: AppArmor is not enabled on the host` | the chart hardcodes `appArmorProfile: RuntimeDefault` and the host (RHEL, Rocky, Alma) has no AppArmor | section 3.2, D16 (no values override) |
| `install.sh` prints `helmchartconfig.helm.cattle.io/traefik created` on RKE2, or stops at `kubectl wait gatewayclass` | RKE2 has the k3s CRD; no GatewayClass | do not run `install.sh` there (section 5, D17) |
| Pods of some releases land on nodes you did not want | 12 of 18 charts have no `nodeSelector` value | section 2.3 (admission policy or taints), D19 |
| Three LoadBalancer Services appear, or `externalTrafficPolicy ... may only be set when type is NodePort or LoadBalancer` | media-ingest upload servers enabled by default with `serviceType: LoadBalancer`; `ClusterIP` renders `externalTrafficPolicy: Local` | disable the servers in the site file (3.6), D20 |
| Another team's pod is evicted when a probe is Pending | PriorityClass `si-probe` preempts lower priorities | `preemptionPolicy: Never` (3.3) |
| After a PostgreSQL primary pod delete, reads fail and `scte35-service-ingest` restarts for about 3 minutes | CloudNativePG waits for a smart shutdown (180 s) before promoting | wait; self-healed in the test (section 8) |

---

## 13. Untested items

Be explicit about what a reader may rely on. Two sources: the repository (this guide was written from it) and one test install on a multi-node cluster.

### 13.1 Verified (RKE2 test, 2026-11-26, `docs/install-guide-test-log.md`)

Test cluster: RKE2 v1.36.2+rke2r1, Rocky Linux 9.5, canal CNI, shared with other teams. Only two workers were used. Release 1.5, profile `legacy-free`, images from the private ECR. No image was built.

- An 18-release legacy-free install with `si-release.sh install`, images pulled from ECR on both workers, with PostgreSQL (2 instances), NATS (3 members, R3 streams) and KEDA installed by hand-run platform steps (not through `install.sh`). All 18 releases `deployed`, desired equal to running, expected Ready counts, 6 ScaledJobs `READY True`, 12 databases applied.
- Functional checks through the API (port-forward, no Gateway): time zone setting, two SRT caller inputs reaching phase Running in 9 s with probe pods on both workers, group capture of two inputs, automatic analysis, thumbnail, a tus upload through the API, deletes, and the checks of section 9 except the Gateway rows.
- RWX across nodes (pods with uid 65534 and 10001 on different nodes, ts-analysis worker Jobs reading files written by probes on the other node).
- Own-pod drills of section 8: probe pod, source-controller leader, notification-service leader, NATS leader pod, PostgreSQL primary pod.
- Clean removal in the order of section 11, proved by an empty diff against a baseline taken before the install.

The test needed fixtures that a real site replaces: a mutating admission policy for node pinning (and for the thumbnail-slot hostPath and the AppArmor field), a local-path provisioner and an NFS-ganesha provisioner. The numbers depend on 72-CPU nodes with free capacity.

### 13.2 Not verified

- **Gateway routing**: no GatewayClass or controller on the test cluster. HTTPRoutes were created and never `Accepted`; hostname binding, method matching, and 50 GiB upload timeouts through a controller were not tested. The UI was not opened in a browser (only a static fetch of `/` through a port-forward and the API).
- **Node settings**: `net.core.rmem_max` and kubelet `max-pods=250` (the test could not change nodes; `allocatable.pods` stayed 110).
- **Multicast and listener probes**: multicast probes, the `if-media` label, relocation of multicast probes, listener-host probes (SRT/RIST listeners, unicast UDP push). Only SRT callers are proven.
- **Storage**: a real NFS CSI driver (`INSTALL_NFS_CSI`, `fix-nfs-csidriver.sh`, `fsGroupPolicy: None`).
- **Node failure**: node drain, cordon, loss of a whole node (with two of three NATS members on one worker, losing it would lose NATS quorum), PostgreSQL failover after a node crash (only a pod delete, 185 s, was measured), and probe relocation.
- **Application features**: XLSX import, notification delivery and destinations (the `status` field of `/v1/notifications/status` was not captured), the SFTP/FTP/SMB upload servers, the upload details dialog and the UI generally, the `pg_dump` CronJobs and any restore, the ECR refresh CronJob, `source-controller` `vap.enabled`.
- **Scripts**: a real `deploy/platform/install.sh` run. On RKE2 only `--dry-run` was run, and it showed the wrong k3s detection (D17). A real `install.sh` run from scratch on a k3s node has not been done either. `si-release.sh upgrade` and rollback were not run on the test cluster. Kaniko builds of all 18 images from a clean clone on an empty cluster.
- **AppArmor**: `Unconfined` on a host that has AppArmor was not tested on the RKE2 cluster (AppArmor is off there).
- **Environment**: alternative Gateway controllers (HTTPRoute method matching), Helm 3, Kubernetes older than 1.30, CNIs other than k3s kube-router and canal, EKS-style storage and AppArmor off by default (EKS expected, unverified), a kubelet image credential provider on a new cluster, the barman-cloud example.
- **Not confirmed**: the minimum node size of the legacy-free install; the exact HTTP status of every route in section 9 row 9 (nine paths were checked); the cause of the empty `/api/interfaces` list; the label of probe pods; whether `kubectl ... get proberollout` prints the rollout columns on a clean install; the `docs/cycle30` API field `group_id` on stop against your build.
- **Documented, not run**: Notification request bodies (`archive/cycles-0-25:docs/deployment-guide.md` 6.1 notes: rule `priorities` format and re-POST token behaviour); one-shot `notifications.json` import on a clean install; the recommended edit path for the four tracked site files (`deploy/site/*.values.yaml`) in a repository clone.
- A documented "fsGroup warning" that is harmless: not found in the repository; the row in section 12 describes the known fsGroup behaviours only.

---

## 14. Defects found while writing

Merged list from writing this guide (D1 to D15) and from the RKE2 test (D16 to D23; the test log numbered them S1 to S8). The test log proposed patches for D16 to D21; none is applied. Severity: **blocks install** (an operator on the stated platform cannot finish the install without a workaround), **wrong default** (installs, but with a value or behaviour that is wrong for the site), **doc only** (documentation or message).

| # | Severity | Where | Defect | Effect |
|---|---|---|---|---|
| D1 | wrong default | `deploy/si-release.sh` (`each upgrade` branch) and `docs/release-1.0.md` release 1.7 | Only `install` sets `source-controller probeImage`. `upgrade` of `probe-worker` just prints a note, but release 1.7 says "si-release.sh does this from TAG_probe_worker". | After a probe-worker upgrade the operator keeps the old probe image; the operator must run the `helm upgrade source-controller ... --set probeImage=` of section 10.2. |
| D2 | wrong default | `deploy/platform/cnpg/cluster.yaml` and `create-role-secrets.sh` (`ROLES`); `db-init.sh` (test log S7) | Managed roles and Secrets cover ten roles; the legacy-free profile also needs `ingest` (media-ingest) and `report` (report-service). They are added by `db-init.sh` with `kubectl patch`. The test confirmed 10 Secrets after the platform step and 12 at the end. | Re-running `install.sh` after the services are installed re-applies `cluster.yaml` and may drop `ingest` and `report` from `spec.managed.roles` (client-side apply replaces the list; not exercised, verify). Fix proposed: list all 12 in both files. |
| D3 | wrong default | `deploy/release/release-1.5.env` and `deploy/site/media-ingest.values.yaml` | The upload-server images (`media-ingest-sftp`, `media-ingest-smb`, tag `1.0.0-7d187c7`) and their ECR repository are hard-coded in a site file, not in the manifest, and are not reached by `REG`. | A mirror or a pinned manifest silently misses them. `pull-secret` is applied to them only through `imagePullSecrets` of the chart. |
| D4 | wrong default | `deploy/platform/cnpg/backup/pgdump-cronjobs.yaml.tmpl` | Dumps ten databases ("the ten service databases"); omits `ingest` and `report`. | Backups of media-ingest and report-service data are missing. |
| D5 | doc only | `archive/cycles-0-25:docs/deployment-guide.md`, `archive/cycles-0-25:docs/quickstart-ecr.md`, `deploy/README.md`, `deploy/platform/install.sh` final message, `deploy/media-catalog/storage/si-media.yaml` comments | Still describe the strangler install (legacy-core, five bridges, release 1.4, routes enabled one at a time, "must finish before legacy-core"). The quickstart never mentions `PROFILE=legacy-free`. `install.sh` ends with "archive/cycles-0-25:docs/deployment-guide.md section 5.6 onward", which leads to legacy-core. `deploy/README.md` still says "Cycle 0 files are written (not yet applied)" and contains a nested ```` ```markdown ```` block with a duplicated section 5.11. | An operator following them installs the wrong profile. `docs/design/cycle16-legacy-retirement.md` section 4.2 already says they must be rewritten. |
| D6 | wrong default | `deploy/si-release.sh` (`APPARMOR_UNCONFINED`) | The variable only sets `probe-worker appArmorUnconfined`. Defaults stay `true` for pq-service, media-batch worker, media-inspector api and worker, ts-analysis worker and the operator's `config.apparmorUnconfined` (probe pods). `deploy/platform/install.sh` reads its own copy from `versions.env`. | On a cluster without the AppArmor denial, `APPARMOR_UNCONFINED=false` is not enough: those releases need `--set ...appArmorUnconfined=false` by hand (inferred from `values.yaml`, verify). The RKE2 test set `config.apparmorUnconfined=false` on source-controller by hand; the other releases ran with `Unconfined` on Rocky. |
| D7 | wrong default | `deploy/platform/site.env` | `GATEWAY_HOSTNAME` defaults to the reference name `streaminsight.example.org`. | If the operator forgets to set it, the Gateway listener is bound to a foreign hostname and every route answers only that name. |
| D8 | wrong default | charts `pq-service`, `media-batch`, `media-inspector`, `ts-analysis` (`legacy.claimName: legacy-core-data`); `ts-analysis`, `alarm-service`, `scte35-service`, `metrics-service`, `source-registry`, `probe-gateway` (`legacyUrl` defaults) | Chart defaults still reference legacy-core (planned change D16 of `docs/design/cycle16-legacy-retirement.md` not done). | A manual `helm install` without the flags of section 6.4 leaves pods Pending on a PVC that does not exist or points at a service that does not exist. The script supplies the flags. |
| D9 | doc only | `deploy/release/release-1.5.env` header and `docs/release-1.0.md` | The manifest named "release 1.5" holds the tags of releases 1.5 to 1.8 (web-ui 1.9.3, probe-gateway 1.4.1, media-catalog 1.5.0, probe-worker 1.4.0, ...). `docs/release-1.0.md` release 1.5 still lists probe-gateway 1.3.0, media-catalog 1.3.0. There is no `release-1.8.env`. | Digest lookups and rollback tags in the document do not match the manifest. |
| D10 | doc only | `docs/design/cycle16-legacy-retirement.md` ("`si-release.sh` uninstall") and `deploy/si-release.sh` | The document refers to an uninstall command; the script has none (`plan`, `pull-secret`, `media-storage`, `install`, `upgrade`, `status`). | The uninstall in section 11 is manual. It was run and checked on the RKE2 cluster. |
| D11 | doc only | `docs/design/cycle16-legacy-retirement.md` 3.2 step 4 | Says the registry writes passphrases to Secret `si-source-<id>`; code (`services/source-registry/src/source_registry/crmap.py`) names it `ls-<slug>-<hash>`, as `archive/cycles-0-25:docs/deployment-guide.md` says. | Documentation inconsistency. |
| D12 | doc only | `deploy/si-release.sh` `plan`/`--dry-run` | Printed commands contain `--kubeconfig <path>`; the script header says the kubeconfig is "never printed" (only the path is printed, not the contents). | Redact paths when sharing the output. |
| D13 | blocks install (non-k3s clusters without the Gateway API CRDs); wrong default (two default classes) | `deploy/platform/install.sh` | `NFS_DEFAULT_CLASS=true` marks the new class default but nothing removes the `local-path` default annotation (k3s re-applies it); `deploy/README.md` troubleshooting says "exactly one default". `install.sh --dry-run` still reads the cluster (CRD check). Gateway API CRDs and non-k3s controllers have no manifest in the repository. | Two default classes (cycle 16 cluster inspection noted the regression); install fails on non-k3s clusters until the operator installs the Gateway API CRDs. |
| D14 | wrong default | `deploy/platform/nats/streams.yaml`, `nats/values.yaml`, `cnpg/cluster.yaml` (test log S2c) | Replica counts are hard-coded (`--replicas 1`, `num_replicas 1`, `cluster.enabled: false`, `instances: 1`); `site.env` has no multi-node switch. | A multi-node install needs manual edits of platform files. The edits are now tested (section 2.3). Proposed: `PG_INSTANCES`, `NATS_REPLICAS` and `STREAM_REPLICAS` in `site.env`, which patch `cluster.yaml` (`spec.instances`, `spec.affinity`) and `streams.yaml`. |
| D15 | wrong default | `deploy/si-release.sh` and `deploy/site/*.values.yaml` | Site values (CIDRs, time zone, public host, FTP masquerade address, NIC disk path) are read from tracked repository files; no environment override exists. | Per-site edits end up as local modifications of tracked files. |
| D16 | blocks install (hosts without AppArmor: RHEL, Rocky, Alma) | `deploy/node-agent/templates/daemonset.yaml` line 62 (test log S1) | The chart hardcodes `appArmorProfile: { type: RuntimeDefault }`; the kubelet of a host without AppArmor rejects the pod. | `helm install node-agent --wait` hangs for the 5 minute timeout; no values override. Proposed: add `appArmorProfile: RuntimeDefault` to `values.yaml` and render `{{- with .Values.appArmorProfile }} appArmorProfile: { type: {{ . }} } {{- end }}` so that `""` omits it and `Unconfined` is accepted (not tested as a chart change). |
| D17 | blocks install (RKE2, or any cluster without a Gateway controller or with its own ingress) | `deploy/platform/install.sh` (test log S2a, S2b) | (a) k3s is detected by the CRD `helmchartconfigs.helm.cattle.io`, which RKE2 also ships, so the script applies the Traefik `HelmChartConfig`. (b) There is no switch to skip the Gateway: the Gateway CRD check, Traefik config, Gateway object and `kubectl wait gatewayclass` always run (read from the script; the real script was not run). | On RKE2 a real run creates a HelmChartConfig for a Traefik that does not exist and fails at `rollout status deploy/traefik`, or reconfigures a real `rke2-traefik` of the cluster owner. With no GatewayClass it stops after 300 s before CNPG, NATS and KEDA. Workaround: run the steps by hand (section 5). Proposed: detect k3s with `kubectl -n kube-system get deploy traefik -o name`, or add `SKIP_TRAEFIK_CONFIG` and `INSTALL_GATEWAY` (default `true`). |
| D18 | wrong default (secret handling) | `deploy/si-release.sh` `pull-secret` (test log S3) | The ECR token is passed with `--docker-password=` on the `kubectl` command line, and the script needs AWS credentials on the machine that runs it. | The token is visible in `ps` on that host during the call. Workaround: create the secret from stdin (section 4.1). Proposed: build the dockerconfigjson with `python3` and pipe it to `kubectl create secret ... --from-file=.dockerconfigjson=/dev/stdin --dry-run=client -o yaml \| kubectl apply -f -`. |
| D19 | wrong default | charts without scheduling values: web-ui, pq-service, media-batch, media-inspector, media-catalog, ts-analysis, alarm-service, scte35-service, metrics-service, source-registry, probe-gateway, media-ingest; `deploy/probe-worker` `settings` and `pod-template.yaml`, source-controller (test log S4, S8) | These 12 charts have no `nodeSelector`, `tolerations` or `affinity` value, and neither have the probe pods and KEDA jobs. The probe pod template mounts hostPath `/var/lib/streaminsight/thumbnail-slots`, which is not a value (`nodePrep.hostDir` changes only the DaemonSet). | Pinning to a subset of nodes needs an admission policy or taints (section 2.3). Proposed: add `nodeSelector: {}`, `tolerations: []`, `affinity: {}` to the 12 charts and render them in every pod template (Deployments, CronJobs, ScaledJob job templates); add `config.probeNodeSelector`, `config.probeTolerations` and `config.slotsHostPath` (default `/var/lib/streaminsight/thumbnail-slots`) to source-controller. |
| D20 | wrong default; blocks install when `serviceType: ClusterIP` is set | `deploy/media-ingest/templates/upload-servers.yaml` line 118 and `deploy/site/media-ingest.values.yaml` (test log S5) | The three upload servers are enabled by default with `serviceType: LoadBalancer`, and the template always emits `externalTrafficPolicy: Local`, which a ClusterIP Service rejects (`helm template --set uploadServers.serviceType=ClusterIP --set uploadServers.ftp.enabled=true` renders it). | Three LoadBalancer Services with 20 passive-FTP ports are created at install time; on a cluster with a load-balancer controller they request real addresses. Workaround: disable the three servers (section 3.6). Proposed: emit `externalTrafficPolicy: Local` only for `LoadBalancer` and `NodePort`, and ship the three servers disabled. |
| D21 | blocks install (RWX export root not owned by uid 65534) | `deploy/media-catalog/storage/si-media.yaml` (test log S6) | The Job runs `chmod 0777 . captures ...`, which fails with `Operation not permitted` when the export root is not owned by uid 65534. | `si-media-init` fails and the services cannot write. Workaround: a Job copy without `.` in the `chmod` (the directory was already 0777 in the test). Proposed: `chmod 0777 . 2>/dev/null \|\| true; chmod 0777 captures ...`. |
| D22 | doc only (unverified) | `deploy/probe-worker` DaemonSet (test log S8, second part) | The hostPath `/var/lib/streaminsight` is created by the kubelet as `DirectoryOrCreate`; nothing checks that the node's SELinux context allows it. | Rocky had SELinux enforcing in the test and no denial was observed. Other hosts: verify. |
| D23 | wrong default | `deploy/platform/priorityclasses.yaml` (test log guide fix 9) | `si-probe` has value 100000 and `preemptionPolicy: PreemptLowerPriority`. | On a shared cluster a Pending probe can evict other teams' pods at priority 0. Use `preemptionPolicy: Never` (section 3.3). |
