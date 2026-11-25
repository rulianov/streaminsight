# StreamInsight: deployment guide for any Kubernetes cluster

Audience: an operator who has never seen this project. Goal: install the StreamInsight microservices
(the migration of the Python `streamscope` monolith) on a Kubernetes cluster, verify each step, turn traffic
on service by service, and know how to upgrade, back up, roll back and tear down.

Conventions used in this guide:

- Every command was checked against the files in this repository (chart names, values keys, script names) or
  against the live k3s cluster with read-only calls. Where the repository does not say, or a step was never run
  on a clean cluster, the text says **UNVERIFIED**.
- "k3s-specific" marks things that only apply to the reference cluster (single node `tsanalyzer`, k3s
  v1.36.5, Ubuntu 26.04). Everything else is generic.
- The expected outputs shown are from the reference cluster on 2026-11-14 (counts and names will match on a clean
  install unless noted).
- This guide never contains credentials. Database passwords and webhook tokens are created by scripts or by the
  application and are never printed. Do not paste them into values files.

Status of the project this guide describes (2026-11-15): cycles 0 to 15 of `docs/migration-plan.md` are deployed
on the reference cluster, cycle 16 (legacy retirement and production cutover) has not been done. The monolith copy
`legacy-core` is therefore still part of the system and is installed by this guide (section 5.7). The exact set of
released components (chart, app version, image tag, digest) is in `docs/release-1.0.md`; the image tags used below are
the ones of that release.

---

## 0. Site values and warnings (read first)

### 0.1 Site values: every place to change for another cluster

Nothing in this repository needs editing if you accept the reference values, but those values describe one k3s lab. There are two
substitution points, so you never edit templates:

- **`deploy/platform/site.env`** is read by `deploy/platform/install.sh`; override any variable from the environment.
- **`deploy/site/*.values.yaml`** are Helm values files (`-f`) for the three charts that carry site numbers; `deploy/site/README.md`
  repeats this table.

| # | What | Reference value | Where it is set | How to change |
|---|---|---|---|---|
| 1 | **Gateway hostname** | `streaminsight.example.org` | `deploy/platform/gateway/gateway.yaml` listener `hostname` | `GATEWAY_HOSTNAME` in `site.env`. **Required in practice**: the legacy-core HTTPRoute is `PathPrefix /` (catch-all). A listener without hostname lets it answer every other host on the same ingress IP. Clients must use this name (DNS, `/etc/hosts`, or `curl -H 'Host: ...'`); plain `http://<ip>/` returns 404 from the controller |
| 2 | GatewayClass | `traefik` | `gateway.yaml` `gatewayClassName` | `GATEWAY_CLASS` |
| 3 | Listener port / controller entrypoint | `8000` (Traefik `web` entrypoint container port; Service port 80) | `gateway.yaml`, `gateway/traefik-config.yaml` (k3s `HelmChartConfig`) | `GATEWAY_PORT` must equal the HTTP entrypoint port of your controller. Other controllers: configure body size unlimited and read/write timeouts off yourself |
| 4 | Fast RWO StorageClass (PostgreSQL, NATS, legacy-core SQLite) | `local-path` | `cnpg/cluster.yaml` `storage` and `walStorage`, `nats/values.yaml`, legacy-core `persistence.storageClassName` | `FAST_STORAGE_CLASS` (install.sh patches cluster.yaml and NATS); legacy-core `--set persistence.storageClassName=<class>` |
| 5 | RWX StorageClass | `nfs` | pq-service `results.storageClassName`, media-batch and media-inspector `data.storageClassName`, `deploy/media-catalog/storage/si-media.yaml` | `RWX_STORAGE_CLASS`, `--set <key>=<class>` per chart, si-media in 5.6 (section 2.3) |
| 6 | NFS server and export | `192.0.2.38`, `/tsanalyzer` | rendered into `deploy/platform/storage/nfs-storageclass.yaml.tmpl` | `NFS_SERVER`, `NFS_SHARE` with `INSTALL_NFS_STORAGECLASS=true`, or use another RWX class |
| 7 | API server and node addresses | `192.0.2.105/32` | `networkPolicy.apiServerCidrs` (notification-service, health-service), `networkPolicy.nodeCidrs` (health-service) | `deploy/site/notification-service.values.yaml`, `deploy/site/health-service.values.yaml` |
| 8 | Pod and service CIDR | `10.42.0.0/16`, `10.43.0.0/16` | `networkPolicy.exceptCidrs` (notification-service) | `deploy/site/notification-service.values.yaml` (`kubectl cluster-info dump` shows `--cluster-cidr` and `--service-cluster-ip-range`; or your CNI docs) |
| 9 | Gateway controller namespace | `kube-system` | `networkPolicy.gatewayNamespace` (health-service) | `deploy/site/health-service.values.yaml` |
| 10 | Time zone | `America/New_York` | `config.serverTimezone` (notification-service, health-service); legacy-core prints in the node's zone | the same two `*.values.yaml`; runtime selectable afterwards (6.2) |
| 11 | Node disk directory shown in `/api/health` | `/var/lib/rancher/k3s/storage` (label `Database`) | `nodeDisks` (node-agent) | `deploy/site/node-agent.values.yaml`; managed clusters `nodeDisks: []` |
| 12 | Image registry, account, region | `123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service>` | `image.repository` and `image.tag` of every chart; `BASE_IMAGE` build arg of 17 Dockerfiles; `deploy/kaniko/*` | section 4 |
| 13 | Registry credentials | none in any file | `imagePullSecrets` (default `[]`) of every chart | section 4.3 |
| 14 | AppArmor `Unconfined` workaround | on (k3s, Ubuntu 26.04) | `APPARMOR_UNCONFINED` in `versions.env`; chart values `appArmorUnconfined` | sections 0.2 (A) and 2.6 |
| 15 | Node labels, sysctl, max-pods | see 2.4 | the nodes | 2.4 |
| 16 | Role passwords | generated, never in git | Secrets `<role>-db-credentials`, `<service>-db` | `deploy/platform/cnpg/create-role-secrets.sh`, `db-init.sh` (5.5, 5.8) |
| 17 | Backup target (optional) | none | `deploy/platform/cnpg/backup/` | 7.4 |

Reading the hostname into the commands below: set `GW_HOST` to the value of row 1 and use the helper

```bash
export GW_HOST=streaminsight.example.org     # = GATEWAY_HOSTNAME
GW=$(kubectl -n streaminsight-staging get gateway streaminsight -o jsonpath='{.status.addresses[0].value}')
si_curl() { curl -H "Host: $GW_HOST" "$@"; }             # when GW_HOST does not resolve in DNS; otherwise use http://$GW_HOST/ directly
```

### 0.2 Warnings

**A. AppArmor on Ubuntu 26.04 / kernel 7.0 / AppArmor 5 with containerd 2.3.x.** On such nodes every container carries the
label `cri-containerd.apparmor.d//&unconfined` and containerd's default profile does not allow signals or ptrace between processes of
the same container, because the peer label has the `//&unconfined` suffix the profile does not name. This breaks software that signals
its own children: PostgreSQL (`SIGINT`, `SIGUSR1`, `SIGQUIT`, `SIGKILL` during shutdown, checkpoints and crash recovery), Kaniko,
receiver restarts, PQ cancel. The reference node logs **877 such denials per 12 hours** (`dmesg | grep 'apparmor="DENIED"'`); its
PostgreSQL and NATS have not failed, but a CloudNativePG **failover or crash recovery could**. Check your nodes before you rely on them:
`dmesg | grep -c 'apparmor="DENIED" operation="signal"'`. Options, in order of preference (none was tested for the whole stack):

1. **Upgrade** runc, containerd or k3s to a release whose default profile covers the stacked label (check the release notes), then set
   the `Unconfined` switches (section 2.6) to false again.
2. **A custom profile** (UNVERIFIED): copy containerd's default profile, rename it, add the two rules below, load it on every node with
   `apparmor_parser -r`, and reference it with `appArmorProfile: {type: Localhost, localhostProfile: <name>}`. The charts only know the
   `Unconfined` switch, so this needs chart or `podSecurityContext` changes.
   ```
   signal (send, receive) peer=cri-containerd.apparmor.d//&unconfined,
   ptrace (read, trace, readby, tracedby) peer=cri-containerd.apparmor.d//&unconfined,
   ```
3. **Disable the default profile** for the container runtime (containerd CRI setting `disable_apparmor`, k3s `containerd` config
   template): affects every pod on the node (UNVERIFIED for containerd 2.3).
4. **What this repository does today:** `appArmorProfile: Unconfined` on the pods that need it (PostgreSQL via `cnpg/cluster.yaml`,
   `APPARMOR_UNCONFINED=true`; the charts' `appArmorUnconfined` values; Kaniko). It needs the privileged Pod Security level (2.6).
   Pods without the switch (NATS, legacy-core, the API deployments) run with the default profile and are only safe while they never
   signal their own children.

**B. Helm upgrades: `--reuse-values` versus `--reset-then-reuse-values`.** `helm upgrade --reuse-values` keeps the values of the last
release and ignores the chart's new defaults: a key added to `values.yaml` since then renders as empty. It only works for
`alarm-service` and `metrics-service` 0.2.3 because those charts carry template defaults for the new pool, backlog and in-flight keys
(an earlier chart crash-looped on an empty `AL_DB_POOL_MAX`). **Use `--reset-then-reuse-values`** (Helm 3.14 or newer) for every upgrade in
this guide: it takes the new chart defaults and then re-applies the values you set before.

**C. The standalone alarm-service HTTPRoute.** On the reference cluster the `alarm-service` HTTPRoute exists **outside** the Helm release
(it was created and is kept by hand, while the release values say `route.enabled: false`, see 8.1). Never let Helm adopt it and never
let Helm roll it back: `helm upgrade alarm-service --set route.enabled=true` fails on the existing object or takes it over, and
`helm rollback alarm-service` to a revision with `route.enabled=false` **deletes the route** (the path silently returns to legacy-core).
Check `kubectl get httproute -A` before and after any alarm-service upgrade. On a clean cluster this does not arise: enable the route
through the chart (5.13), and keep the same discipline for every release whose route you ever create by hand.

**D. A readable kubeconfig for your terminal and CI.** `kubectl`, `helm` and the scripts of this repository need a kubeconfig file the
current user can read. k3s writes `/etc/rancher/k3s/k3s.yaml` as root-only (mode 0600), with `server: https://127.0.0.1:6443`. Copy it to a
file your user owns (mode 0600), replace the server address by the API server address reachable from your workstation or runner, and
`export KUBECONFIG=<that file>`; or start k3s with `--write-kubeconfig-mode 644` on a node nobody else logs in to. A CI runner needs
the same file as a masked secret, and the API server address must be in the certificate SANs (`tls-san` in `/etc/rancher/k3s/config.yaml`).
`install.sh` fails at its first line without `KUBECONFIG`. Never print the file.

---

## 1. What the system is

### 1.1 Services

All images are Python services built on a shared media base image (`si-media-base`: FFmpeg 9.0.2 with libvmaf,
SRT 1.5.4, librist, ccextractor, tesseract), except `web-ui` (unprivileged nginx).

| Service (Helm release) | Namespace | Purpose | Chart path |
|---|---|---|---|
| web-ui | streaminsight-staging | Static single-page UI (monolith `static/*`, byte-identical) | `deploy/web-ui` |
| legacy-core | streaminsight-ingest | The unmodified monolith (baseline commit `1eab3b9`, v0.14.0). Still authoritative for input configuration, alarms, metrics and recordings until cycle 16. Single replica, hostNetwork, SQLite | `deploy/legacy-core` |
| pq-service | streaminsight-ingest | Picture-quality comparisons (VMAF/PSNR/SSIM): `pq-api` plus KEDA ScaledJob `pq-worker`. Paths `/api/pq/*` | `deploy/pq-service` |
| media-batch | streaminsight-ingest | Alignment, caption extraction, audio levels: `media-batch-api` plus ScaledJobs `media-batch-worker`, `media-batch-audio` | `deploy/media-batch` |
| media-inspector | streaminsight-ingest | Video Inspector (info, frame index, frames, metrics, MP4 proxies): API with frame affinity plus ScaledJob `media-inspector-proxy` | `deploy/media-inspector` |
| media-catalog | streaminsight-ingest | File library, uploads (single request and tus 1.0.0), downloads, capture metadata, deletes | `deploy/media-catalog` |
| ts-analysis | streaminsight-ingest | Transport-stream file analysis, PSI export, `DELETE /api/database` interim facade: `ts-analysis-api` plus ScaledJob `ts-analysis-worker` | `deploy/ts-analysis` |
| legacy-bridge (5 releases: `legacy-bridge`, `-scte35`, `-metrics`, `-events`, `-status`) | streaminsight-ingest | Read-only tail of legacy-core's SQLite (and its `/api/status`) published to NATS so consumers can be extracted before the producer | `deploy/legacy-bridge` |
| alarm-service | streaminsight-staging | Alarm store and queries (`/api/alarms*`, additive `/v1/alarms`) | `deploy/alarm-service` |
| scte35-service | streaminsight-staging | SCTE-35 event store and queries (`/api/scte35*`, `/v1/scte35`) | `deploy/scte35-service` |
| metrics-service | streaminsight-staging | Telemetry writer, 1 s raw and 1 min rollups, series queries (`/api/metrics`, history paths) | `deploy/metrics-service` |
| notification-service | streaminsight-staging | Teams, Slack, Telegram notifications; leader-elected (Lease), 2 replicas | `deploy/notification-service` |
| source-registry | streaminsight-staging (API), streaminsight-ingest (follower) | Input configuration API; owns the `LiveSource` custom resources | `deploy/source-registry` |
| probe-gateway | streaminsight-staging | HTTP to NATS request-reply gateway for per-source commands (thumbnail, capture, record, trigger, pidstats) | `deploy/probe-gateway` |
| probe-worker (shared objects) | streaminsight-ingest | ServiceAccount, settings ConfigMap, DaemonSet `probe-worker-node` (slot directory and image pre-pull). Probe pods themselves are not in this chart | `deploy/probe-worker` |
| source-controller | streaminsight-staging | The operator: one probe pod per `LiveSource`, sizing, rollouts, listener ports. 2 replicas, one leader | `deploy/source-controller` |
| node-agent | streaminsight-ingest | DaemonSet (hostNetwork): samples node CPU, memory, NICs, UDP counters, per-pod cgroups into NATS KV | `deploy/node-agent` |
| health-service | streaminsight-ingest | `/api/health`, `/api/interfaces`, `/api/status` composition, health events, clean-database fan-out | `deploy/health-service` |

Not part of the application: `deploy/si-loadgen` (cycle 14 benchmark tool), `deploy/kaniko` (image build helper),
`deploy/platform` (platform manifests, section 5.2 to 5.4).

### 1.2 Release manifest

The released set (Helm release name, namespace, chart version, app version, image tag, digest where recorded) is `docs/release-1.0.md`.
Two things in it matter when you install: the **five `legacy-bridge` releases use four different image tags and four chart versions** (5.10
lists release, chart, tag and mode), and a few chart `appVersion` labels differ from the image tag semver (`media-batch`, `media-inspector`;
reported as open mismatches M1 and M2, not resolved). `si-loadgen` is the benchmark tool and is not part of the release.

### 1.3 Architecture in one paragraph

Clients reach a single Gateway API `Gateway` (`streaminsight` in `streaminsight-staging`). `HTTPRoute`s in the
namespace of each backend split the URL space: legacy-core owns `PathPrefix /` and every extracted service
claims more specific paths, so turning a route on or off moves a path between the monolith and the new service
(the "strangler fig", section 5.13). **NATS JetStream** (one server, namespace `streaminsight-data`) carries
streams `TELEMETRY` (2 h, 2 GiB) and `EVENTS` (7 d, 768 MiB), the key-value buckets `SOURCE_STATE` (live state
of each source), `SOURCE_STATE_SHADOW`, `SI_LEGACY_BRIDGE` (bridge cursors) and `NODE_STATE` (node samples),
and request-reply subjects `si.v1.probe.cmd.<source>.<verb>`. **CloudNativePG** runs one PostgreSQL 17 cluster
(`si-pg`) with one database and one role per service (`pq`, `mediabatch`, `mediainspector`, `catalog`,
`analysis`, `alarms`, `scte35`, `metrics`, `notify`, `health`). **KEDA** scales the batch workers (ScaledJobs
that start one Kubernetes Job per queued item). The **source-controller operator** watches `LiveSource` custom
resources (written by source-registry, which mirrors legacy-core's `config.json` today) and creates exactly one
probe pod per source in `streaminsight-ingest`: multicast inputs run with hostNetwork on nodes labelled
`streaminsight.io/multicast=true`, SRT/RIST callers run on the pod network. The probes publish telemetry,
alarms and SCTE-35 events to NATS; the bridges publish the same kinds of data from legacy-core's SQLite until
the probes become authoritative. There is no authentication anywhere: expose the gateway only on a management
network.

---

## 2. Prerequisites

### 2.1 Versions used on the reference cluster

| Component | Version used | Where it comes from | Generic requirement |
|---|---|---|---|
| Kubernetes | v1.36.5+k3s1 (`kubectl get nodes`) | cluster | 1.30 or newer (ValidatingAdmissionPolicy GA; `si-source-secrets-guard`). Older: UNVERIFIED |
| Helm client | v4.3.1 (`helm version --short`) | workstation | The READMEs describe Helm 4 server-side-apply behaviour (see 5.0). Helm 3.14+ (needed for `--reset-then-reuse-values`): UNVERIFIED |
| kubectl client | v1.37.2 | workstation | within one minor of the server |
| Gateway API CRDs | v1.6.1, channel `standard` (annotation `gateway.networking.k8s.io/bundle-version` on the CRD) | k3s `traefik-crd` Helm release | any bundle with `Gateway`, `GatewayClass`, `HTTPRoute`; HTTPRoute **method matching** must be supported by the controller |
| Gateway controller | Traefik 3.7.13 image (chart `traefik-40.1.5`), GatewayClass `traefik` (controller `traefik.io/gateway-controller`) | k3s bundled | Any conformant controller with method matching. `deploy/README.md` says Traefik 3.7.10+ is needed for method matching; no other controller was tested (UNVERIFIED) |
| KEDA | chart `keda-2.21.0` (app 2.21.0) | `deploy/platform/versions.env` | 2.21.x tested |
| CloudNativePG | chart `cloudnative-pg-0.29.1`, operator 1.30.1 | `deploy/platform/versions.env` | 1.30.x tested |
| PostgreSQL image | `ghcr.io/cloudnative-pg/postgresql:17.7-standard-trixie` | `versions.env` | |
| NATS | chart `nats-2.15.2`, server 2.15.2 (`nats:2.15.2-alpine`), nats-box 0.20.0 | `versions.env`, `deploy/platform/nats` | |
| NFS CSI driver | chart `csi-driver-nfs-4.13.6` in `kube-system` | live cluster | any RWX provisioner (section 2.3) |
| Kaniko (image builds) | `ghcr.io/osscontainertools/kaniko@sha256:0c0b6c02991b...` (v1.29.0) | `deploy/kaniko/kaniko.env` | only if you build in-cluster (section 4.4) |
| cert-manager | v1.21.3 is installed on the reference cluster | live cluster | **Not used by StreamInsight** (no reference in `deploy/`). Not required |
| metrics-server | `rancher/mirrored-metrics-server:v0.9.0` | k3s bundled | needed by the HPAs of the API deployments |

Workstation tools: `kubectl`, `helm`, `git` (the repository history must contain commit `1eab3b9`, the monolith
baseline; the image build scripts use `git archive`), `bash`, `curl`, `jq`, `openssl` (used by the `db-init.sh`
scripts). For image mirroring: `skopeo` or `crane`, plus `aws` CLI v2 if the source is the private ECR.

### 2.2 Cluster components that must exist before section 5

1. **A Gateway controller and Gateway API CRDs** (reference: Traefik on k3s). The controller must serve a
   `GatewayClass` and accept `HTTPRoute`s with `method:` matches.
2. **KEDA**, **CloudNativePG operator** (installed by section 5.3, listed here because they are cluster-wide).
3. **Metrics API** (metrics-server) for the `HorizontalPodAutoscaler`s.
4. **A default StorageClass and a ReadWriteMany StorageClass** (section 2.3).
5. A way for nodes to pull the images (section 4).

### 2.3 Storage

| Need | Used here | Details |
|---|---|---|
| ReadWriteMany class | `nfs` (provisioner `nfs.csi.k8s.io`, server `192.0.2.38`, share `/tsanalyzer`, `mountOptions: [nfsvers=4.1]`, `parameters.mountPermissions: "0777"`, `reclaimPolicy: Delete`, `volumeBindingMode: Immediate`), also the **only default** class | Holds `si-media` (500Gi), `media-batch-data` (20Gi), `media-inspector-cache` (40Gi), `pq-service-results` (10Gi). Charts default `storageClassName: nfs`; the `si-media` PVC in `deploy/media-catalog/storage/si-media.yaml` hard-codes `storageClassName: nfs` |
| NFS permissions | CSIDriver `nfs.csi.k8s.io` must have `spec.fsGroupPolicy: None` (immutable field; delete and re-create the CSIDriver keeping its Helm labels/annotations, see `deploy/platform/README-storage.md`). The export must root-squash to uid 65534 and the class must set `mountPermissions: "0777"` | Without it non-root pods cannot write and PostgreSQL stays in `Init` |
| Fast local RWO class | `local-path` (Rancher local-path-provisioner, not default) | PostgreSQL data 8Gi + WAL 2Gi, NATS JetStream 4Gi, legacy-core SQLite PVC `legacy-core-data` 20Gi. Measured fsync p99: NFS 67-75 ms, local-path 0.4 ms. Rule from cycle 0: **SQLite and fsync-heavy workloads must not use NFS** (`/api/health` took about 5 s with SQLite WAL on NFS) |

Requirements that are not obvious:

- `legacy-core-data` is RWO on node-local storage and is mounted **read-only by legacy-core's SQLite readers on
  the same node**: the five `legacy-bridge*` releases (all but `legacy-bridge-status`) and the
  `source-registry-follower`. They share one kernel with legacy-core (SQLite WAL needs shared `-shm`). On a
  multi-node cluster or network block storage these pods need to be scheduled on the legacy-core node. The charts
  have no `affinity` value (verified with grep), so this only works on node-local PVs whose node affinity pins the
  pods. **Gap:** a second node or EBS-style storage is UNVERIFIED.
- No quota is enforced by local-path; the sizes are budgets only. Keep about 22 GB of root-disk headroom for
  up to about 100 sources (`docs/migration-plan.md` section 6.4). Never enable probe `ringBuffer: disk` on such a node.
- **Manifests in the repository.** `deploy/platform/storage/nfs-storageclass.yaml.tmpl` is the `nfs` class as a template
  (`__NFS_SERVER__`, `__NFS_SHARE__`, `__NAME__`, `__DEFAULT__`); `deploy/platform/storage/fix-nfs-csidriver.sh` sets the CSIDriver
  `fsGroupPolicy: None` (the field is immutable: the script deletes and re-creates the object with its Helm labels and annotations).
  `install.sh` does both when you set, in `deploy/platform/site.env` or the environment:

  ```bash
  INSTALL_NFS_CSI=true INSTALL_NFS_STORAGECLASS=true NFS_SERVER=<ip> NFS_SHARE=/exported/path RWX_STORAGE_CLASS=nfs \
    KUBECONFIG=<path> deploy/platform/install.sh
  ```
  By hand, with the same values:
  ```bash
  helm repo add csi-driver-nfs https://raw.githubusercontent.com/kubernetes-csi/csi-driver-nfs/master/charts
  helm upgrade --install csi-driver-nfs csi-driver-nfs/csi-driver-nfs --version 4.13.6 -n kube-system --wait
  deploy/platform/storage/fix-nfs-csidriver.sh
  sed -e 's|__NAME__|nfs|' -e 's|__NFS_SERVER__|<ip>|' -e 's|__NFS_SHARE__|/exported/path|' -e 's|__DEFAULT__|"true"|' \
      deploy/platform/storage/nfs-storageclass.yaml.tmpl | kubectl apply -f -
  ```
  The server address and the export path are **site-specific** (reference: `192.0.2.38`, `/tsanalyzer`). The installation of the csi-driver-nfs
  chart from `raw.githubusercontent.com` and whether the chart can set `fsGroupPolicy` through its values were not verified here.
- **Any other RWX class works instead of NFS** (EFS, Azure Files, CephFS, Longhorn RWX, ...). Skip the NFS steps, give your class name to
  the four consumers and keep exactly one default class:

  | Consumer | Expects RWX class | Setting (default `nfs`) |
  |---|---|---|
  | `pq-service` | `pq-service-results` PVC | `--set results.storageClassName=<class>` |
  | `media-batch` | `media-batch-data` PVC | `--set data.storageClassName=<class>` |
  | `media-inspector` | `media-inspector-cache` PVC | `--set data.storageClassName=<class>` |
  | `si-media` PVC (used by media-catalog, legacy-core, the readers) | `deploy/media-catalog/storage/si-media.yaml` | 5.6 |
  | optional pg_dump PVC | `deploy/platform/cnpg/backup/pgdump-cronjobs.yaml.tmpl` | `RWX_STORAGE_CLASS` (7.4) |

  The class must let uid 65534 (root-squashed NFS, the `si-media-init` Job) and the non-root service users write (NFS: `mountPermissions: "0777"`).
  SQLite and PostgreSQL never go on it.

### 2.4 Node settings

Apply to every node that runs probes (and, for the sysctl, every node that runs legacy-core).

| # | Setting | Value | Why | Check |
|---|---|---|---|---|
| 1 | `net.core.rmem_max` | `134217728` persisted (`/etc/sysctl.d/90-streaminsight.conf`) | probes ask for 128 MiB receive buffers; the kernel doubles it to 256 MiB; `net.core.*` is not in the Kubernetes safe sysctl set so pods cannot set it | `sysctl net.core.rmem_max` on the node |
| 2 | kubelet `max-pods` | `250` (k3s: `kubelet-arg: ["max-pods=250"]` in `/etc/rancher/k3s/config.yaml`, restart k3s) | one pod per source; default is 110 | `kubectl get node <n> -o jsonpath='{.status.allocatable.pods}'` returns `250` |
| 3 | Node label `streaminsight.io/multicast=true` | on every node that receives multicast | legacy-core's `nodeSelector`, multicast probe class, `probe-worker-node` and `node-agent` selection | `kubectl get node --show-labels` |
| 4 | Node label `streaminsight.io/if-media=<NIC>` (here `bond0`) | the **name of the media NIC** | multicast probes use `nodeSelector streaminsight.io/if-media: <LiveSource.spec.interface>`: the interface in an input's URL settings must equal the label value, otherwise the CR stays `Unschedulable` | `kubectl get node --show-labels` |
| 5 | Node label `streaminsight.io/listener=true` | only for nodes that will host SRT/RIST **listener** or unicast-UDP inputs | listener-host class; ports 20000-29999 allocated per node | not applied on the reference cluster; **the listener-host class is untested on a real node** (cycle 13 G13 part 2 was not run) |
| 6 | Optional label `streaminsight.io/probe=true` | nodes that run probes without multicast | `probe-worker-node` DaemonSet node selection (`nodePrep.nodeLabels`) | |

Reference-cluster commands (k3s-specific, run by a human with node access):

```bash
# 1. receive buffer
echo 'net.core.rmem_max=134217728' | sudo tee /etc/sysctl.d/90-streaminsight.conf && sudo sysctl --system
# 2. kubelet pod limit (k3s), then restart
sudo sed -i '/^kubelet-arg:/a\  - "max-pods=250"' /etc/rancher/k3s/config.yaml && sudo systemctl restart k3s
# 3 and 4. labels (replace the node name and NIC)
kubectl label node <NODE> streaminsight.io/multicast=true streaminsight.io/if-media=<NIC> --overwrite
```

### 2.5 Network, multicast and NIC requirements for probe pods

- **Multicast sources** need the node itself to receive the groups on a real NIC: IGMP joins and per-group
  reception must work on that NIC (cycle 0 test `tests/cycle0/09-multicast-soak.sh`). The pod runs with
  `hostNetwork: true`, capabilities `NET_RAW` and `NET_BIND_SERVICE`, because the pod network (flannel here) does
  not carry multicast. Public clouds generally do not offer multicast (`docs/migration-plan.md` 8.1), so on
  AWS/GCP/Azure only SRT/RIST **caller** inputs (class `cni`, pod network, outbound only) are practical.
  The alternative (Multus + macvlan) is documented in the plan but not built.
- Link capacity: about 20 Mb/s per input; 235 inputs is about 4.7 Gb/s. The reference node has a 10 GbE `bond0`
  (active-backup).
- `hostNetwork` ports: legacy-core binds container port `httpPort: 8080` on the node (chart value `httpPort`),
  node-agent binds `config.httpPort: 9479`. Both must be free on the node.
- **SRT/RIST sources must accept an additional connection** while the monolith keeps its own (the reference
  sources allow 10 receivers; probes shadow every input).
- Egress: notification-service needs HTTPS egress to Teams/Slack/Telegram (its NetworkPolicy allows 80/443 except
  the pod and service CIDRs).

### 2.6 Pod Security Admission and privileged namespaces

`deploy/namespaces.yaml` creates four namespaces and their PSA labels:

| Namespace | PSA enforce | Why |
|---|---|---|
| `streaminsight-staging` | `baseline` (warn/audit `restricted`) | API services that never signal their own children. Contains the Gateway |
| `streaminsight-ingest` | `privileged` | hostNetwork probes and legacy-core, hostPath (thumbnail slots), root init containers, `appArmorProfile: Unconfined` |
| `streaminsight-data` | `privileged` | PostgreSQL and NATS with `appArmorProfile: Unconfined` (k3s only) |
| `streaminsight-build` | `privileged` | Kaniko builds (Unconfined, hold the registry push credential) |

AppArmor `Unconfined` is a **k3s on Ubuntu 26.04 workaround** (containerd's default profile denies a process
signalling its own children: PostgreSQL checkpoints, Kaniko, receiver restarts, PQ cancel). Switches: install
script `APPARMOR_UNCONFINED` (default `true` in `deploy/platform/versions.env`), `pq-service`
`appArmorUnconfined` (default true), `media-batch` `worker.appArmorUnconfined`, `media-inspector`
`api.appArmorUnconfined`/`worker.appArmorUnconfined`, `ts-analysis` `worker.appArmorUnconfined`, `probe-worker`
`appArmorUnconfined`, source-controller `config.apparmorUnconfined` (probe pods it creates), Kaniko
`APPARMOR_UNCONFINED`. On a cluster without the denial (EKS is expected to be one: UNVERIFIED) set them to false.
Test on your nodes first: the symptom is `Permission denied` on `kill`/`signal`, and `dmesg` shows
`apparmor="DENIED" operation="signal"`. The node-wide cause, the failover risk and the alternatives to `Unconfined` are in 0.2 A.

### 2.7 Resource sizing

**Per probe pod** (one per source), from the resource model in `deploy/source-controller/values.yaml`
(`config.model`, version `c13-1`; the operator applies it and resizes pods in place):

- CPU request = `75 m + 9 m x Mb/s`, no CPU limit.
- Memory request = `75 MiB + 1.06 x (captureSeconds x Mb/s / 8) + 10 MiB` (tool: srt/rist).
- Memory limit = request + `512 MiB` (256 MiB kernel receive queue, which the kernel doubles from 128 MiB, plus
  256 MiB thumbnail decode); per-pod ceiling `maxMemoryLimit: 8Gi`.
- Example, 20 Mb/s with a 60 s capture ring: request **255 m CPU / 244 MiB**, limit **756 MiB**. This is exactly
  what the live probe pods carry (`kubectl get pod probe-ls-... -o jsonpath='{.spec.containers[0].resources}'`).
- Priority class `si-probe` (value 100000).

**Fixed workloads on the reference cluster at 13 sources** (sum of container requests of running pods, snapshot):
`streaminsight-staging` about 2.6 CPU / 4 GiB (20 pods), `streaminsight-ingest` about 11.5 CPU / 15 GiB (37 pods,
includes 14 probe pods and legacy-core 2 CPU / 4 GiB request, 8 GiB limit), `streaminsight-data` about 0.5 CPU /
1 GiB (PostgreSQL request 500m / 1Gi, limit 2Gi). Burst workloads (KEDA jobs, not running when idle): each
`pq-worker` requests 6 CPU; media-batch, media-inspector proxy and ts-analysis workers are listed in their
values. The reference node has 88 CPU and 64 GB RAM; a much smaller node will schedule the control plane but
needs a lower `pq-service` `worker.resources.requests.cpu` (quoted string, see 5.0).

Disk: PostgreSQL 8Gi + 2Gi WAL (about 5 GB at 13 sources), NATS 4Gi (JetStream `maxSize: 3500Mi`, reserved by
streams and KV: about 3.16 GiB including SOURCE_DETAIL), `legacy-core-data` 20Gi, media on NFS.
Single PostgreSQL `max_connections` is the PostgreSQL default 100 (peak seen 43; notification-service is capped
at 5 per pod, health-service the same; caps for the other services are not rolled out, see 8.1).

---

## 3. Site-specific values to change

The table "Site values: every place to change for another cluster" is at the top of this guide (0.1), with the two substitution
points `deploy/platform/site.env` and `deploy/site/*.values.yaml`. This section keeps the values that are not in it:

| What | Reference value | Where | Action |
|---|---|---|---|
| Node name | `tsanalyzer` | only operator commands in the READMEs and tests (`kubectl label node tsanalyzer ...`); charts select by label | use your node name |
| Media NIC name | `bond0` (label `streaminsight.io/if-media`); production inputs use `ens192` (SRT) and `bond0` (multicast, mapped from `ens224`) | node label; `LiveSource.spec.interface` | NIC name on your node |
| Gateway address | `192.0.2.105` (k3s servicelb on the node) | `kubectl -n streaminsight-staging get gateway streaminsight` | your LB or node IP; DNS for the hostname (0.1 row 1) must point to it |
| Per-chart routes | name `streaminsight`, namespace `streaminsight-staging`, `route.hostnames: []` | `route.gatewayName`, `route.gatewayNamespace`, `route.hostnames` of each chart | leave: routes inherit the listener hostname |
| PostgreSQL / NATS service names | `si-pg-rw.streaminsight-data.svc:5432`, `nats.streaminsight-data.svc:4222` | `db-init.sh` (`CLUSTER`, `DATA_NS`), `nats.url`/`natsUrl` in chart values, `streams.yaml` bootstrap job | keep names unless you change namespaces |
| Upload size cap | 50 GiB | legacy-core `config.base.max_upload_bytes`; Traefik read/write timeouts disabled in `traefik-config.yaml` (default 60 s kills long uploads) | for another controller disable request body size and set long timeouts |
| Monolith baseline config | production `config.json` copied to Secret `legacy-core-config` | `config.existingSecret` of legacy-core | a clean install can start with no inputs (default ConfigMap) |
| Source passphrases | SRT/RIST in config | Secrets named like the `LiveSource` (`ls-<slug>-<hash>`), label `streaminsight.io/component=source-passphrase` | created by the registry; never in git |
| Registry credential for builds | Secret `kaniko-aws` in `streaminsight-build` | `deploy/kaniko/create-aws-secret.sh` | only for ECR |

Never write credentials into values files, this guide or git. Passwords are generated by `create-role-secrets.sh` and `db-init.sh` and kept
only in Secrets.

---

## 4. Image registry

Images are in a **private AWS ECR** registry, account `123456789012`, region `us-east-1`, one repository per
service, **immutable tags** `streaminsight/<service>:<semver>-<sha7>`. Nobody outside that account can pull them.
Charts take `image.repository` and `image.tag` (both required, default `""`) and `imagePullSecrets` (default `[]`, applied to every pod
the chart creates; the probe pods created by the operator get it through the `probe-worker` ServiceAccount). Two ways to run on a
cluster that cannot pull from that ECR: mirror the images (4.2, recommended) or pull with a pull secret (4.3).

### 4.1 What is deployed (release 1.0, 2026-11-15)

This table is the image set of release 1.0; the full manifest (Helm release, namespace, chart and app version, digest, mismatches) is
`docs/release-1.0.md`. Read the same list from a running cluster with the script in 4.2.

| Image (`streaminsight/...`) | Tag deployed | Used by |
|---|---|---|
| legacy-core | 0.14.0-1eab3b9 | legacy-core |
| web-ui | 1.0.0-e8d8544 | web-ui |
| pq-service | 1.0.0-123be05 | pq-api, pq-worker |
| media-batch | 1.0.1-9449178 | media-batch-api, workers (chart appVersion says 1.0.0, see release-1.0.md M1) |
| media-inspector | 1.0.2-8465bcf | media-inspector-api, proxy worker (chart appVersion says 1.0.1, M2) |
| media-catalog | 1.1.0-a55ad0d | media-catalog-api |
| ts-analysis | 1.2.0-378807b | ts-analysis-api, worker |
| legacy-bridge | 1.0.0-6ac7878 (release `legacy-bridge`, alarms), 1.1.1-33b9201 (`-scte35`), 1.2.0-90965a9 (`-metrics`), 1.3.0-e4a44be (`-events`, `-status`) | five releases, **four different tags** (section 5.10 and release-1.0.md section 2) |
| alarm-service | 1.1.2-362b37d | api, ingest |
| scte35-service | 1.0.2-af4ae8c | api, ingest |
| metrics-service | 1.1.2-362b37d | api, writer (and rollup/partitions CronJobs) |
| notification-service | 1.0.3-5527ae3 | notification-service |
| source-registry | 1.0.2-d3772f8 | api, follower |
| probe-gateway | 1.1.0-a55ad0d | probe-gateway |
| probe-worker | 1.1.0-e077ac8 | DaemonSet `probe-worker-node` and every probe pod |
| source-controller | 1.0.5-9cf1043 | operator (git HEAD chart is 0.2.0 / 1.1.0, see release-1.0.md M3) |
| node-agent | 1.0.0-378807b | DaemonSet |
| health-service | 1.0.1-6cb7613 | health-service |
| si-media-base | 1.0.0 (`sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f`) | build base only, not running |

Git `HEAD` is ahead of the release for some services (`services/probe-worker/VERSION` 1.2.0, `services/source-controller/VERSION` 1.1.0,
built in cycle 14 as `*-b16dc45` but never rolled out). Prefer mirroring the released tags above over rebuilding from `HEAD`.

Third-party images used (pull from the public registries or mirror them too): `ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1`,
`ghcr.io/cloudnative-pg/postgresql:17.7-standard-trixie`, `nats:2.15.2-alpine`, `natsio/nats-server-config-reloader:0.24.0`,
`natsio/nats-box:0.20.0`, `ghcr.io/kedacore/keda:2.21.0`, `ghcr.io/kedacore/keda-metrics-apiserver:2.21.0`,
`ghcr.io/kedacore/keda-admission-webhooks:2.21.0`, `busybox` (the `si-media-init` Job uses `busybox:1.36.1`),
`nginxinc/nginx-unprivileged:1.28.2-alpine3.23-slim` (web-ui base), and for builds `ghcr.io/osscontainertools/kaniko@sha256:0c0b6c02...`.
Optional: `alpine/k8s` (ECR token refresh, 4.3) and the PostgreSQL image again for the `pg_dump` CronJobs (7.4).

### 4.2 Option (a): mirror the images to your own registry

Needs read access to the source ECR (an AWS principal with `ecr:GetAuthorizationToken`, `ecr:BatchGetImage`,
`ecr:GetDownloadUrlForLayer` on account `123456789012`). The list comes from the running pods (read-only
`kubectl`), so it always matches what is deployed.

```bash
#!/usr/bin/env bash
# mirror-streaminsight-images.sh  (nothing here changes the source cluster)
set -euo pipefail
SRC_REG=123456789012.dkr.ecr.us-east-1.amazonaws.com        # source ECR
DST_REG=${DST_REG:?e.g. registry.example.com/streaminsight}  # your registry prefix (no trailing slash)

# 1. exact images currently deployed (containers and init containers), application namespaces only
#    (the benchmark namespaces si-c14-* are skipped on purpose)
: > images.txt
for ns in streaminsight-staging streaminsight-ingest; do
  kubectl -n "$ns" get pods -o jsonpath='{range .items[*]}{range .spec.containers[*]}{.image}{"\n"}{end}{range .spec.initContainers[*]}{.image}{"\n"}{end}{end}'
done | grep "^${SRC_REG}/streaminsight/" | sort -u >> images.txt
# not running as pods but needed to build or bootstrap:
echo "${SRC_REG}/streaminsight/si-media-base:1.0.0" >> images.txt
sort -u -o images.txt images.txt
# NOTE: probe-worker 1.0.0-a55ad0d and other old tags can appear because the cycle 12 shadow fixture pods
# are still running on the reference cluster; delete lines you do not need. The probe image used by the
# operator is `helm get values source-controller -n streaminsight-staging -o yaml | grep probeImage`.
cat images.txt

# 2a. copy with crane (as deploy/kaniko/mirror-kaniko.sh does for Kaniko)
aws ecr get-login-password --region us-east-1 | crane auth login "$SRC_REG" -u AWS --password-stdin
# crane auth login <your registry> ...   (your own login here)
while read -r img; do
  crane copy "$img" "${DST_REG}/${img#${SRC_REG}/streaminsight/}"
done < images.txt

# 2b. or with skopeo (copies all architectures, keeps digests)
# SRC_CREDS="AWS:$(aws ecr get-login-password --region us-east-1)"
# while read -r img; do
#   skopeo copy --all --src-creds "$SRC_CREDS" "docker://$img" "docker://${DST_REG}/${img#${SRC_REG}/streaminsight/}"
# done < images.txt
```

Then set, for every chart, `--set image.repository=${DST_REG}/<service> --set image.tag=<tag from images.txt>`.
`si-media-base` is only needed when you build images (section 4.4). Tags stay `<semver>-<sha7>`; the destination
repositories do not have to be immutable. In section 5 every command uses the shell variable `$REG` for the
repository prefix, for example `REG=registry.example.com/streaminsight`.

### 4.3 Option (b): keep pulling from ECR with an imagePullSecret

Every chart has `imagePullSecrets` (default `[]`): the list of Secret names in the release namespace, applied to all pods of the chart
(Deployments, DaemonSets, hook Jobs, CronJobs, KEDA ScaledJob pods). For the probe pods, which the operator creates, the same list on the
`probe-worker` chart sets `imagePullSecrets` on the `probe-worker` ServiceAccount, and Kubernetes adds it to the pods. Add
`--set 'imagePullSecrets[0].name=ecr-pull'` (or the key in a `-f` file) to **every** `helm upgrade --install` of section 5, including
`probe-worker`, before sources are added. No credential is ever written to the repository.

1. Create the pull secret in the two application namespaces (a one-off; ECR tokens last 12 hours, step 2 refreshes them):
   ```bash
   for ns in streaminsight-staging streaminsight-ingest; do
     kubectl -n "$ns" create secret docker-registry ecr-pull \
       --docker-server=123456789012.dkr.ecr.us-east-1.amazonaws.com --docker-username=AWS \
       --docker-password="$(aws ecr get-login-password --region us-east-1)" \
       --dry-run=client -o yaml | kubectl apply -f -
   done
   ```
2. Refresh before it expires. **Not on AWS (any other cluster):** the CronJob template
   `deploy/platform/registry/ecr-refresh.yaml.tmpl` (every 6 hours; needs a Secret `ecr-refresh-aws` with a dedicated IAM user key that you
   create; see the header of the file). Render and apply it, then run it once:
   ```bash
   sed -e 's|__ECR_REGISTRY__|123456789012.dkr.ecr.us-east-1.amazonaws.com|' -e 's|__AWS_REGION__|us-east-1|' \
       deploy/platform/registry/ecr-refresh.yaml.tmpl | kubectl apply -f -
   kubectl -n streaminsight-build create job --from=cronjob/ecr-refresh ecr-refresh-now
   ```
   On **EKS** the node role pulls from ECR: no secret and no CronJob. On **k3s** a kubelet credential provider (`image-credential-provider-*`
   in `/etc/rancher/k3s/config.yaml`) can replace both; the reference cluster uses this and it was not inspected.
3. The cluster-wide alternative that needs no chart value: attach the secret to the ServiceAccounts
   (`kubectl -n <ns> patch sa <name> -p '{"imagePullSecrets":[{"name":"ecr-pull"}]}'`), which has to be repeated for every account a chart
   creates later.

The whole option, including the refresh CronJob, is **UNVERIFIED** (never run on a clean cluster). The troubleshooting symptom of an
expired token is `ImagePullBackOff` with `no basic auth credentials` after 12 hours.

### 4.4 Rebuilding images from source

Every service has `services/<service>/prepare-context.sh [OUT_DIR]` (default `build-context/<service>`), which
assembles a build context from git (`git archive` of baseline `1eab3b9` for the services that embed
`streamscope`, plus the adapter). Tag convention: `"$(cat services/<svc>/VERSION)-$(git rev-parse --short=7 HEAD)"`.
Every Dockerfile except `web-ui` and `si-media-base` starts `FROM ${BASE_IMAGE}` with a **default that points at
the reference ECR digest**, so always pass `--build-arg BASE_IMAGE=<your si-media-base>`.

Order: `si-media-base` first, then everything else.

With Docker (works with any registry):

```bash
REG=registry.example.com/streaminsight
docker build -t $REG/si-media-base:1.0.0 services/si-media-base          # long: compiles FFmpeg, libvmaf, SRT, librist, ccextractor
docker push  $REG/si-media-base:1.0.0
for s in web-ui legacy-bridge pq-service media-batch media-inspector media-catalog ts-analysis alarm-service \
         scte35-service metrics-service notification-service source-registry probe-gateway probe-worker \
         source-controller node-agent health-service; do
  services/$s/prepare-context.sh
  extra=""; [ "$s" != web-ui ] && extra="--build-arg BASE_IMAGE=$REG/si-media-base:1.0.0"
  docker build $extra -t $REG/$s:$(cat services/$s/VERSION)-$(git rev-parse --short=7 HEAD) build-context/$s
done
services/legacy-core/prepare-context.sh                                   # baseline 1eab3b9 -> build-context/legacy-core
docker build --build-arg BASE_IMAGE=$REG/si-media-base:1.0.0 -t $REG/legacy-core:0.14.0-1eab3b9 build-context/legacy-core
```
This Docker loop was derived from the scripts and Dockerfiles but **not executed** (UNVERIFIED). Notes: the
`legacy-bridge` chart wants different image versions per release (4.1); building from one commit gives one tag. Building from `HEAD` does not reproduce the
release for `probe-worker` and `source-controller` (4.1).
`docs/migration-plan.md` 10.2 and `deploy/README.md` say builds are done in-cluster with Kaniko, not local Docker.
Platform of the images: amd64 (the reference node).

With Kaniko in the cluster (ECR only, because `deploy/kaniko/build.sh` hard-codes `*.dkr.ecr.us-east-1.amazonaws.com`
and creates the ECR repository; the aws CLI and an ECR-capable AWS profile are required):

```bash
kubectl apply -f deploy/namespaces.yaml                          # creates streaminsight-build (privileged)
deploy/kaniko/create-aws-secret.sh                               # Secret kaniko-aws from your aws profile (never printed)
deploy/kaniko/mirror-kaniko.sh                                   # optional: mirror the Kaniko image into your ECR
deploy/kaniko/build.sh si-media-base services/si-media-base 1.0.0
services/web-ui/prepare-context.sh
deploy/kaniko/build.sh web-ui build-context/web-ui 1.0.0-<sha7>
# every other service:
BASE=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base:1.0.0
services/<svc>/prepare-context.sh
deploy/kaniko/build.sh <svc> build-context/<svc> <semver>-<sha7> --build-arg BASE_IMAGE=$BASE
```
Kaniko ends its log with "failed to create fsnotify watcher: too many open files"; that is harmless, the Job
status and the ECR digest decide success. Set `APPARMOR_UNCONFINED=` (empty) when the nodes do not need it.

---

## 5. Install order

### 5.0 Conventions for all steps

```bash
export KUBECONFIG=<path>        # a file YOUR user can read (0.2 D); never print it. kubectl and helm below use it
export REG=<registry prefix>    # e.g. registry.example.com/streaminsight  (ECR: <acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight)
export GW_HOST=<gateway hostname>   # the value of GATEWAY_HOSTNAME (0.1 row 1), used by the curl checks
export NATS="kubectl -n streaminsight-data exec deploy/nats-box -- nats --server nats://nats:4222"   # used by the verify steps
cd <repository root>
```

- Review the site values (0.1) and edit `deploy/platform/site.env` (or export the variables) **before** step 5.1.

- Charts take `--set image.repository=$REG/<service> --set image.tag=<tag>`. Every command below shows them
  once as `$IMG <service> <tag>`: expand it as `--set image.repository=$REG/<service> --set image.tag=<tag>`.
- Upgrades use `--reset-then-reuse-values` (not `--reuse-values`) so changed chart defaults are picked up (0.2 B).
- Private registry: add `--set 'imagePullSecrets[0].name=ecr-pull'` to every `helm upgrade --install` below (4.3). Site numbers:
  add `-f deploy/site/notification-service.values.yaml` (5.12), `-f deploy/site/health-service.values.yaml`, `-f deploy/site/node-agent.values.yaml`
  after editing them.
- Helm 4 applies server-side. KEDA rewrites `cpu` of ScaledJob requests as strings, so
  `worker.resources.requests.cpu` / `workers.*.resources.requests.cpu` must stay **quoted strings** in values,
  and integers in values files must be plain digits.
- Every service chart with a database has a **pre-install/pre-upgrade migrate hook Job**; the database Secret
  must exist before `helm install` (run its `db-init.sh` first).
- Install with `--wait`. All `helm` examples assume the release is installed from `deploy/<chart>`.
- **Routes**: the cycle 1-6 charts (`web-ui`, `pq-service`, `media-batch`, `media-inspector`, `media-catalog`,
  `ts-analysis`, and `legacy-core`) default to `route.enabled: true`; the later charts default to **false**.
  This guide installs every extracted service with `--set route.enabled=false` (ts-analysis also
  `--set dbRoute.enabled=false`) and enables them one at a time in 5.13. `legacy-core`'s route stays on: it is
  the catch-all `PathPrefix /`.

**Fast path for 5.1 to 5.5.** `deploy/platform/install.sh` runs these five steps in order and is idempotent (needs `KUBECONFIG`; `--dry-run`
prints the plan): namespaces, PriorityClass `si-probe`, the `LiveSource` and `ProbeRollout` CRDs and the admission policy, optionally the NFS CSI
driver and `nfs` StorageClass (`INSTALL_NFS_CSI`, `INSTALL_NFS_STORAGECLASS`), the Gateway with your hostname, class and port, the CloudNativePG operator,
the managed-role password Secrets, the `si-pg` cluster (with your fast storage class, and without the AppArmor workaround unless
`APPARMOR_UNCONFINED=true`), NATS with its streams and KV buckets, and KEDA. On k3s it also applies the Traefik `HelmChartConfig`; on any other
cluster install the Gateway API CRDs and your controller first (5.2). Variables: `deploy/platform/site.env`, `deploy/platform/versions.env`.

```bash
GATEWAY_HOSTNAME=si.example.org FAST_STORAGE_CLASS=<rwo class> RWX_STORAGE_CLASS=<rwx class> APPARMOR_UNCONFINED=false \
  KUBECONFIG=$KUBECONFIG deploy/platform/install.sh
```
Then go to 5.6. The sections below are the same steps by hand and the checks for each.

### 5.1 Namespaces and Pod Security

```bash
kubectl apply -f deploy/namespaces.yaml
kubectl apply -f deploy/platform/priorityclasses.yaml        # PriorityClass si-probe (value 100000); install.sh applies it too
```
Verify:
```bash
kubectl get ns -l app.kubernetes.io/part-of=streaminsight -L pod-security.kubernetes.io/enforce
kubectl get priorityclass si-probe                            # si-probe 100000 false ... PreemptLowerPriority
```
Expected: `streaminsight-build`, `streaminsight-data`, `streaminsight-ingest` = `privileged`;
`streaminsight-staging` = `baseline`.

### 5.2 Gateway API, Gateway controller and the Gateway

Generic: install Gateway API standard CRDs v1.6.1 (or compatible) and a controller with method matching (a controller that does not
support HTTPRoute method matches breaks route 5 of 5.13), then create a `Gateway` named `streaminsight` in `streaminsight-staging`, class of
your controller, **one listener bound to your hostname**, accepting HTTPRoutes from namespaces labelled
`app.kubernetes.io/part-of=streaminsight`. The reference manifest is `deploy/platform/gateway/gateway.yaml`:

```yaml
spec:
  gatewayClassName: traefik                          # GATEWAY_CLASS
  listeners:
    - name: http
      port: 8000                                     # GATEWAY_PORT = the controller's HTTP entrypoint (container) port
      hostname: streaminsight.example.org   # GATEWAY_HOSTNAME
      protocol: HTTP
      allowedRoutes: {namespaces: {from: Selector, selector: {matchLabels: {app.kubernetes.io/part-of: streaminsight}}}}
```
**Why the hostname matters.** The legacy-core HTTPRoute matches `PathPrefix /` and every extracted service sits in front of it. A listener
without a hostname accepts every Host header, so any other site served by the same ingress IP would be answered by the monolith. With the
`hostname` the listener, and therefore every route attached to it (all charts leave `route.hostnames: []` and inherit it), answers only that name.
Consequence: point DNS (or `/etc/hosts`, or `--resolve`) at the gateway address and use the name; `curl http://<ip>/` gets the controller's
404. The `tests/cycle*/common.sh` default `GATEWAY_URL` is the node IP and needs `GATEWAY_URL=http://$GW_HOST` (or a Host-header wrapper).

Apply with your values (this is what `install.sh` does; plain `kubectl apply -f deploy/platform/gateway/gateway.yaml` applies the reference values):
```bash
kubectl patch --local -f deploy/platform/gateway/gateway.yaml --type merge -o yaml -p \
 '{"spec":{"gatewayClassName":"<class>","listeners":[{"name":"http","port":<port>,"hostname":"<hostname>","protocol":"HTTP","allowedRoutes":{"namespaces":{"from":"Selector","selector":{"matchLabels":{"app.kubernetes.io/part-of":"streaminsight"}}}}}]}}' \
 | kubectl apply -f -
```
k3s-specific (also done by `install.sh`, only when the `HelmChartConfig` CRD exists): the Gateway API CRDs are owned by the k3s
`traefik-crd` Helm release (do **not** apply upstream CRDs over them); `deploy/platform/gateway/traefik-config.yaml` is a `HelmChartConfig`
that enables `providers.kubernetesGateway` and disables the read/write timeouts for 50 GiB uploads; k3s then redeploys Traefik.
```bash
kubectl get crd gateways.gateway.networking.k8s.io httproutes.gateway.networking.k8s.io     # must exist (k3s: yes)
kubectl apply -f deploy/platform/gateway/traefik-config.yaml                                # k3s only
kubectl -n kube-system rollout status deploy/traefik --timeout=300s                         # k3s
kubectl wait --for=condition=Accepted gatewayclass/<class> --timeout=300s
```
Verify:
```bash
kubectl get gatewayclass          # traefik   traefik.io/gateway-controller   True
kubectl -n streaminsight-staging get gateway streaminsight    # CLASS traefik, ADDRESS <node/LB ip>, PROGRAMMED True
kubectl -n streaminsight-staging get gateway streaminsight -o jsonpath='{.spec.listeners[0].hostname}{"\n"}'
```
Note: the Gateway needs namespace `streaminsight-staging` (step 5.1) and the namespace label above. On another controller the Gateway,
upload timeouts, and `networkPolicy.gatewayNamespace` of health-service must be adapted (UNVERIFIED).

### 5.3 Operators: CloudNativePG and KEDA

`install.sh` pins the chart versions in `deploy/platform/versions.env`. By hand:

```bash
helm repo add cnpg https://cloudnative-pg.github.io/charts && helm repo add kedacore https://kedacore.github.io/charts && helm repo update
helm upgrade --install cnpg cnpg/cloudnative-pg --version 0.29.1 -n cnpg-system --create-namespace -f deploy/platform/cnpg/values.yaml --wait --timeout 10m
helm upgrade --install keda kedacore/keda --version 2.21.0 -n keda --create-namespace -f deploy/platform/keda/values.yaml --wait --timeout 10m
```
Verify:
```bash
kubectl -n cnpg-system get pods     # cnpg-cloudnative-pg-... 1/1 Running
kubectl -n keda get pods            # keda-operator, keda-operator-metrics-apiserver, keda-admission-webhooks all 1/1 Running
kubectl get crd | grep -E 'clusters.postgresql.cnpg.io|scaledjobs.keda.sh'
helm list -A | grep -E 'cnpg|keda'  # cloudnative-pg-0.29.1 / keda-2.21.0
```

### 5.4 NATS JetStream, streams and key-value buckets

```bash
helm repo add nats https://nats-io.github.io/k8s/helm/charts/ && helm repo update
helm upgrade --install nats nats/nats --version 2.15.2 -n streaminsight-data --create-namespace -f deploy/platform/nats/values.yaml \
  --set config.jetstream.fileStore.pvc.storageClassName=<fast RWO class> --wait --timeout 10m
kubectl -n streaminsight-data delete job nats-streams-bootstrap --ignore-not-found
kubectl apply -f deploy/platform/nats/streams.yaml
kubectl -n streaminsight-data wait --for=condition=complete job/nats-streams-bootstrap --timeout=180s
```
`deploy/platform/nats/values.yaml` defaults the JetStream PVC to `local-path` (4Gi, `maxSize: 3500Mi`); pass your class as above. The bootstrap job
(idempotent, safe to re-run) creates **everything the services use**:

| Object | Subjects / settings | Used by |
|---|---|---|
| stream `TELEMETRY` | `si.v1.telemetry.>`, 2 h, 2 GiB | probes, legacy-bridge-metrics, metrics-service |
| stream `EVENTS` | `si.v1.scte35.>`, `si.v1.analysis.>`, `si.v1.alarm.>`, **`si.v1.health.>`**, 7 d, 768 MiB | alarm, scte35, notification, health services, bridges |
| KV `SI_LEGACY_BRIDGE` | history 1, 16 MiB | the legacy-bridge releases |
| KV `SOURCE_STATE_SHADOW` | history 1, TTL 90 s, 64 MiB | shadow probes |
| KV `SOURCE_STATE` | history 1, TTL 90 s, 64 MiB | probes, legacy-bridge-status, health-service, notification-service |
| KV `NODE_STATE` | history 1, TTL 60 s, max value 262144, 16 MiB | node-agent, health-service |

(These names were cross-checked against the stream and bucket names in `deploy/*/values*.yaml` and `services/*/src`; earlier revisions of
`streams.yaml` lacked `si.v1.health.>` and `NODE_STATE`.) Never add request-reply subjects (`si.v1.probe.cmd.>`) to a stream: it would answer
them with a PubAck.

Verify:
```bash
$NATS stream ls          # EVENTS (messages grow later), TELEMETRY
$NATS kv ls              # SI_LEGACY_BRIDGE, SOURCE_STATE, SOURCE_STATE_SHADOW, NODE_STATE
$NATS stream info EVENTS | grep -i subjects -A4        # four subjects incl. si.v1.health.>
kubectl -n streaminsight-data get pvc nats-js-nats-0   # Bound, 4Gi
```
JetStream budget: the sum of `max_bytes` must stay below `maxSize` 3500 MiB (about 3.16 GiB is reserved on the
reference cluster; about 340 MiB left).

### 5.5 CRDs, admission policy and PostgreSQL

CRDs and the secrets guard (cluster-scoped; Helm never installs or upgrades CRDs; `install.sh` applies both CRDs):
```bash
kubectl apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml
kubectl wait --for condition=established crd/livesources.streaminsight.io --timeout=60s
kubectl apply --server-side -f deploy/platform/crds/proberollouts.streaminsight.io.yaml   # needed by source-controller
kubectl wait --for condition=established crd/proberollouts.streaminsight.io --timeout=60s
kubectl apply --server-side -f deploy/platform/policies/si-source-secrets-guard.yaml      # ValidatingAdmissionPolicy + Binding
```
Verify:
```bash
kubectl get crd livesources.streaminsight.io proberollouts.streaminsight.io
kubectl get validatingadmissionpolicy,validatingadmissionpolicybinding si-source-secrets-guard
```

**PostgreSQL role passwords, then the cluster.** The `si-pg` Cluster declares ten managed roles whose password Secrets
(`<role>-db-credentials`, type basic-auth) must exist **before** the Cluster is applied. The script creates them with random
passwords (never printed, never committed, existing Secrets are left alone, so it is safe to re-run), and the `db-init.sh` scripts of
5.8 reuse them:
```bash
deploy/platform/cnpg/create-role-secrets.sh             # DRY_RUN=1 lists what it would create; roles: pq mediabatch mediainspector analysis catalog alarms scte35 metrics notify health
```
PostgreSQL cluster `si-pg` (one instance, PostgreSQL 17.7, 8Gi data + 2Gi WAL):
```bash
# 1. storage classes: edit storage.storageClass and walStorage.storageClass in deploy/platform/cnpg/cluster.yaml (reference: local-path), or let install.sh patch them
# 2a. k3s on Ubuntu 26.04 (AppArmor workaround, see 0.2 A): keep podSecurityContext Unconfined
kubectl patch --local -f deploy/platform/cnpg/cluster.yaml --type merge --patch-file deploy/platform/cnpg/apparmor-unconfined.patch.yaml -o yaml | kubectl apply -f -
# 2b. every other cluster: drop the podSecurityContext block and let the operator default apply
kubectl patch --local -f deploy/platform/cnpg/cluster.yaml --type merge -p '{"spec":{"podSecurityContext":null}}' -o yaml | kubectl apply -f -
kubectl -n streaminsight-data wait --for=condition=Ready cluster/si-pg --timeout=600s
```
The file itself carries `podSecurityContext` with `appArmorProfile: Unconfined` (live since cycle 0), so a plain
`kubectl apply -f deploy/platform/cnpg/cluster.yaml` keeps the workaround; `install.sh` removes it unless `APPARMOR_UNCONFINED=true`.
With the Secrets in place the roles reconcile at once; if the wait times out, `kubectl -n streaminsight-data describe cluster si-pg` shows managed-role
errors. Whether a clean install reaches Ready without the Secrets was never tried (that is why the script exists); with them it is also
UNVERIFIED end to end on a clean cluster.

Verify:
```bash
kubectl -n streaminsight-data get cluster.postgresql.cnpg.io si-pg
# NAME    INSTANCES   READY   STATUS                     PRIMARY
# si-pg   1           1       Cluster in healthy state   si-pg-1
kubectl -n streaminsight-data get pods,pvc      # si-pg-1 Running; PVCs si-pg-1 (8Gi) and si-pg-1-wal (2Gi) Bound
kubectl -n streaminsight-data get secret | grep -c db-credentials     # 10
```

### 5.6 Storage for media (`si-media`)

```bash
kubectl apply -f deploy/media-catalog/storage/si-media.yaml           # PVC si-media 500Gi RWX (storageClassName nfs) + Job si-media-init
# another RWX class (only the PVC document contains the class line):
#   sed 's|storageClassName: nfs|storageClassName: <rwx class>|' deploy/media-catalog/storage/si-media.yaml | kubectl apply -f -
kubectl -n streaminsight-ingest wait --for=condition=complete job/si-media-init --timeout=120s
```
The Job creates `captures/ uploads/ pq/references pq/outputs .staging` as mode 0777 owned by uid 65534. It **must
complete before legacy-core mounts the volume**. Edit `storageClassName` and `storage` in the file for your
cluster; change the Job image `busybox:1.36.1` if the node cannot reach Docker Hub.
Verify: `kubectl -n streaminsight-ingest get pvc si-media` (Bound, 500Gi, RWX) and the Job `Complete 1/1`.

### 5.7 legacy-core (the monolith facade)

On a clean install (the reference cluster ran this step first, then moved media to `si-media` in cycle 5 "Step A";
creating it directly on `si-media` is the intended end state but this exact order is UNVERIFIED on a fresh cluster):

```bash
helm upgrade --install legacy-core deploy/legacy-core -n streaminsight-ingest \
  --set image.repository=$REG/legacy-core --set image.tag=0.14.0-1eab3b9 \
  --set media.claimName=si-media --wait
```
- Configuration seed (first start only, never overwritten): by default an empty `config.base` ConfigMap (no
  inputs). To start from an existing monolith config: `kubectl -n streaminsight-ingest create secret generic
  legacy-core-config --from-file=config.json=<local copy>` **before** the install and add
  `--set config.existingSecret=legacy-core-config`. That file contains SRT/RIST passphrases: handle it as a secret.
- Requires a node labelled `streaminsight.io/multicast=true` (`nodeSelector`), free node port 8080, privileged
  namespace, `Recreate` strategy (a restart takes about 1 minute; do not restart while a recording is running).
- The route (`PathPrefix /` to legacy-core) is created now: this is the catch-all every other service sits in
  front of. If the route is not accepted, nothing is reachable.
- Replace `local-path` in `persistence.storageClassName` if you have no such class (the SQLite volume must be fast
  RWO local storage).

Verify:
```bash
kubectl -n streaminsight-ingest get pod -l app.kubernetes.io/name=legacy-core     # 1/1 Running
kubectl -n streaminsight-ingest get pvc                                            # legacy-core-data 20Gi RWO, si-media Bound
GW=$(kubectl -n streaminsight-staging get gateway streaminsight -o jsonpath='{.status.addresses[0].value}')
si_curl() { curl -H "Host: $GW_HOST" "$@"; }                       # defined in 0.1; skip it when $GW_HOST resolves
si_curl -s -o /dev/null -w '%{http_code}\n' http://$GW/           # 200 (UI served by legacy-core until web-ui takes the paths)
si_curl -s http://$GW/api/health | jq .version                     # "0.14.0"
```
The health check of the application through the gateway is **`/api/health`**. `/healthz` is the liveness endpoint of some pods, but
it is not reachable through the gateway (it falls to legacy-core, which does not serve it: 404), so do not use it for external checks.
`tests/cycle0/05-gateway.sh` and `tests/cycle1/05-routing-scope.sh` use `/api/health`.

Optional acceptance suite: `LEGACY_IMAGE=$REG/legacy-core:0.14.0-1eab3b9 tests/cycle0/run-all.sh` (needs
`KUBECONFIG`; some tests are k3s/multicast-specific).

### 5.8 Database initialisation per service (`db-init.sh`)

Each service with a database has `deploy/<service>/db-init.sh`: idempotent, creates a random password stored only in
two Secrets, appends the managed role to Cluster `si-pg` if missing, applies a CNPG `Database` CR, and creates
the application Secret (key `uri`, `sslmode=require`) in the service's namespace. It never prints the password.
`DRY_RUN=1` prints the plan without touching the cluster. Run `deploy/platform/cnpg/create-role-secrets.sh` first (5.5): the scripts reuse its
`<role>-db-credentials` Secrets, so the password is generated exactly once. Every script accepts `APP_SECRET=<name>` (pq-service too,
default `pq-db`); keep it equal to the chart's `database.secretName`, which is where the migrate hook and the pods read it.

| Service | Command | App Secret (must equal chart `database.secretName`) | Namespace of the Secret |
|---|---|---|---|
| pq-service | `deploy/pq-service/db-init.sh` | `pq-db` | streaminsight-ingest |
| media-batch | `deploy/media-batch/db-init.sh` | `media-batch-db` | streaminsight-ingest |
| media-inspector | `deploy/media-inspector/db-init.sh` | `media-inspector-db` | streaminsight-ingest |
| media-catalog | `deploy/media-catalog/db-init.sh` | `media-catalog-db` | streaminsight-ingest |
| ts-analysis | `deploy/ts-analysis/db-init.sh` | `ts-analysis-db` | streaminsight-ingest |
| alarm-service | `deploy/alarm-service/db-init.sh` | `alarm-service-db` | streaminsight-staging |
| scte35-service | `deploy/scte35-service/db-init.sh` | `scte35-service-db` | streaminsight-staging |
| metrics-service | `deploy/metrics-service/db-init.sh` | `metrics-service-db` | streaminsight-staging |
| notification-service | `deploy/notification-service/db-init.sh` | `notify-service-db` | streaminsight-staging |
| health-service | `deploy/health-service/db-init.sh` | `health-service-db` | streaminsight-ingest |

Run each one right before its chart (5.9 to 5.12). Defaults of `DATA_NS`, `ING_NS`, `CLUSTER`, `DB`, `ROLE` are in
each script (staging for alarm, scte35, metrics, notification; ingest for the rest); `KUBECONFIG` is optional.
The previous READMEs also show the explicit form `DB=analysis ROLE=analysis APP_SECRET=ts-analysis-db COMMENT=ts-analysis
deploy/ts-analysis/db-init.sh` (identical to the defaults).

Verify after any of them:
```bash
kubectl -n streaminsight-data get database.postgresql.cnpg.io <db>        # APPLIED true
kubectl -n <ns> get secret <app secret>                                    # exists (never `get -o yaml` it)
```
`deploy/platform/cnpg/cluster.yaml` lists roles `pq mediabatch mediainspector analysis catalog alarms scte35 metrics
notify health`; the scripts skip roles that are already there.

### 5.9 Web UI and the batch services (cycles 1 to 6)

All six with routes off (see 5.0). Expected steady state after each: Deployments Ready, hook Job `Complete`.

```bash
# web-ui (no database)
helm upgrade --install web-ui deploy/web-ui -n streaminsight-staging $IMG web-ui 1.0.0-e8d8544 --set route.enabled=false --wait

# pq-service  (Deployment pq-api x2, ScaledJob pq-worker, PVC pq-service-results 10Gi on nfs)
deploy/pq-service/db-init.sh
helm upgrade --install pq-service deploy/pq-service -n streaminsight-ingest $IMG pq-service 1.0.0-123be05 \
  --set legacy.claimName=si-media --set route.enabled=false --wait

# media-batch  (api x2, ScaledJobs media-batch-worker and media-batch-audio, PVC media-batch-data 20Gi)
deploy/media-batch/db-init.sh
helm upgrade --install media-batch deploy/media-batch -n streaminsight-ingest $IMG media-batch 1.0.1-9449178 \
  --set legacy.claimName=si-media --set route.enabled=false --wait

# media-inspector  (api HPA 2..4, ScaledJob media-inspector-proxy, PVC media-inspector-cache 40Gi)
deploy/media-inspector/db-init.sh
helm upgrade --install media-inspector deploy/media-inspector -n streaminsight-ingest $IMG media-inspector 1.0.2-8465bcf \
  --set legacy.claimName=si-media --set route.enabled=false --wait

# media-catalog  (api HPA 2..4; mounts only si-media)
deploy/media-catalog/db-init.sh
helm upgrade --install media-catalog deploy/media-catalog -n streaminsight-ingest $IMG media-catalog 1.1.0-a55ad0d \
  --set route.enabled=false --wait

# ts-analysis  (api HPA 2..4, ScaledJob ts-analysis-worker; publishes si.v1.scte35.event / si.v1.analysis.done)
deploy/ts-analysis/db-init.sh
helm upgrade --install ts-analysis deploy/ts-analysis -n streaminsight-ingest $IMG ts-analysis 1.2.0-378807b \
  --set legacy.claimName=si-media --set route.enabled=false --set dbRoute.enabled=false --wait
```
`legacy.claimName` defaults to `legacy-core-data` (RWO, pins the pods to the legacy-core node); `si-media`
(RWX, read-only mount at the same `/var/lib/streamscope` paths) is the end state after cycle 5 Step A and what
the live cluster uses. Notes from the cycle READMEs:

- media-catalog: the in-use checkers are set later (`config.inUseUrls`, 5.11) once probe-gateway exists. Its
  `config.legacyUrl` defaults to `http://legacy-core.<release namespace>.svc.cluster.local`.
- `ts-analysis` `config.idBase` (1000000) must never be lowered after go-live.
- Media roots default to `captures` and `uploads` under `/var/lib/streamscope`; add the legacy config's non-empty
  `media_dirs` to `mediaRoots` in values.
- Set the AppArmor values to false on clusters without the denial (2.6).

Verify (all):
```bash
kubectl -n streaminsight-staging get deploy web-ui                          # 2/2
kubectl -n streaminsight-ingest get deploy                                  # pq-api 2/2, media-batch-api 2/2, media-inspector-api 2/2, media-catalog-api 2/2, ts-analysis-api 2/2, legacy-core 1/1
kubectl -n streaminsight-ingest get scaledjob                               # pq-worker, media-batch-worker, media-batch-audio, media-inspector-proxy, ts-analysis-worker  READY True
kubectl -n streaminsight-ingest get job | grep -i migrate                   # hook Jobs Complete (kept per chart TTL)
kubectl -n streaminsight-ingest get httproute                               # only legacy-core (routes off)
```
Direct service check without the gateway (example):
`kubectl -n streaminsight-ingest port-forward svc/media-catalog-api 8081:80` then `curl -s localhost:8081/api/files`.
Per-cycle test suites are in `tests/cycle<N>/run-all.sh` (they create and remove `si-test-*` files; need
`KUBECONFIG`; run only on a test cluster).

### 5.10 Event pipeline: alarm-service, scte35-service, metrics-service and their bridges

Order per service: database, service (route off), then the bridge release (it records `window_start_ts`, so
install it after the service). **There is no backfill** (user decision, including SCTE-35): the services hold data
only from the bridge's first start.

```bash
# alarms
deploy/alarm-service/db-init.sh
helm upgrade --install alarm-service deploy/alarm-service -n streaminsight-staging $IMG alarm-service 1.1.2-362b37d \
  --set route.enabled=false --wait
helm upgrade --install legacy-bridge deploy/legacy-bridge -n streaminsight-ingest $IMG legacy-bridge 1.0.0-6ac7878 --wait

# scte35
deploy/scte35-service/db-init.sh
helm upgrade --install scte35-service deploy/scte35-service -n streaminsight-staging $IMG scte35-service 1.0.2-af4ae8c \
  --set route.enabled=false --wait
helm upgrade --install legacy-bridge-scte35 deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-scte35 \
  --set config.tables=scte35 --set config.resyncSubject=si.v1.legacy.bridge.resync.scte35 $IMG legacy-bridge 1.1.1-33b9201 --wait

# metrics
deploy/metrics-service/db-init.sh
helm upgrade --install metrics-service deploy/metrics-service -n streaminsight-staging $IMG metrics-service 1.1.2-362b37d \
  --set route.enabled=false --wait
helm upgrade --install legacy-bridge-metrics deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-metrics \
  --set 'config.tables=metrics\,pid_metrics\,srt_metrics' --set config.resyncSubject=si.v1.legacy.bridge.resync.metrics \
  $IMG legacy-bridge 1.2.0-90965a9 --wait
```
**The five legacy-bridge releases run on four image tags**, one chart, by design: each release was installed when its mode was added
and was not upgraded afterwards (each cycle protected the soaked bridges, and every later image leaves the earlier modes unchanged).

| Release | Chart | Image tag | Mode |
|---|---|---|---|
| `legacy-bridge` | 0.1.0 | 1.0.0-6ac7878 | alarms |
| `legacy-bridge-scte35` | 0.2.1 | 1.1.1-33b9201 | scte35 |
| `legacy-bridge-metrics` | 0.3.0 | 1.2.0-90965a9 | metrics, pid_metrics, srt_metrics |
| `legacy-bridge-events` | 0.4.0 | 1.3.0-e4a44be | events (5.12) |
| `legacy-bridge-status` | 0.4.0 | 1.3.0-e4a44be | status (5.12) |

Git `HEAD` holds only chart 0.4.0 (app 1.3.0); chart 0.4.0 renders the alarms, scte35 and metrics releases like the older charts except labels and
`BRIDGE_VERSION`, so the commands above and in 5.12 install each release from `HEAD` with its own tag (the older chart versions are in git history:
`docs/release-1.0.md` section 2). A fresh install of all five from `HEAD` on one tag (`1.3.0-e4a44be`) has not been run: **UNVERIFIED**;
prefer the per-release tags above.

Settings worth knowing: `config.publishRecorded` of alarm-service (**default false**; it publishes
`si.v1.alarm.recorded`, which notification-service needs; the live release has it true:
`helm upgrade alarm-service deploy/alarm-service -n streaminsight-staging --reset-then-reuse-values --set config.publishRecorded=true`;
note the key is `config.publishRecorded`, a top-level `publishRecorded` is ignored), `config.idBase`
(1000000000, never lower after go-live), `config.ingestStart` (scte35, metrics: `first` replays retained stream
content on first start), `config.retentionDays` (30).

Verify:
```bash
kubectl -n streaminsight-staging get deploy alarm-service-api alarm-service-ingest scte35-service-api scte35-service-ingest metrics-service-api metrics-service-writer
# api 2/2 (HPA 2..6), ingest/writer 1/1
kubectl -n streaminsight-ingest get deploy | grep legacy-bridge        # legacy-bridge, legacy-bridge-scte35, legacy-bridge-metrics 1/1
kubectl -n streaminsight-staging get cronjob                           # metrics-service-rollup (*/5), metrics-service-partitions (*/15)
kubectl -n streaminsight-ingest port-forward deploy/legacy-bridge 8082:8080 &    # /status of the bridge (UNVERIFIED path /status)
```
```bash
$NATS stream info EVENTS | grep -E 'Messages|Subjects'     # message count grows as alarms/SCTE-35 rows appear in legacy-core
$NATS kv ls                                                  # SI_LEGACY_BRIDGE exists; its per-table keys appear after the first bridge pass (key names UNVERIFIED)
```
The bridges open legacy-core's SQLite read-only and **never** write to it (`mode=ro`, read-only mount). A second
bridge on the same KV key exits with code 1.

### 5.11 Source registry, probe gateway, probe worker, operator

Order per `docs/migration-plan.md` cycles 11, 12, 13. Prerequisites already done above: LiveSource and
ProbeRollout CRDs, the admission policy, PriorityClass `si-probe`, KV buckets, EVENTS subject, node labels.

```bash
# 1. source-registry (route off). Creates the follower in streaminsight-ingest and the Roles there;
#    mode=mirror: legacy-core stays authoritative, the follower projects its config.json into LiveSource CRs.
helm upgrade --install source-registry deploy/source-registry -n streaminsight-staging $IMG source-registry 1.0.2-d3772f8 \
  --set route.enabled=false --wait
# 2. probe-gateway (route off)
helm upgrade --install probe-gateway deploy/probe-gateway -n streaminsight-staging $IMG probe-gateway 1.1.0-a55ad0d \
  --set route.enabled=false --wait
# 3. media-catalog learns the in-use checkers (ts-analysis, probe-gateway)
helm upgrade media-catalog deploy/media-catalog -n streaminsight-ingest --reset-then-reuse-values \
  --set-json 'config.inUseUrls=["http://ts-analysis-api.streaminsight-ingest.svc.cluster.local","http://probe-gateway.streaminsight-staging.svc.cluster.local"]'
# 4. probe-worker shared objects: ServiceAccount, ConfigMap probe-worker-settings, DaemonSet probe-worker-node
helm upgrade --install probe-worker deploy/probe-worker -n streaminsight-ingest $IMG probe-worker 1.1.0-e077ac8 \
  --set appArmorUnconfined=true            # k3s value; false where not needed
kubectl -n streaminsight-ingest rollout status ds/probe-worker-node
# 5. source-controller (the operator) in staging; probes are created in streaminsight-ingest
helm upgrade --install source-controller deploy/source-controller -n streaminsight-staging $IMG source-controller 1.0.5-9cf1043 \
  --set probeImage=$REG/probe-worker:1.1.0-e077ac8 --set replicaCount=2 --wait
```
Verify:
```bash
kubectl -n streaminsight-ingest get livesources        # NAME SOURCE ENABLED ENGINE PHASE : empty on a clean install; one row per input of legacy-core's config.json
kubectl -n streaminsight-staging get deploy source-registry-api probe-gateway source-controller      # 2/2 each
kubectl -n streaminsight-ingest get deploy source-registry-follower    # 1/1
kubectl -n streaminsight-ingest get ds probe-worker-node               # DESIRED = nodes with the multicast or probe label
kubectl -n streaminsight-staging get lease                              # holder of source-controller lease = one operator pod
```
Notes:
- The `LiveSource` objects and their passphrase Secrets live in `streaminsight-ingest` (owner references cannot
  cross namespaces).
- Probe pods are created only by the operator from `LiveSource` objects. Never `kubectl apply` a probe pod.
- Source-controller default is `shadowDefault: true`: while a source has `streaminsight.io/engine: legacy`
  (every source today), a **shadow** probe still runs and publishes with `shadow=true`; consumers ignore shadow data.
- Optional hardening: source-controller `vap.enabled=true` (a ValidatingAdmissionPolicy limiting the pods the
  operator may create); not part of the default install, UNVERIFIED on a clean cluster.
- The follower refuses mass deletions (more than max(2, half of the CRs), or an empty file): release with
  `kubectl -n streaminsight-ingest annotate lease source-registry-follower streaminsight.io/allow-delete-count=<exact count>`.
- Secrets are **not encrypted at rest** unless you enable it on your cluster (open design question; k3s default).

### 5.12 Notification service, node-agent, health-service

```bash
# notification-service (2 replicas, one active through a Lease; route off; creates the EMPTY Secret si-notify-webhooks)
deploy/notification-service/db-init.sh
helm upgrade --install notification-service deploy/notification-service -n streaminsight-staging \
  $IMG notification-service 1.0.3-5527ae3 \
  -f deploy/site/notification-service.values.yaml --wait        # edit the file first: API server, pod and service CIDRs, time zone (0.1)
# bridges that feed it (status -> KV SOURCE_STATE, events -> si.v1.health.event). Need EVENTS to carry si.v1.health.> (5.4)
helm upgrade --install legacy-bridge-status deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-status.yaml \
  $IMG legacy-bridge 1.3.0-e4a44be --wait
helm upgrade --install legacy-bridge-events deploy/legacy-bridge -n streaminsight-ingest -f deploy/legacy-bridge/values-events.yaml \
  $IMG legacy-bridge 1.3.0-e4a44be --wait
# node-agent (hostNetwork DaemonSet, port 9479 on the node)
helm upgrade --install node-agent deploy/node-agent -n streaminsight-ingest $IMG node-agent 1.0.0-378807b -f deploy/site/node-agent.values.yaml
# health-service (2..4 replicas, HPA; event subject shadow until the switch)
deploy/health-service/db-init.sh
helm upgrade --install health-service deploy/health-service -n streaminsight-ingest $IMG health-service 1.0.1-6cb7613 \
  -f deploy/site/health-service.values.yaml --wait              # edit the file first: API server and node CIDRs, gateway namespace, time zone
```
Defaults that matter: notification-service starts with notifications **disabled**, no channels and no route;
health-service `config.eventSubject: shadow` (publishes to `si.v1.health.shadow.event`, which the notifier never
reads) and both routes off. Keep `networkPolicy.apiServerCidrs` set correctly or the services cannot reach the
Kubernetes API; this was checked on k3s (`docs/cycle10-deploy-notes.md`), other CNIs are UNVERIFIED.
On managed clusters set `nodeDisks: []` in `deploy/site/node-agent.values.yaml`. The three `deploy/site/*.values.yaml` files carry the reference
values unchanged (rendering with them is identical to the chart defaults); lists are therefore passed as files, not `--set`.

Verify:
```bash
kubectl -n streaminsight-staging get deploy notification-service          # 2/2
kubectl -n streaminsight-staging get secret si-notify-webhooks             # exists, empty (kept on uninstall)
kubectl -n streaminsight-ingest get ds node-agent                          # 1/1 per node
kubectl -n streaminsight-ingest get deploy health-service                  # 2..4 ready
$NATS kv ls ; $NATS kv status NODE_STATE      # NODE_STATE has one key per node, refreshed every 5 s
kubectl -n streaminsight-staging port-forward svc/notification-service 8083:80 &
curl -s localhost:8083/v1/notifications/status | jq '{status, leader, timezone}'      # status ok, one leader, timezone mode server
```
Known: leader election in notification-service and health-service takes 10-17 s after a leader pod is deleted;
`helm upgrade` of health-service drops a few requests (`docs/cycle15-deploy-notes.md` D4, D5).

### 5.13 Routes (strangler): turn on one at a time

After 5.1 to 5.12 the only route is legacy-core's catch-all, so the system behaves exactly like the monolith. A
route's backend is the new service; the more specific path beats `PathPrefix /`. Rule for **every** step: enable
the route, run the check, and on any doubt run the rollback command. Always use `--reset-then-reuse-values`.

Check for any route: `GW=...` and `si_curl` as in 5.7; `si_curl -s -D- -o /dev/null http://$GW/<path>` and look at the answer; the
cycle tests use an `X-Served-By` header (UNVERIFIED that it is set on a clean install).

Suggested order (dependencies from `docs/migration-plan.md` section 9; the first six were enabled on the
reference cluster in cycles 1 to 6 right after their tests passed):

| # | Release | Enable | Paths moved | Check | Rollback |
|---|---|---|---|---|---|
| 1 | web-ui | `helm upgrade web-ui deploy/web-ui -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true` | `/`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html` | `si_curl http://$GW/app.js` 200 | `--set route.enabled=false` (UI back on legacy-core) |
| 2 | pq-service | `... -n streaminsight-ingest --reset-then-reuse-values --set route.enabled=true` | `PathPrefix /api/pq` | `si_curl http://$GW/api/pq/...` 200 (UNVERIFIED exact path; see `tests/cycle2`) | `--set route.enabled=false` |
| 3 | media-batch | same | Exact `/api/media/align`, PathPrefix `/api/media/captions`, `/api/media/jobs`, Exact `/api/audio` | | `--set route.enabled=false` |
| 4 | media-inspector | same | `/api/media/{info,index,frame,metrics}`, `/api/media/proxy`, `/media/proxy` | | `--set route.enabled=false` |
| 5 | media-catalog | same | `/api/files`, `/api/upload`, `/api/capture/download`, `/api/capture/meta`, `DELETE /api/capture`, `/v1/files`, `/v1/uploads`. `POST /api/capture` stays with legacy-core (**needs method matching**) | `si_curl http://$GW/api/files`; a buffer capture must still reach legacy-core | `--set route.enabled=false` |
| 6 | ts-analysis | `--set route.enabled=true --set dbRoute.enabled=true` | `/api/analyze`, `/api/analyses`, `/api/analysis`, `/api/database` (interim) | | `--set route.enabled=false --set dbRoute.enabled=false` |
| 7 | scte35-service | `--set route.enabled=true` (staging ns) | `/api/scte35`, `/v1/scte35` | `si_curl http://$GW/api/scte35/facets` 200 | `--set route.enabled=false` |
| 8 | alarm-service | `--set route.enabled=true` | `/api/alarms`, `/v1/alarms` | `si_curl http://$GW/api/alarms/summary` | `--set route.enabled=false`. Enable only after a 24 h soak: there is no backfill, older ranges would show empty |
| 9 | metrics-service | `--set route.enabled=true`; history paths via `helm upgrade probe-gateway ... --set config.historyUrl=http://metrics-service-api.streaminsight-staging.svc` | `/api/metrics`, `/v1/metrics`; history through probe-gateway | `si_curl http://$GW/api/metrics` | `--set route.enabled=false` and `probe-gateway --set config.historyUrl=""` |
| 10 | source-registry **and** probe-gateway together | both `--set route.enabled=true` (staging ns) | registry: POST/DELETE `/api/streams`, `/api/inputs/export|import|apply`, `/v1/sources`; gateway: GET/HEAD `/api/streams/...`, POST `/api/capture`, `/api/capture/stop|trigger`, `/v1/probe` | add and list an input (6.3) | both `--set route.enabled=false` (legacy-core never stopped being authoritative) |
| 11 | notification-service | `--set route.enabled=true` | `/api/notifications`, `/v1/notifications` | `si_curl http://$GW/api/notifications` | `--set route.enabled=false` |
| 12 | health-service | see below | `/api/health`, `/api/interfaces`, `/api/status`, `/v1/health`, `/v1/interfaces`, `/v1/status`, `/v1/maintenance`; `/api/database` | | see below |

Steps 9 to 12 include conditions from the cycle documents:

- **health-service** (`docs/cycle15-health-service.md` section 12; this switch was **never executed**, the plan
  waits for a 24 h shadow comparison): (1) event switch: record legacy `events` `max(id)`, then
  `helm upgrade legacy-bridge-events ... --set replicaCount=0` and `POST /v1/health/settings {"event_subject":"live"}`
  on health-service; rollback is subject `shadow`, reset the bridge cursor, bridge `replicaCount=1`. (2) route:
  `helm upgrade health-service deploy/health-service -n streaminsight-ingest --reset-then-reuse-values --set route.enabled=true`;
  for `/api/database` enable `--set dbRoute.enabled=true` **first** (it ties with the older `ts-analysis-db` route and loses), then
  `helm upgrade ts-analysis ... --set dbRoute.enabled=false`. Rollback: re-enable `ts-analysis` `dbRoute` and disable health-service's routes.
  `docs/cycle15-implementation.md` warns that going live notifies once for a real NIC-down event.
  Cutover of the listed parity items (`rcvbuf_bytes`) was checked equal on the reference cluster.
- On a **clean cluster with nothing in legacy-core** none of these soak conditions can be measured: enable the
  routes after your own smoke test (section 7.1).
- Route state is a Helm value; `helm upgrade` without `--reset-then-reuse-values`
  or a `helm rollback` to an older revision can silently turn a route off or on (observed: `helm rollback
  alarm-service` to a revision with `route.enabled=false` also removes the route).
- **Never let Helm own and atomically roll back the standalone alarm-service HTTPRoute** (0.2 C). On the reference cluster that route exists
  outside the release. Row 8 above (`--set route.enabled=true`) is for a clean install, where the chart creates the route. Where a hand-made
  route already exists, do not enable it through Helm and do not `helm rollback` or `helm upgrade --atomic` the release: a failed atomic
  upgrade rolls back to the revision with `route.enabled=false` and removes the route. To hand the route to Helm deliberately: delete the standalone route,
  then `helm upgrade alarm-service ... --reset-then-reuse-values --set route.enabled=true` straight away (the path falls back to legacy-core for those seconds).

---

## 6. Configuration after install

### 6.1 Notification channels (Telegram, Teams, Slack)

Notifications are **globally disabled** (`enabled: false`) and have no channels after install. Webhook URLs and
Telegram bot tokens are stored **only** by the service, in Secret `si-notify-webhooks` (namespace
`streaminsight-staging`, one key per channel: `<channel id>.url` or `<channel id>.bot_token`); the Secret is
created empty by the chart with `helm.sh/resource-policy: keep` and is never put in values files or Postgres
(the settings document in PostgreSQL has `url`/`bot_token` removed). Never place a token in git.

Channel ids are exactly 8 lowercase alphanumeric characters (`[a-z0-9]{8}`); if you send none, the service
generates one (4 random bytes, hex).

Until the notification route is on (5.13 step 11), `/api/notifications` still reaches **legacy-core**, so
configure through the service directly:
```bash
kubectl -n streaminsight-staging port-forward svc/notification-service 8083:80 &
# 1. add a channel and a rule, keep the global switch off
curl -s -X POST localhost:8083/api/notifications -H 'Content-Type: application/json' -d '{
  "enabled": false, "instance_name": "my-site",
  "channels": [{"id":"ab12cd34","type":"telegram","name":"Ops","enabled":true,"bot_token":"<token>","chat_id":"<chat id>"}],
  "rules": [{"name":"P1 alarms","enabled":true,"channels":["ab12cd34"],"alarms":true,"priorities":[1],"input_state":true,"health":false}]
}'
# 2. send a test message to that channel only
curl -s -X POST localhost:8083/api/notifications/test -H 'Content-Type: application/json' -d '{"channel":{"id":"ab12cd34","type":"telegram","name":"Ops","chat_id":"<chat id>"}}'
# 3. only after the test arrived, switch the global flag on
curl -s -X POST localhost:8083/api/notifications -H 'Content-Type: application/json' -d '{ ...same document with "enabled": true ... }'
curl -s localhost:8083/v1/notifications/status | jq .           # status ok | degraded | failing, outbox, dead letters
```
Types are `telegram` (`bot_token` + `chat_id`, optional `thread_id`), `slack` (`url`, host must be Slack's
`/services/...` webhook), `teams` (`url`, Microsoft host). The request bodies were derived from
`src/streamscope/notify.py` (`normalise`, `normalise_channel`) and the cycle 10 documents; the **rule field
`priorities` value format and the existing-token behaviour on re-POST (an omitted `bot_token` keeps the stored
one) were not exercised here** (UNVERIFIED). A rule only fires when alarm-service runs with
`config.publishRecorded=true` (5.10). Dead letters: `GET /v1/notifications/dead-letter`,
`POST /v1/notifications/dead-letter/retry-all`. The UI's notification page talks to `/api/notifications`, so it
works once the route is on.

### 6.2 Timezone (runtime selectable)

The active display timezone for notification texts is a **runtime setting**, no restart: `utc`, `server`
(default; the zone in `config.serverTimezone`, `America/New_York` by default) or `zone:<IANA>`.
```bash
curl -s localhost:8083/v1/notifications/settings | jq .timezone
curl -s -X POST localhost:8083/v1/notifications/settings -H 'Content-Type: application/json' -d '{"timezone":"zone:Europe/Paris"}'
curl -s -X POST localhost:8083/v1/notifications/settings -H 'Content-Type: application/json' -d '{"timezone":"utc"}'
```
`timezone.effective` is the IANA name every other component should read; health-service follows the notifier's
setting (re-read every 5 min). `config.serverTimezone` in both charts is only the value behind the `server` mode:
set it in values for your site. The UI itself does not yet read the setting (documented as not implemented).
legacy-core still prints times in the node's zone.

### 6.3 Adding input sources (LiveSource)

Today legacy-core is authoritative, so inputs are added the way the monolith did, and the registry **mirrors**
them into `LiveSource` objects:

1. In the UI (Inputs), or `POST /api/streams` with JSON (required: `name`, `url`; scheme `udp://`, `rtp://`,
   `srt://`, `rist://`; id letters, digits, `-`, `_`). Example fields (from `config.example.json`): `id`,
   `name`, `url`, `interface`, `enabled`, `expected_bitrate_bps`, `bitrate_tolerance_percent`, `capture_seconds`.
   With the registry route on (5.13 step 10) the request is served by source-registry, which forwards it to
   legacy-core and returns `X-SI-Mirror: synced`.
2. Bulk: `GET /api/inputs/export`, `POST /api/inputs/import` (preview), `POST /api/inputs/apply`.
3. The follower projects the change into a CR within about 0.5 s:
   ```bash
   kubectl -n streaminsight-ingest get livesources              # ENGINE legacy, PHASE Running once the probe pod runs
   kubectl -n streaminsight-ingest get pod -l app.kubernetes.io/name=probe-worker
   ```
4. For a **multicast** input `interface` must equal the value of node label `streaminsight.io/if-media`,
   otherwise the CR reports `Unschedulable`. SRT/RIST passphrases become Secrets named like the CR.
5. Fields of a `LiveSource` (required): `sourceId`, `displayName`, `url`, `interface`, `enabled`, `position`,
   `captureSeconds`, `expectedBitrateBps`, `limits`, `link` (`kubectl explain livesource.spec`). Do not write them
   by hand while registry mode is `mirror`: the follower mirrors legacy's `config.json`.
6. Making a probe the authoritative engine for one source is `kubectl -n streaminsight-ingest annotate livesource <cr>
   streaminsight.io/engine=probe` (revert with `=legacy --overwrite`); cycle 12 flipped two real inputs and
   restored them. The **full per-source cutover procedure** (disable the legacy input, enable the CR, record
   ownership) belongs to cycle 16 and is not written down: UNVERIFIED.
7. Operator tuning without redeploying probes: `ProbeRollout` named `default` in `streaminsight-ingest` sets the
   probe image and the pace of a rollout (a leftover test object exists on the reference cluster).
8. Listener inputs (SRT/RIST listener, unicast UDP push) need a node labelled `streaminsight.io/listener=true`;
   the address becomes `<node ip>:<port from 20000-29999>`. Untested on real nodes.

### 6.4 Retention

| Data | Setting | Default |
|---|---|---|
| alarms, scte35, ts-analysis, health | `config.retentionDays` of each chart | 30 (must equal `retention_days` in legacy-core's config, `/api/status`) |
| metrics raw 1 s rows | `config.rawRetentionHours` (metrics-service) | 192 (8 days); windows beyond are answered from 1 min rollups (`X-SI-Approximate: rollup-1m`) |
| metrics rollups | `config.retentionDays` | 30 |
| NATS `TELEMETRY` / `EVENTS` | `deploy/platform/nats/streams.yaml` (`--max-age`, `--max-bytes`) | 2 h / 2 GiB, 7 d / 768 MiB; keep the total below JetStream `maxSize` (3 GiB) |
| legacy-core retention | `config.base.retention_days` | 30 |
| captures, uploads, proxy MP4s, PQ results | no automatic expiry | monitor the PVCs (alert at 80 %); proxy MP4s are never deleted by the application |

---

## 7. Operations

### 7.1 Smoke tests after install

```bash
GW=$(kubectl -n streaminsight-staging get gateway streaminsight -o jsonpath='{.status.addresses[0].value}')
si_curl() { curl -H "Host: $GW_HOST" "$@"; }     # the listener answers only its hostname (0.1); use http://$GW_HOST/ when DNS resolves it
si_curl -s -o /dev/null -w 'ui %{http_code}\n'      http://$GW/                         # 200
si_curl -s -o /dev/null -w 'health %{http_code}\n'  http://$GW/api/health               # 200
si_curl -s http://$GW/api/status | jq '.streams | length'                                # number of configured inputs
kubectl get pods -A | grep -E 'streaminsight|keda|cnpg' | grep -v -E 'Running|Completed'   # nothing
kubectl -n streaminsight-data get cluster.postgresql.cnpg.io si-pg                     # Cluster in healthy state
kubectl -n streaminsight-ingest get livesources                                         # all Running (or empty)
kubectl -n streaminsight-ingest get scaledjob                                           # READY True
$NATS stream ls ; $NATS kv ls
kubectl -n streaminsight-staging get hpa                                                # TARGETS filled (metrics-server works)
```
After adding one input: `si_curl -s http://$GW/api/streams/<id>/thumbnail -o t.jpg` (JPEG, via probe-gateway or legacy-core),
the UI shows the bitrate graph, and `$NATS stream info TELEMETRY` message count increases.
Per-cycle acceptance suites: `tests/cycle<N>/run-all.sh` (see each folder; several create scratch namespaces
`si-c<N>-scratch`, send synthetic events into the shared `EVENTS` stream and need approvals): use a test cluster.

### 7.2 Upgrade procedure

```bash
helm upgrade <release> deploy/<chart> -n <ns> --reset-then-reuse-values --set image.tag=<new-tag>      # image from the registry you use; never plain --reuse-values (0.2 B)
kubectl -n <ns> rollout status deploy/<name>
helm history <release> -n <ns>
```
- Preview first: `helm upgrade ... --dry-run=server` and diff against `helm get manifest`. Cycle 15 compared the
  rendered manifest to the live one before each upgrade (only image lines should differ).
- Order for coupled services: platform first (CRDs with `kubectl apply --server-side`, NATS streams with the
  bootstrap job or `nats stream edit`), then the data owner, then consumers. Examples in the cycle READMEs:
  ts-analysis 1.1.0 needs scte35-service live before enabling `config.dbOwners`; media-catalog `inUseUrls`
  must drop probe-gateway before probe-gateway is rolled back to 1.0.0; probe-worker image change goes through
  `ProbeRollout.spec.image`.
- Migrations are additive and run as the pre-upgrade hook Job; they are idempotent.
- Releases with leader election (`notification-service`, `health-service`, `source-controller`) take 8-17 s to hand over.
- Rolling updates of health-service can drop a few requests (no lame-duck period).
- Never `helm upgrade` an old bridge release (`legacy-bridge`, `-scte35`, `-metrics`) to a newer chart just because
  one exists: the plan notes soak results for each.
- Image tags are immutable in ECR: a fix is a new tag.

### 7.3 Rollback

- Pods: `helm rollback <release> <revision> -n <ns>`. Check `helm get values <release> -n <ns>` afterwards: the
  rolled-back revision also restores that revision's `route.enabled`.
- Traffic only: `helm upgrade <release> deploy/<chart> -n <ns> --reset-then-reuse-values --set route.enabled=false`
  (legacy-core never stopped serving, so the path returns to it at once).
- Probes: revert `ProbeRollout.spec.image` (operator rolls back paced), or flip a source engine annotation back to `legacy`.
- Stop an operator without losing pods: `helm upgrade source-controller ... --set replicaCount=0` (existing probe
  pods keep running; no one reconciles them).
- Database or role removal is data deletion: not part of any rollback.

### 7.4 Backup and restore of PostgreSQL

Backups are **optional** and not installed by default. Two options are in `deploy/platform/cnpg/backup/`; superuser access is disabled
(`enableSuperuserAccess: false`), so both go through the service roles or the operator.

- **Logical dumps (`pgdump-cronjobs.yaml.tmpl`, no operator feature or object store needed).** One CronJob per namespace (02:15 ingest, 02:30
  staging) runs `pg_dump -Fc` with each service's own app Secret (`<service>-db`, key `uri`, never printed) into a RWX PVC `pg-dumps`
  and prunes after 14 days. Written but **not run** (UNVERIFIED). Apply with your RWX class, or set `INSTALL_PGDUMP_CRONJOBS=true` for `install.sh`:
  ```bash
  sed -e 's|__RWX_STORAGE_CLASS__|<rwx class>|' -e 's|__SIZE__|20Gi|' deploy/platform/cnpg/backup/pgdump-cronjobs.yaml.tmpl | kubectl apply -f -
  kubectl -n streaminsight-ingest create job --from=cronjob/pg-dump pg-dump-now      # test run
  kubectl -n streaminsight-ingest logs job/pg-dump-now                               # "dumped pq", "dumped mediabatch", ...
  ```
  Copy the PVC contents off the cluster: a dump on the same storage is not disaster recovery. Restore one database into the empty one that
  `db-init.sh` created: `pg_restore -d "$URI" --clean --if-exists --no-owner /dumps/<db>-<stamp>.dump` from a pod that mounts the PVC and has the
  `uri` Secret as `URI`.
- **Operator-managed physical backup with WAL archiving (`scheduledbackup.example.yaml`, example only, UNVERIFIED).** CloudNativePG
  barman-cloud plugin: an `ObjectStore` (bucket, endpoint and credentials are **site-specific**), a `ScheduledBackup` and the `plugins:` entry on
  Cluster `si-pg`; point-in-time recovery and restore into a new Cluster with `bootstrap.recovery`. Needs the plugin and cert-manager
  (cert-manager is installed on the reference cluster for this kind of use, but nothing else in StreamInsight needs it). Volume snapshots need
  a snapshot-capable CSI class (local-path has none).
- **Configuration is the only thing the migration plan protects:** `kubectl -n streaminsight-ingest get livesources -o yaml`
  and the passphrase Secrets (label `streaminsight.io/component=source-passphrase`), Secret `si-notify-webhooks`,
  and legacy-core's `config.json` on `legacy-core-data`. Back them up with your normal secret handling. The
  history (alarms, SCTE-35, metrics, analyses) has no replay source: there is no backfill.
- Also back up `legacy-core-data` (SQLite and `config.json`) and `si-media` (captures, uploads) at storage level, and the role Secrets
  (`<role>-db-credentials`): a restored cluster needs the same passwords or fresh `db-init.sh` runs.

### 7.5 Full teardown

Order matters: stop the writers that would recreate things, then data, then platform. This sequence was derived
from the charts and the cycle notes; it was **not executed end to end** (UNVERIFIED). Take backups first (7.4).

1. Traffic: `helm upgrade <release> ... --set route.enabled=false` for every enabled route, or just uninstall the charts (routes are chart objects).
2. Stop reconcilers: `helm uninstall source-registry -n streaminsight-staging` (stops the follower so CRs are not recreated), then
   `kubectl -n streaminsight-ingest delete livesources --all` while the operator still runs (it removes the probe pods),
   then `helm uninstall source-controller -n streaminsight-staging`, `helm uninstall probe-worker -n streaminsight-ingest`,
   `helm uninstall probe-gateway -n streaminsight-staging`. Check `kubectl -n streaminsight-ingest get pods` shows no `probe-*` pods
   (finalizer behaviour when the operator is already gone is UNVERIFIED).
3. Consumers and producers: `health-service`, `node-agent`, `notification-service` (Secret `si-notify-webhooks` is kept: delete it by hand),
   the five `legacy-bridge*` releases, `alarm-service`, `scte35-service`, `metrics-service`, `ts-analysis`, `media-catalog`,
   `media-inspector`, `media-batch`, `pq-service`, `web-ui`, then `legacy-core`.
4. Namespace leftovers: `kubectl -n streaminsight-ingest delete job,pod -l app.kubernetes.io/part-of=streaminsight` (finished KEDA jobs, `si-media-init`).
5. Databases: `kubectl -n streaminsight-data delete database.postgresql.cnpg.io --all` (this drops nothing by default
   unless the Database CR has `databaseReclaimPolicy: delete`; check), delete the app Secrets
   (`*-db` in staging and ingest, `*-db-credentials` in `streaminsight-data`), then `kubectl -n streaminsight-data delete cluster.postgresql.cnpg.io si-pg`.
6. NATS: `helm uninstall nats -n streaminsight-data` (the PVC `nats-js-nats-0` and all stream data remain until deleted).
7. Platform: `helm uninstall keda -n keda`, `helm uninstall cnpg -n cnpg-system`,
   `kubectl delete validatingadmissionpolicybinding,validatingadmissionpolicy si-source-secrets-guard`,
   `kubectl delete crd livesources.streaminsight.io proberollouts.streaminsight.io` (deletes any remaining CRs),
   `kubectl delete priorityclass si-probe`, `kubectl -n streaminsight-staging delete gateway streaminsight`; on k3s
   revert `deploy/platform/gateway/traefik-config.yaml` (`kubectl delete -f` that HelmChartConfig; k3s redeploys Traefik).
8. PVCs (the data!), after confirming backups: the chart PVCs of `legacy-core-data`, `media-batch-data`,
   `media-inspector-cache` and `pq-service-results` have `helm.sh/resource-policy: keep` and **survive `helm uninstall`**.
   Delete explicitly. `reclaimPolicy` is `Delete` for both `nfs` and `local-path`, so deleting the PVC deletes the data.
9. Optional objects, if you installed them: `kubectl -n streaminsight-ingest delete cronjob,pvc pg-dump pg-dumps` (and in staging), `kubectl delete -f` the rendered `ecr-refresh` manifest, the `ecr-pull` secrets.
10. Namespaces: `kubectl delete -f deploy/namespaces.yaml`. Node labels, sysctl and kubelet settings are not removed.

What the PVCs hold:

| PVC (namespace) | Class | Contents |
|---|---|---|
| `si-pg-1`, `si-pg-1-wal` (data) | local-path | all PostgreSQL databases |
| `nats-js-nats-0` (data) | local-path | JetStream streams `EVENTS`, `TELEMETRY` and the KV buckets |
| `legacy-core-data` (ingest) | local-path, RWO | legacy-core SQLite (alarms, metrics history, SCTE-35, config), `config.json` with inputs and passphrases, cache |
| `si-media` (ingest) | nfs, RWX | captures, uploads, pq references/outputs, `.staging` (tus partials) |
| `media-batch-data` (ingest) | nfs | alignment/caption results and caches |
| `media-inspector-cache` (ingest) | nfs | indexes, HDR data, proxy MP4s |
| `pq-service-results` (ingest) | nfs | picture-quality result files |

---

## 8. Known limitations and open items

### 8.1 From the migration plan and cycle documents

- **Legacy-core is still in the loop.** Cycle 16 (legacy retirement) has not been done: legacy-core remains
  authoritative for input configuration, bridges tail its SQLite, health and metrics have legacy fallbacks.
  Routes for `metrics-service`, `source-registry`, `probe-gateway`, `notification-service` and
  `health-service` are off on the reference cluster; `scte35-service` is on. The `alarm-service` HTTPRoute exists standalone, outside
  its Helm release (the release values say `route.enabled: false`): `helm get values` is not a complete record of route state, check with
  `kubectl get httproute -A` and see 0.2 C.
- **No history backfill** (user decision for alarms, SCTE-35, metrics, and the plan's cutover is configuration
  only): the services hold data from the bridge's first start. SCTE-35 backfill was explicitly declined.
- **health-service polls pods, nodes and LiveSources with a LIST every 5 s per replica**, not a watch. The cost at
  2,000 and 5,000 pods was a planned measurement of the cycle 14 benchmark (decision rule: switch to watch
  informers above 1 core of k3s CPU, p99 above 1 s or RSS above 400 MiB); the result is not recorded in the
  files read for this guide.
- **PostgreSQL connection caps**: notification-service and health-service (pools of 5 per pod) and, since release 1.0 (2026-11-15), alarm-service
  and metrics-service 1.1.2 (hard caps of 3 per pod) have them; the other six DB services (catalog, scte35, analysis, pq, media-batch,
  media-inspector) have no caps and `max_connections` is 100 (peak 43 before the 1.1.2 roll-out). The earlier notification-service 1.0.2
  exhausted the server's connections (fixed in 1.0.3).
  Server-side `connectionLimit` per role is not applied by `db-init.sh`.
- **Listener-host class is untested** on a real node (no node labelled `streaminsight.io/listener=true`; cycle 13 G13
  part 2 not run). SRT/RIST listener and unicast UDP inputs are therefore unproven.
- **Multi-node is untested.** The plan allows it and defers it; cycle 14 multi-node follow-up and the two-node
  benchmark were not run; `relocate.enabled` is false; PostgreSQL has 1 instance and NATS 1 replica; k3s datastore is SQLite.
  The RWO `legacy-core-data` pins the SQLite readers to one node.
- **No authentication.** Network isolation only; the `DELETE /api/database` endpoint is destructive and unauthenticated
  (health-service and the interim ts-analysis facade). Secrets are not encrypted at rest on k3s by default.
- **Probe resource model over-provisions some sources** (F-15 in cycle 13: SPORTS1-VVC memory request +51 %).
- Open cycle 11 items: legacy returns no response for four malformed request shapes (registry answers 503, a 400 would be right);
  shadow mismatch counter false positive for busy recording inputs; the mass-delete release annotation of the follower
  takes effect at its next pass (up to 300 s).
- Open cycle 15 items: lease release on SIGTERM fixed in 1.0.1 and source-controller 1.0.5; `/api/status`
  parity item `rcvbuf_bytes` checked equal; the event switch and the route switch (G17) were never run.
- Staging uses AppArmor `Unconfined` in four namespaces (k3s workaround); a custom profile is a later hardening item. The node-wide denials and
  the failover risk are described in 0.2 A.
- Operators leave artefacts on the reference cluster that a clean install does not have: scratch namespaces `si-c14-*`, benchmark
  fake nodes `c14-kwok-*`, database `c14*` roles, a `ProbeRollout default` object, shadow fixture pods from cycle 12.

### 8.2 Gaps found while writing this guide

Status after the release-gaps work (every item verified against the repository first):

| Gap | Status |
|---|---|
| `streams.yaml` lacked `si.v1.health.>` on `EVENTS` and KV `NODE_STATE` | **Fixed** (5.4); names checked against the services |
| `install.sh` did not apply the `proberollouts` CRD or the PriorityClass | **Fixed**, applied in order before any chart (5.1, 5.5) |
| No NFS StorageClass manifest; CSIDriver `fsGroupPolicy` fix undocumented as script | **Fixed**: template and script in `deploy/platform/storage/`; RWX consumers listed (2.3). The csi-driver-nfs chart install is UNVERIFIED |
| No PostgreSQL backup | **Added, optional** (7.4); neither option was run |
| Managed-role password Secrets missing on a clean cluster | **Fixed**: `create-role-secrets.sh` (5.5) |
| pq-service `db-init.sh` hard-coded `pq-db` | **Fixed**: `APP_SECRET` (default `pq-db`); the chart already read `database.secretName` |
| No `imagePullSecrets` in the charts | **Fixed** (values `imagePullSecrets`, default `[]`, identical render when empty); ECR refresh CronJob template (4.3, UNVERIFIED) |
| Five bridge releases on four tags undocumented | **Documented** (5.10, `docs/release-1.0.md`) |
| `/healthz` named as a gateway check | **Fixed**: `/api/health` (5.7, `deploy/README.md`, web-ui values comment) |
| Site values hard-coded | **Centralised**: `site.env`, `deploy/site/*.values.yaml`, table 0.1; gateway hostname added |
| `install.sh` k3s-shaped; AppArmor block could not be removed | **Fixed**: k3s steps only when the `HelmChartConfig` CRD exists; `APPARMOR_UNCONFINED!=true` now removes `podSecurityContext` |

Still open (not resolvable from the repository):

- `deploy/kaniko/build.sh` and `create-aws-secret.sh` only target ECR in `us-east-1`; all service Dockerfiles default `BASE_IMAGE`
  to the reference ECR digest; no Docker build script exists; no image mirroring script existed (4.2 supplies one).
- Alternative Gateway controllers (method matching), Helm 3, Kubernetes older than 1.30, and non-k3s CNIs for the NetworkPolicies were never tested.
- A second node, multi-node RWO pinning of the SQLite readers, and EKS-style storage were never tested (2.3).
- The `tests/cycle*/common.sh` scripts default `GATEWAY_URL` to the node IP; with the hostname listener they need `GATEWAY_URL=http://<hostname>`.
- The full per-source engine cutover procedure and cycle 16 are not documented.
- `legacy-core` on a clean cluster with `media.claimName=si-media` from the first install is not the order the reference cluster used.
- No clean-cluster install of this guide has been executed end to end; the AppArmor custom-profile options (0.2 A) are untested.
- Expected outputs in this guide come from the reference cluster; a clean install has an empty `livesources` list, empty EVENTS/TELEMETRY streams and no alarms.

### 8.3 Troubleshooting

| Symptom | Likely cause | Check or fix |
|---|---|---|
| Pod `Pending` for a multicast input, CR `Unschedulable` | no node with `streaminsight.io/multicast=true` and `streaminsight.io/if-media=<interface>` | `kubectl get node --show-labels`; `kubectl -n streaminsight-ingest describe livesource <name>` |
| PVC `Pending` | no default StorageClass or no RWX provisioner | `kubectl get sc` (exactly one default); NFS CSI pods in `kube-system` |
| PostgreSQL pod stuck in `Init` with `applyFSGroup failed ... permission denied` | CSIDriver `fsGroupPolicy` not `None` on NFS | 2.3 |
| PostgreSQL crash loop `could not signal for checkpoint: Permission denied` | AppArmor default profile (k3s / Ubuntu 26.04) | `podSecurityContext.appArmorProfile: Unconfined` in `cnpg/cluster.yaml`; `dmesg | grep apparmor` on the node |
| non-root pods cannot write on NFS (`cache.mkdir`, `Permission denied`) | StorageClass lacks `mountPermissions: "0777"` or share not world-writable; `si-media-init` Job did not run first | 2.3, 5.6 |
| Packet drops on a probe | `net.core.rmem_max` below 134217728 | node sysctl (2.4) |
| Pods refused at about 110 per node | `max-pods` not raised | 2.4 |
| `ImagePullBackOff` | registry unreachable, wrong `image.repository`, ECR token expired (12 h) | `kubectl describe pod`; 4.2 or 4.3 |
| `helm install` fails in the migrate hook with Secret not found | `db-init.sh` not run, or Secret name differs from `database.secretName` | 5.8 |
| `helm upgrade` fails with a server-side apply conflict on a ScaledJob | `requests.cpu` written as a bare number (KEDA owns the string) | quote CPU values; use `--reset-then-reuse-values`; rolling back to a pre-fix revision needs `--force-conflicts` (pq-service) |
| A number such as `1000000` renders as `1e+06` and a migrate Job crashes | integer rendered as float by Helm | keep plain digits; charts `| int64 | quote`; fixed in current charts |
| UI works but `/api/...` returns 404 or hangs on a new route | HTTPRoute not Accepted, or controller lacks method matching | `kubectl get httproute -A`; `kubectl describe httproute <name>` |
| Upload of a very large file hangs or is cut | gateway read/write timeout (Traefik default 60 s) | `traefik-config.yaml`; for other controllers disable timeouts. Do not attach a body-size middleware |
| `kubectl get livesources` empty although legacy-core has inputs | source-registry follower not running or mass-delete guard | `kubectl -n streaminsight-ingest logs deploy/source-registry-follower`; the Lease annotation in 5.11 |
| Notifications never arrive | global `enabled` false, no rule, alarm-service `publishRecorded` false, or the notifier is not leader | 6.1; `curl .../v1/notifications/status`; 5.10 |
| `si.v1.health.*` messages refused or nothing in `EVENTS` | `EVENTS` lacks subject `si.v1.health.>` | 5.4 |
| health-service reports no nodes | `NODE_STATE` bucket missing or node-agent not running | 5.4, 5.12 |
| PostgreSQL error `remaining connection slots are reserved` | too many service connections (max 100) | find the service with `pg_stat_activity` grouped by `application_name`; scale down the offender |
| Bridges restart with exit 1 | a second bridge on the same KV key | one release per table set (5.10) |
| Kaniko build ends with `too many open files` after success | harmless fsnotify message | trust Job status and the registry digest |
| `curl http://<gateway ip>/` returns 404 from the controller while the pods are healthy | the listener is bound to a hostname (0.1 row 1) and the request had another Host | `curl -H "Host: $GW_HOST" ...` or DNS for the hostname; `kubectl -n streaminsight-staging get gateway streaminsight -o yaml` |
| `ImagePullBackOff` `no basic auth credentials` after about 12 h | ECR token in `ecr-pull` expired | 4.3 step 2 |
| PostgreSQL pod does not shut down, `Permission denied` on signals, `apparmor="DENIED"` in `dmesg` | containerd default AppArmor profile (0.2 A) | `APPARMOR_UNCONFINED=true`, the options in 0.2 A |
| Cluster `si-pg` never Ready, managed-role errors | role password Secrets missing | `deploy/platform/cnpg/create-role-secrets.sh` (5.5) |
