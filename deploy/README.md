# StreamInsight: deployment guide

How to prepare the k3s cluster and deploy the StreamInsight services (the microservice
migration of the `streamscope` monolith). The architecture, service list and extraction order are
in [`docs/migration-plan.md`](../docs/migration-plan.md); this file covers prerequisites and the
deploy procedure only.

> **Building?** Images are built from the current files under one product version: see [`AGENTS.md`](../AGENTS.md) (`./si build`, or
> `./si context <name>` + `deploy/kaniko/build.sh`). Per-service sections below were written when each service was built from a pinned "baseline"
> commit: their `BASELINE=<sha>` settings and per-service version numbers are history and no longer have any effect.
>
> **Installing?** Use [`docs/install-guide-k8s.md`](../docs/install-guide-k8s.md) (clean install, legacy-free profile, release 1.5):
> prerequisites, site values (`deploy/platform/site.env`, `deploy/site/`), image access, install order and checks. For the monolith as a
> Docker container see [`docs/install-guide-docker.md`](../docs/install-guide-docker.md). This file is the **per-service reference**: what each
> chart deploys, its settings, and the cycle-by-cycle notes of how it was introduced (history: sections are written in the order the cycles ran,
> and statements about "not yet applied" or "until cycle N" describe that moment, not today).
> The release set is in [`docs/release-1.0.md`](../docs/release-1.0.md). Through the gateway the application health check is **`/api/health`**
> (`/healthz` is a pod liveness path that the gateway does not serve: it returns 404). The Gateway listener is bound to a hostname
> (`GATEWAY_HOSTNAME` in `deploy/platform/site.env`, reference `streaminsight.example.org`): use that name or send it as the Host header.
>
> **Current state (2026-11-26).** The reference cluster has cycles 0 to 33 deployed with the legacy-free profile (no `legacy-core`, no
> `legacy-bridge`), release 1.5 manifest `deploy/release/release-1.5.env` (it carries the tags of releases 1.5 to 1.8). Design documents are
> in `docs/design/`; per-cycle implementation notes, test results and deploy notes were removed and live in the git tag `archive/cycles-0-25`
> (`git show archive/cycles-0-25:docs/<file>`). Sections below that mention `legacy-core` or the strangler routes describe the retired legacy
> profile (`deploy/si-release.sh` still supports it).
>
> `deploy/si-release.sh` installs the legacy-free profile from the public Docker Hub images by default (`SI_REGISTRY`, `SITE_DIR`, `PROFILE`: see its header).
> The old migration profile needs `PROFILE=strangler` and `SI_REGISTRY` pointing at a registry that has the `legacy-core` and `legacy-bridge` images.

## 1. Environments

| Item | Value |
|---|---|
| Monolith (production, **read-only**) | `http://192.0.2.159/`, `ssh root@192.0.2.159`. Inspect only; never change anything. |
| Kubernetes | k3s, single node `tsanalyzer` (`192.0.2.105`), Kubernetes v1.36.5+k3s1 |
| Node SSH | `ssh rulianov@192.0.2.105` |
| Registry | AWS ECR private, `us-east-1` |
| Image build | Kaniko jobs inside the cluster (not local `docker build`) |
| Namespaces | `streaminsight-staging` (PSA baseline), `streaminsight-ingest` (PSA privileged, hostNetwork probes), `streaminsight-build` (PSA privileged, Kaniko builds), `streaminsight-data` (PSA privileged: PostgreSQL and NATS, which need `appArmorProfile: Unconfined` on k3s/Ubuntu 26.04) |
| Platform addresses | PostgreSQL `si-pg-rw.streaminsight-data.svc:5432`, NATS `nats.streaminsight-data.svc:4222` (monitor 8222) |

## 2. Prerequisites

### 2.1 Workstation

- `kubectl` (v1.36 client), `helm` 3, `aws` CLI v2 with an existing profile that can push to ECR
  in `us-east-1`. Do not put credentials in the repository.
- Kubeconfig for k3s. Always pass it explicitly and never print it:
  ```bash
  export KUBECONFIG=$HOME/.kube/k3s.yaml
  kubectl get nodes
  ```
- SSH access to `rulianov@192.0.2.105` with sudo rights (needed for the node settings below).

### 2.2 Cluster node settings

Status as of 2026-11-01 (reference cluster; for a new cluster see `docs/install-guide-k8s.md` section 3.2). Re-check these before changing the node.

| # | Requirement | Status | Check |
|---|---|---|---|
| 1 | `nfs` is the only default StorageClass (`local-path` default annotation removed) | done | `kubectl get sc` |
| 2 | Kubelet `max-pods=250` (`kubelet-arg` in `/etc/rancher/k3s/config.yaml`, then restart k3s) | done | `kubectl get node -o jsonpath='{.items[0].status.allocatable.pods}'` returns `250` |
| 3 | `net.core.rmem_max=134217728` persisted in `/etc/sysctl.d/` (probes ask for 128 MiB receive buffers) | done | `ssh rulianov@192.0.2.105 sysctl net.core.rmem_max` |
| 4 | Node labels `streaminsight.io/multicast=true` and `streaminsight.io/if-media=bond0` | done | `kubectl get node --show-labels` |
| 5 | Label `streaminsight.io/listener=true` | not needed yet; apply when the first SRT/RIST listener input is added | |
| 6 | `nfs` StorageClass has `parameters.mountPermissions: "0777"` and CSIDriver `nfs.csi.k8s.io` has `fsGroupPolicy: None` (immutable: delete and recreate the CSIDriver keeping its Helm annotations/labels; see `deploy/platform/README-storage.md`) | done | `kubectl get csidriver nfs.csi.k8s.io -o jsonpath='{.spec.fsGroupPolicy}'` returns `None` |

Commands for the items that need sudo on the node:

```bash
# kubelet pod limit (add under the existing kubelet-arg list), then restart
sudo sed -i '/^kubelet-arg:/a\  - "max-pods=250"' /etc/rancher/k3s/config.yaml
sudo systemctl restart k3s

# UDP receive buffer ceiling
echo 'net.core.rmem_max=134217728' | sudo tee /etc/sysctl.d/90-streaminsight.conf
sudo sysctl --system
```

```bash
# labels
kubectl label node tsanalyzer streaminsight.io/multicast=true streaminsight.io/if-media=bond0 --overwrite
kubectl patch sc local-path -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"false"}}}'
```

### 2.3 Network and storage

- **Multicast:** the node must receive the production multicast groups on `bond0`
  (`203.0.113.28/29`). Cycle 0 verifies IGMP joins, per-group reception and the link speed.
  Plan for a 10 GbE media link at full density (235 inputs at 20 Mb/s is about 4.7 Gb/s).
- **SRT sources:** staging uses the same SRT sources as production (they accept multiple
  connections), so no separate feeds are needed.
- **NFS:** the `nfs` StorageClass (provisioner `nfs.csi.k8s.io`) backs all shared data (media,
  captures, PQ files) as RWX volumes. The node root disk is 54 GB with about 37 GB free, so do not
  put media on it.
- **Local-disk fallback:** PostgreSQL and NATS may use a local StorageClass only if NFS commit
  latency is above 20 ms p99 (measured in cycle 0). About 22 GB is usable, which is enough for the
  migration and up to about 100 sources (plan section 6.4).
- **No authentication:** the services have none, so expose the gateway only on the management
  network. NetworkPolicies restrict traffic inside the cluster.

### 2.4 Platform components *(planned, installed in cycle 0 from `deploy/platform/`)*

| Component | Notes |
|---|---|
| CloudNativePG | One PostgreSQL cluster, one database per service |
| NATS JetStream | Helm chart, 1 replica on a single node; telemetry retention 2 h, capped at 2 GiB (4 Gi volume) |
| KEDA | Scales batch job workers and the metrics writer (not probes) |
| Gateway API + Traefik | Traefik ships with k3s; each cycle moves `HTTPRoute` paths from the monolith to the new service. The 50 GiB upload body limit is set in Traefik config |
| Kaniko (community fork) | `osscontainertools/kaniko`, pinned by digest and mirrored into ECR |

### 2.5 Registry access

- Images are tagged `<account-id>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/<service>:<semver>-<sha7>`.
  One ECR repository per service, immutable tags.
- Use the existing aws CLI profile. ECR login tokens are short-lived, so the cluster refreshes its
  pull credential with a CronJob or the k3s credential provider (already configured through
  `image-credential-provider-*` in `/etc/rancher/k3s/config.yaml`).

## 3. Repository layout *(planned)*

```
services/<name>/        VERSION, Dockerfile, pyproject.toml, src/, tests/, api/, CHANGELOG.md
libs/si-analysis/ libs/si-storage/ libs/si-common/
deploy/platform/        cnpg, nats, keda, gateway, storage notes
deploy/<name>/          Helm chart per service (source-controller includes crds/)
```

## 4. Deploying a service

Each service goes through the same cycle: architect, coder, tester (code), deployer, tester
(cluster). Start the next service only after the cluster tester reports a pass.

### 4.1 Build and push the image (Kaniko, in the cluster)

1. Make sure the ECR repository exists (once per service):
   ```bash
   aws ecr create-repository --repository-name streaminsight/<service> \
     --image-tag-mutability IMMUTABLE --region us-east-1
   ```
2. Run the Kaniko build as a Kubernetes Job in `streaminsight-build`, with the service directory
   as the build context and the tag from section 2.5 as the destination. The deployer agent keeps
   the Job manifest; do not build with local `docker build`.
3. Check the pushed tag:
   ```bash
   aws ecr describe-images --repository-name streaminsight/<service> --region us-east-1
   ```

### 4.2 Deploy with Helm

```bash
helm upgrade --install <service> deploy/<service> \
  --namespace streaminsight-staging \
  --set image.tag=<semver>-<sha7>
kubectl -n streaminsight-staging rollout status deploy/<service>
```

Conventions:

- Stateless services use `RollingUpdate` with `maxUnavailable: 0`, `maxSurge: 1`.
- Readiness checks database and NATS connectivity; liveness uses `/healthz`.
- Secrets (database and NATS credentials, passphrases, webhook URLs) live in Kubernetes Secrets,
  never in values files.
- Live-source probe pods are created only by the source-controller operator from `LiveSource`
  resources (one pod per input). Never `kubectl apply` a probe pod by hand.

### 4.3 Switch traffic (strangler)

Move the service's paths from the legacy monolith copy (`legacy-core`) to the new service by
editing its `HTTPRoute`. The monolith stays in place until the final cutover cycle.

### 4.4 Verify and roll back

- Verify: the tester runs the parity harness (replays legacy requests against both and diffs the
  JSON) and the cycle's acceptance criteria in `docs/migration-plan.md`.
- Roll back a service: `helm rollback <service>` or `kubectl rollout undo`.
- Roll back a traffic switch: point the `HTTPRoute` back at `legacy-core`.
- Roll back probes: revert `ProbeRollout.image`.

## 5. Deployment order

Follow the cycles in `docs/migration-plan.md` section 9:

0. Platform foundation and `legacy-core` (the unmodified monolith in staging)
1. web-ui
2. pq-service
3. media-batch
4. media-inspector
5. media-catalog
6. ts-analysis
7. legacy-bridge and alarm-service
8. scte35-service
9. metrics-service
10. notification-service
11. source-registry and the `LiveSource` CRD
12. probe-worker (one source per pod)
13. source-controller
14. scale benchmark
15. health-service and node-agent
16. legacy retirement and production cutover (copies configuration only)

### 5.1 Cycle 1: web-ui

Static UI on unprivileged nginx (`nginxinc/nginx-unprivileged:1.28.2-alpine3.23-slim`), namespace `streaminsight-staging`.
Needs legacy-core and the Gateway from cycle 0 (the new route sits beside the legacy route; nothing is removed).

```bash
aws ecr create-repository --repository-name streaminsight/web-ui --image-tag-mutability IMMUTABLE --region us-east-1
BASELINE=7a24218 services/web-ui/prepare-context.sh   # static/* from that commit, byte-identical (1.0.0 used 1eab3b9, 1.1.0 b9bad56, 1.2.0 d4a0425)
deploy/kaniko/build.sh web-ui build-context/web-ui 1.5.0-59a07b5
helm upgrade --install web-ui deploy/web-ui -n streaminsight-staging \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/web-ui --set image.tag=1.5.0-59a07b5 --wait   # pass the chart's exactPaths (UI icon files); do not use --reuse-values from 1.0.0
tests/cycle1/run-all.sh
```

- The `HTTPRoute` takes only the exact paths `/`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html`.
  Exact beats legacy-core's `PathPrefix /`, so `/api/*`, `/media/proxy/*` and unknown paths (including `/healthz`, which legacy-core does not serve: 404; check `/api/health`) still go to legacy-core.
- Rollback: `helm rollback web-ui` (pods), or `helm upgrade web-ui ... --reuse-values --set route.enabled=false` / `helm uninstall web-ui`
  (UI back on legacy-core; its route is never modified).
- Order: deploy web-ui after cycle 0 and before any API cycle. Later API cycles do not touch the web-ui route.

### 5.2 Cycle 2: pq-service

Picture-quality comparisons (`/api/pq/*`): `pq-api` Deployment (2 replicas) plus `pq-worker`, a KEDA ScaledJob that starts one
Kubernetes Job per queued comparison (max 1 at a time). Queue and job state live in PostgreSQL database `pq`; result files on
an NFS RWX PVC; media is read from legacy-core's PVC `legacy-core-data`, mounted read-only at the same path. Namespace
`streaminsight-ingest` (AppArmor Unconfined, so cancel can kill the comparison's process group). Design: `docs/design/cycle2-pq-service.md`.

```bash
aws ecr create-repository --repository-name streaminsight/pq-service --image-tag-mutability IMMUTABLE --region us-east-1
deploy/pq-service/db-init.sh                              # role + Database CR in si-pg, Secret pq-db (no password is printed)
services/pq-service/prepare-context.sh                    # baseline 1eab3b9 streamscope + adapter -> build-context/pq-service
deploy/kaniko/build.sh pq-service build-context/pq-service 1.0.0-<sha7>
helm upgrade --install pq-service deploy/pq-service -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/pq-service --set image.tag=1.0.0-<sha7> --wait
tests/cycle2/run-all.sh
```

- A pre-install/pre-upgrade hook Job runs `python -m pq_service migrate` (idempotent). `db-init.sh` must run first (hook and KEDA need Secret `pq-db`).
- The route (`PathPrefix /api/pq`, attached to Gateway `streaminsight`) beats legacy-core's `PathPrefix /`. Rollback of traffic:
  `helm upgrade pq-service deploy/pq-service -n streaminsight-ingest --reset-then-reuse-values --set route.enabled=false`; pods: `helm rollback pq-service`.
- Helm 4 applies server-side. KEDA rewrites `cpu` of the ScaledJob container request as the string `"6"`, so `worker.resources.requests.cpu` must be a quoted string in values (a bare `6` makes `helm upgrade` fail with an apply conflict with manager `keda`). Use `--reset-then-reuse-values` (not `--reuse-values`) so chart default changes are picked up. Rolling back to a revision from before this fix needs `--force-conflicts` on the upgrade.
- Set `--set appArmorUnconfined=false` on clusters without the containerd AppArmor denial (for example EKS).
- Test clips (`si-test-*`) are written to the legacy data PVC by the tests and removed by `tests/cycle2/99-cleanup.sh`.

### 5.3 Cycle 3: media-batch

Batch media analysis: alignment (`POST /api/media/align`), caption extraction (`POST /api/media/captions`, `GET /api/media/captions/{key}/{file}`),
job status (`GET /api/media/jobs/{key}`) and audio levels (`GET|POST /api/audio`). `media-batch-api` Deployment (2 replicas) plus two KEDA
ScaledJobs from one image: `media-batch-worker` (align + captions, max 1 at a time, as the monolith's `Semaphore(1)`) and `media-batch-audio`
(max 2 at a time; the monolith is unbounded). Queue and job state live in PostgreSQL database `mediabatch`; results and caches are files on an NFS
RWX PVC `media-batch-data` (20Gi) with the monolith's layout; media is read from legacy-core's PVC `legacy-core-data`, mounted read-only at the
same path. Namespace `streaminsight-ingest` (AppArmor Unconfined on the workers only). Design: `docs/design/cycle3-media-batch.md`.

```bash
aws ecr create-repository --repository-name streaminsight/media-batch --image-tag-mutability IMMUTABLE --region us-east-1
# 1. pins: append numpy/srt/defusedxml/psutil from the running legacy-core image to services/media-batch/constraints.txt (see its header)
kubectl -n streaminsight-ingest exec deploy/legacy-core -- pip freeze | grep -iE '^(numpy|srt|defusedxml|psutil)=='
# 2. platform: the role `mediabatch` is in deploy/platform/cnpg/cluster.yaml (managed.roles); db-init.sh adds it if the file was not applied
deploy/media-batch/db-init.sh                             # role + Database CR in si-pg, Secret media-batch-db (no password is printed)
services/media-batch/prepare-context.sh                   # baseline 1eab3b9 streamscope + adapter -> build-context/media-batch
deploy/kaniko/build.sh media-batch build-context/media-batch 1.0.0-<sha7>      # tag format <semver>-<sha7>
helm upgrade --install media-batch deploy/media-batch -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/media-batch --set image.tag=1.0.0-<sha7> --wait
tests/cycle3/run-all.sh
```

- A pre-install/pre-upgrade hook Job runs `python -m media_batch migrate` (idempotent). `db-init.sh` must run first (hook and KEDA need the Secret).
  The Secret name is `APP_SECRET` for the script (default `media-batch-db`) and `database.secretName` for the chart; keep them equal.
- The route (one rule, Exact `/api/media/align`, PathPrefix `/api/media/captions`, PathPrefix `/api/media/jobs`, Exact `/api/audio`) beats
  legacy-core's `PathPrefix /` and is disjoint from `/api/pq` and from the cycle 4 media-inspector paths. Nobody may claim `PathPrefix /api/media`.
  Rollback of traffic: `helm upgrade media-batch deploy/media-batch -n streaminsight-ingest --reset-then-reuse-values --set route.enabled=false`
  (legacy-core's own `MediaJobs` never stopped; job keys and caches are not shared between the two sides); pods: `helm rollback media-batch`.
- Both ScaledJobs use `scalingStrategy: accurate`: the trigger counts only queued rows, so KEDA's `default` would hold back the second audio job.
- Helm 4 applies server-side. KEDA rewrites `cpu` of the ScaledJob container requests as strings, so `workers.*.resources.requests.cpu` must be quoted
  strings in values. Use `--reset-then-reuse-values` (not `--reuse-values`) so chart default changes are picked up.
- `constraints.txt` must pin numpy, srt, defusedxml and psutil to the legacy-core image versions, otherwise artifact parity can fail for reasons unrelated to the service.
- Set `--set worker.appArmorUnconfined=false` on clusters without the containerd AppArmor denial (for example EKS). The API never needs it (`api.appArmorUnconfined: false`).
- Media roots default to `captures` and `uploads` under `/var/lib/streamscope`; if the staging config has non-empty `media_dirs`, add them to `mediaRoots` in values (the tester verifies this).
- Test clips (`si-*`) are written to the legacy data PVC by the tests and removed by `tests/cycle3/99-cleanup.sh`.

### 5.4 Cycle 4: media-inspector

The media Inspector: `GET /api/media/info`, `/api/media/index`, `/api/media/frame`, `/api/media/metrics`, `POST /api/media/proxy`,
`GET /api/media/proxy/{key}` and `GET /media/proxy/{key}.mp4` (Range). `media-inspector-api` Deployment (HPA 2..4, PDB `minAvailable: 1`) plus the
KEDA ScaledJob `media-inspector-proxy` (playback proxies, max 4 at a time; the monolith builds them in unbounded in-process threads). Proxy job state
lives in PostgreSQL database `mediainspector` (table `proxy_jobs`); indexes, HDR data and proxy MP4s are files on the NFS RWX PVC
`media-inspector-cache` (40Gi) with the monolith's layout, and `cache/frames` is a per-pod `emptyDir` mounted over the share. Media is read from
legacy-core's PVC `legacy-core-data`, mounted read-only at the same path. Namespace `streaminsight-ingest`; **API and proxy worker are AppArmor
Unconfined** (they signal their own ffmpeg children). Design: `docs/design/cycle4-media-inspector.md`.

```bash
aws ecr create-repository --repository-name streaminsight/media-inspector --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform: the role `mediainspector` is in deploy/platform/cnpg/cluster.yaml (managed.roles); db-init.sh adds it if the file was not applied
deploy/media-inspector/db-init.sh                         # role + Database CR in si-pg, Secret media-inspector-db (no password is printed)
services/media-inspector/prepare-context.sh               # baseline 1eab3b9 streamscope + adapter -> build-context/media-inspector
deploy/kaniko/build.sh media-inspector build-context/media-inspector 1.0.0-<sha7>     # tag format <semver>-<sha7>
helm upgrade --install media-inspector deploy/media-inspector -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/media-inspector --set image.tag=1.0.0-<sha7> --wait
tests/cycle4/run-all.sh
```

- A pre-install/pre-upgrade hook Job runs `python -m media_inspector migrate` (idempotent). `db-init.sh` must run first (hook and KEDA need the Secret).
  The Secret name is `APP_SECRET` for the script (default `media-inspector-db`) and `database.secretName` for the chart; keep them equal.
- **Frame affinity** (`affinity.enabled`, default true): a replica forwards `GET /api/media/frame|index` one hop to the replica that owns the
  file stream (rendezvous hashing over the ready pods of the headless Service `media-inspector-peers`), so the per-pod frame cache keeps a legacy-like
  hit rate without gateway stickiness. `GET /internal/status` on a pod (not routed by the gateway) shows the peers, the counters and the decoder revision.
- **Decoder revision guard**: `_decoder_revision()` (ffmpeg/ffprobe size and mtime, `DECODE_THREADS`) is part of every index, frame and proxy key. It is logged
  at start (`decoder.revision`, API and worker) and its `digest` is in `/internal/status`; it must be equal in legacy-core, both API pods and a proxy worker.
- The route (one rule: Exact `/api/media/{info,index,frame,metrics}`, PathPrefix `/api/media/proxy` and `/media/proxy`) beats legacy-core's `PathPrefix /`
  and is disjoint from media-batch and `/api/pq`. Nobody may claim `PathPrefix /api/media`.
  Rollback of traffic: `helm upgrade media-inspector deploy/media-inspector -n streaminsight-ingest --reset-then-reuse-values --set route.enabled=false`
  (legacy-core's own `ProxyManager` and caches never stopped; the proxy key is identical, so a built proxy is valid on both sides); pods: `helm rollback media-inspector`.
- The API has no `replicas` while `autoscaling.enabled=true` (the HPA owns it, min 2). Scale-down stabilisation is 600 s because every scale event remaps about 1/N of the files to cold frame caches.
- The ScaledJob uses `scalingStrategy: accurate` and a quoted `worker.resources.requests.cpu` (KEDA rewrites it; Helm 4 server-side apply conflicts otherwise).
  Use `--reset-then-reuse-values` (not `--reuse-values`) so chart default changes are picked up.
- `constraints.txt` pins the legacy-core pip freeze (same as media-batch); the image uses the same `si-media-base` digest, so ffmpeg is the same binary.
- The kubelet creates the parent `cache/` on the NFS share as `nobody`, mode 0755 (root squash), as mount point of the nested `frames` emptyDir, so uid 10001 could not create `index/ hdr/ proxy/`
  (readiness 503, log `cache.mkdir`). The API pods therefore run the init container `cache-dirs` (uid `cacheInit.runAsUser` = 65534, the squash target) that creates them and sets 0777 (cycle 4 deployer finding).
- The nested `emptyDir` over `cache/frames` needs the kubelet to create the directory on the NFS share at first start (the share is world-writable).
  Peer changes reach the pods through cluster DNS (CoreDNS caches 30 s by default) plus the 5 s refresh: a new or removed pod is seen within about 35 s; until then a
  forward to a gone pod falls back to local serving (counter `affinity_fallback`).
- Proxy MP4s are never deleted by the application (monolith parity, 9.3 GB in production): alert at 80% of the 40Gi PVC. A retention job is not part of cycle 4.
- Media roots default to `captures` and `uploads` under `/var/lib/streamscope`; if the staging config has non-empty `media_dirs`, add them to `mediaRoots` in values.
- Set `--set api.appArmorUnconfined=false --set worker.appArmorUnconfined=false` on clusters without the containerd AppArmor denial (for example EKS).

### 5.5 Cycle 6: ts-analysis

Transport-stream file analysis: `POST /api/analyze`, `GET /api/analyses`, `GET /api/analysis/{id}`, `GET /api/analysis/{id}/psi.xml|psi.bin` and the
interim `DELETE /api/database` facade. `ts-analysis-api` Deployment (HPA 2..4, PDB `minAvailable: 1`) plus the KEDA ScaledJob `ts-analysis-worker`
(one Kubernetes Job per analysis, max 4 at a time; the monolith is unbounded). Analyses and the queue live in PostgreSQL database `analysis`
(tables `analyses` and `outbox`); reports are stored as `text`, byte-exact as legacy. Service IDs start at 1,000,000: `GET /api/analyses` merges
legacy-core's rows and requests for lower IDs are forwarded to legacy-core. File SCTE-35 events are published to the NATS JetStream stream `EVENTS`.
Media is read-only from legacy-core's PVC (today) or `si-media` (after cycle 5 Step A). Namespace `streaminsight-ingest`; **the worker is AppArmor
Unconfined, the API is not**. Design: `docs/design/cycle6-ts-analysis.md`.

```bash
aws ecr create-repository --repository-name streaminsight/ts-analysis --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (already on main): the role `analysis` is in deploy/platform/cnpg/cluster.yaml (managed.roles) and the stream EVENTS in
#    deploy/platform/nats/streams.yaml. On an existing cluster re-apply the NATS bootstrap (idempotent) and check the stream BEFORE go-live:
deploy/platform/install.sh                                # or only the nats-streams-bootstrap Job; 'stream add' is skipped when the stream exists
kubectl -n streaminsight-data run nats-check --rm -i --restart=Never --image=natsio/nats-box:0.20.0 -- nats --server nats://nats:4222 stream info EVENTS -j   # subjects si.v1.scte35.>, si.v1.analysis.>
# 2. database: role + Database CR in si-pg, Secret ts-analysis-db (no password is printed)
DB=analysis ROLE=analysis APP_SECRET=ts-analysis-db COMMENT=ts-analysis deploy/ts-analysis/db-init.sh
services/ts-analysis/prepare-context.sh                   # baseline 1eab3b9 streamscope + ts_analysis -> build-context/ts-analysis
deploy/kaniko/build.sh ts-analysis build-context/ts-analysis 1.0.0-<sha7>             # tag format <semver>-<sha7>
helm upgrade --install ts-analysis deploy/ts-analysis -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/ts-analysis --set image.tag=1.0.0-<sha7> --wait
tests/cycle6/run-all.sh
```

- A pre-install/pre-upgrade hook Job runs `python -m ts_analysis migrate` (idempotent; it sets the first ID to `config.idBase` while the table is empty).
  `db-init.sh` must run first (hook and KEDA need the Secret). The Secret name is `APP_SECRET` for the script (default `ts-analysis-db`) and
  `database.secretName` for the chart; keep them equal. `COMMENT` is only the CNPG role comment (the role normally already exists from `cluster.yaml`).
- **`config.idBase` (1000000) must never be lowered after go-live**: legacy IDs (SQLite, currently below 100) stay below it, service IDs above.
- **Two routes**: `ts-analysis` (Exact `/api/analyze`, Exact `/api/analyses`, PathPrefix `/api/analysis`) and `ts-analysis-db` (Exact `/api/database`, interim owner
  until health-service in cycle 15). Both beat legacy-core's `PathPrefix /` and are disjoint from the other services.
  Rollback of traffic: `helm upgrade ts-analysis deploy/ts-analysis -n streaminsight-ingest --reset-then-reuse-values --set route.enabled=false --set dbRoute.enabled=false`
  (legacy-core never stopped analysing; service rows stay in the database but are invisible; queued rows are still processed); pods: `helm rollback ts-analysis`.
- **Media volume**: `legacy.claimName` (default `legacy-core-data`, RWO, pins the pods to the legacy-core node). After cycle 5 Step A use
  `--reset-then-reuse-values --set legacy.claimName=si-media` (NFS RWX, mounted read-only at the same `/var/lib/streamscope` paths, values only). The service never writes
  media, so no NFS permission init container exists. Media roots default to `captures` and `uploads`; add the staging config's `media_dirs` to `mediaRoots` if it is not empty.
- **Settings in values**: `config.legacyUrl` (empty = no merge or forwarding, cycle 16), `config.filesUrl` (gateway Service for the `capture` details), `config.natsUrl` (empty = no
  publishing, outbox rows accumulate), `config.retentionDays` (must equal `retention_days` of `/api/status`, 30). NATS and legacy-core are not readiness conditions.
- **NATS events**: the API pods publish `si.v1.scte35.event` and `si.v1.analysis.done` with header `Nats-Msg-Id`. If the stream is missing the publish fails and rows wait
  (log `outbox.publish_failed`). Nothing consumes them until cycle 8.
- The ScaledJob uses `scalingStrategy: accurate` and a quoted `worker.resources.requests.cpu` (KEDA rewrites it; Helm 4 server-side apply conflicts otherwise).
  Use `--reset-then-reuse-values` (not `--reuse-values`) so chart default changes are picked up. The worker memory limit (4Gi) is an estimate; the tester measures it.
- `GET /v1/in-use?path=` is the in-use checker for the media-catalog (`CAT_INUSE_URLS` = `http://ts-analysis-api.streaminsight-ingest.svc.cluster.local`).
- Set `--set worker.appArmorUnconfined=false` on clusters without the containerd AppArmor denial (for example EKS). The API never needs it.
- `constraints.txt` pins the legacy-core pip freeze plus `nats-py==2.16.0`; the image uses the same `si-media-base` digest, so `ffprobe` (embedded in every report) is the same binary.
- **Deployer findings (cycle 6, fixed)**: (1) Helm printed `config.idBase: 1000000` as `1e+06` in `TA_ID_BASE` (a YAML number becomes a float64), so the migrate hook failed; the helper now renders
  `{{ .Values.config.idBase | int64 | quote }}`. Keep integers in values files as plain digits and `int64` them in templates. (2) The `nats-streams-bootstrap` Job's final check grepped `si.v1.scte35.>`, but
  `nats stream info -j` escapes `>` as `\u003e`; the check now greps the prefix `si.v1.scte35.` (the stream itself was created correctly).
- **Tester**: `tests/cycle6/run-all.sh` (01-14 and 99-cleanup; `ONLY="03 06"`, `FROM=09`, `SKIP_R3=1`, `SKIP_CRASH_LOOP=1`, `SKIP_HPA_DOWN=1`, `KEEP_MEDIA=1`, `PURGE_EVENTS=1`). It uses scratch pods on the schema `tascratch`
  of the `analysis` database and NetworkPolicies (`ta6-block-nats`, `ta6-block-pg`, selected by pod label) to emulate outages, never takes down the shared PostgreSQL/NATS/legacy-core, and sends
  `DELETE /api/database` with `scope=all` only to a stub legacy. The staging `EVENTS` stream keeps the test messages for 7 days (`PURGE_EVENTS=1` empties it; it holds nothing else until cycle 8).
- Worker sizing measured by the tester (`tests/cycle6/12-resources-hpa.sh`): see `docs/migration-plan.md`, cycle 6 findings; the 1Gi request / 4Gi limit are conservative.

### 5.6 Cycle 5: media-catalog (and "Step A", the storage move)

The media library: `GET /api/files`, `GET /api/capture/download` (Range), `POST /api/capture/meta`, `DELETE /api/capture`, `POST /api/upload`
(raw body, 50 GiB cap) and the additive `/v1/files*` and resumable **tus 1.0.0** `/v1/uploads*`. `media-catalog-api` Deployment (HPA 2..4, PDB
`minAvailable: 1`, default AppArmor profile). `capture_meta` lives in PostgreSQL database `catalog` (role `catalog`, Secret `media-catalog-db`).
Namespace `streaminsight-ingest`. Design: `docs/design/cycle5-media-catalog.md`.

**Step A, the storage move, comes first.** Media stops living on `legacy-core-data` (local-path, 23 GB free on the root disk): the NFS RWX PVC
**`si-media`** (500Gi) becomes authoritative for `captures/`, `uploads/`, `pq/` and `.staging/`. legacy-core mounts its subdirectories over the **same
absolute paths** (`/var/lib/streamscope/{captures,uploads,pq}`), so no path string, `capture_meta` key or earlier harness changes. Order matters:

```bash
export KUBECONFIG=<path to k3s.yaml>          # never print it
# A1. PVC + folder-creating Job (uid 65534, folders 0777 WITHOUT sticky bit). Must complete BEFORE legacy-core mounts si-media.
kubectl apply -f deploy/media-catalog/storage/si-media.yaml
kubectl -n streaminsight-ingest wait --for=condition=complete job/si-media-init --timeout=120s
# A2. Pre-flight (read-only). Must print nothing; if it prints files, scale legacy-core to 0 and copy them first
#     (a Job with `cp -a --no-clobber`, mounting legacy-core-data read-only and si-media).
kubectl -n streaminsight-ingest exec deploy/legacy-core -- find /var/lib/streamscope/captures /var/lib/streamscope/uploads /var/lib/streamscope/pq -type f ! -path '*/.thumbnail-slots/*'
# A3. legacy-core mounts si-media (Recreate: the 13 inputs reconnect in about a minute; do it when NO recording is active).
helm upgrade legacy-core deploy/legacy-core -n streaminsight-ingest --reset-then-reuse-values --set media.claimName=si-media --wait
kubectl -n streaminsight-ingest exec deploy/legacy-core -- sh -c 'mount | grep -E "streamscope/(captures|uploads|pq)"'   # NFS submounts + the thumbnail-slots emptyDir
# A4. The readers switch to si-media (values only, same mount path; the pods are no longer tied to the legacy node).
for r in media-inspector media-batch pq-service; do
  helm upgrade $r deploy/$r -n streaminsight-ingest --reset-then-reuse-values --set legacy.claimName=si-media --wait
done
# A5. Smoke: cycle 3 tests 03-04, cycle 4 tests 03-04 (parity subset), cycle 2 test 03 (one PQ job).
```

Then the catalog itself:

```bash
aws ecr create-repository --repository-name streaminsight/media-catalog --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform: the role `catalog` is in deploy/platform/cnpg/cluster.yaml (managed.roles); db-init.sh adds it if the file was not applied
deploy/media-catalog/db-init.sh                          # role + Database CR `catalog` in si-pg, Secret media-catalog-db (no password is printed)
services/media-catalog/prepare-context.sh                # baseline 1eab3b9 streamscope + adapter -> build-context/media-catalog
deploy/kaniko/build.sh media-catalog build-context/media-catalog 1.0.0-<sha7>      # tag format <semver>-<sha7>
helm upgrade --install media-catalog deploy/media-catalog -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/media-catalog --set image.tag=1.0.0-<sha7> --wait
tests/cycle5/run-all.sh
```

- `db-init.sh` must run first (the migrate hook needs the Secret): `DB=catalog ROLE=catalog APP_SECRET=media-catalog-db` are its defaults; the Secret name must equal
  `database.secretName`. A pre-install/pre-upgrade hook Job runs `python -m media_catalog migrate` (idempotent).
- To try the service before it takes traffic, install with `--set route.enabled=false` and test against the Service (`media-catalog-api`), then flip the route on.
- **Route** (one rule, seven matches): Exact `/api/files`, `/api/upload`, `/api/capture/download`, `/api/capture/meta`, Exact `/api/capture` **with `method: DELETE`**,
  PathPrefix `/v1/files` and `/v1/uploads`. `POST /api/capture` (buffer/record), `/api/capture/stop` and `/api/capture/trigger` stay with legacy-core, so the
  tester must check that a buffer capture still reaches legacy-core (Traefik 3.7.10+ supports HTTPRoute method matching). Nobody may claim `PathPrefix /api/capture`, `/api/media` or `/v1`.
- **Mounts**: the catalog mounts only `si-media` (read-write) at `/var/lib/streamscope`; no `legacy-core-data`. The init container `media-dirs` (uid 65534) re-creates
  `captures uploads .staging` as 0777 on a share where the storage Job did not run, because the kubelet would create missing directories as `nobody`, mode 0755, and uid 10001 could not write (cycle 4 lesson).
- **Bridge until cycle 12**: the catalog polls legacy-core's `GET /api/files` every 10 s (and before a listing that shows a newer file) to import titles of recordings, and writes its own
  metadata changes through to legacy-core's `POST /api/capture/meta`. `DELETE /api/capture` is validated here and the unlink is delegated to legacy-core (503 if it is down).
  Knobs: `config.legacyUrl`, `config.importIntervalSeconds` (0 = off), `config.inUseUrls` (cycle 6 adds ts-analysis), `config.analyzeUrl` (gateway `/api/analyze`).
- **Uploads**: single-request `POST /api/upload` (the UI) and tus `/v1/uploads`. Partial tus data lives in `si-media/.staging/<uuid>.part` and finishes with an atomic rename into `uploads/`.
  The PATCH lease (`config.leaseSeconds`, 15) answers 423 while another request writes; `config.uploadExpirySeconds` (86400) expires idle sessions; the janitor (60 s, one replica per tick) cleans up.
  If recordings starve during a big upload on the 1 Gb/s NFS link, set `--set config.uploadWriteMBps=50` (per-pod throttle, tus PATCH only).
- **Draining**: `terminationGracePeriodSeconds: 300`, `CAT_DRAIN_S` 280, preStop sleep 5 s. A rolling update or scale-down lets running uploads finish for up to 280 s; a tus client resumes on another pod afterwards.
  The HPA scales down only after 600 s of stabilisation, so fewer long single-request uploads are cut.
- cpu in `api.resources` is a quoted string (same SSA lesson as the ScaledJobs). Use `--reset-then-reuse-values` (not `--reuse-values`) so chart default changes are picked up.
- Test files created by the tests (`si-test-*`) are removed by `tests/cycle5/99-cleanup.sh`; uploads cannot be deleted through the API.

**Deployed 2026-11-03** (no deploy/ fixes were needed; superseded by the tested image below): image `1.0.0-33b4bc6` (`sha256:e75ccd54a00febe792e5aed1e188807266051aa30a979d0eb62cf7c4fe42d3be`); Step A also switched
ts-analysis (`--set legacy.claimName=si-media`), which the loop above lists only for the three older readers; helm revisions legacy-core 3, media-inspector 51, media-batch 13,
pq-service 15, ts-analysis 23, media-catalog 1. The in-use checker was set through the chart (`--set 'config.inUseUrls={http://ts-analysis-api.streaminsight-ingest.svc.cluster.local}'`),
not by patching the Deployment. The reader pods mount `si-media` read-only, so test files must be created from the legacy-core pod (or through the catalog).

**Tested 2026-11-03 (cluster tester, `tests/cycle5/run-all.sh`).** Image **`1.0.2-5a14a99`** (helm revision 9 of `media-catalog` after the test toggles; `1.0.0-33b4bc6` OOM-killed
the container on any upload over about 1 GiB). Redeploy with `helm upgrade media-catalog deploy/media-catalog -n streaminsight-ingest --reset-then-reuse-values --set image.tag=1.0.2-5a14a99`.
- **Writes to NFS are bounded by the service, not the kernel.** Pages written to NFS stay dirty until a COMMIT and are charged to the container's memory cgroup (kernel cgroup writeback does not cover NFS); a client
  writes faster than the share commits, so at the 1 GiB limit the kernel killed the container (exit 137, anon RSS only 40 MiB, 800 MiB `file_dirty`). 1.0.2 starts an asynchronous fsync + cache drop every 128 MiB (double-buffered, so
  the client is held back to NFS speed; `src/media_catalog/writeback.py`). Measured on this share, one stream, 1 GiB: window 16 MiB 5.8 MiB/s, 64 MiB 16.9, 128 MiB 24.8, 256 MiB 24.1. Do not lower the window and do not lower the 1Gi limit.
- **Throughput.** The NFS server (192.0.2.38) commits about 20-25 MB/s per stream (a plain 512 MiB write plus one fsync is 40-48 MiB/s, a 10 GiB upload averaged 10 MB/s including two pod kills). The 1 Gb/s NIC is not the limit.
  Recording while uploading is unaffected (90 s Hallmark recording during the 10 GiB upload: 225,009,680 bytes, identical to the baseline recording, no loss, no `disk too slow`), so `config.uploadWriteMBps` stays 0.
- **NFS metadata is slow**: creating a file costs about 1.3 s sequentially (0.4 s with 32 threads) and a metadata storm (2000 files created, plus listing them) stalled every probe on the node for minutes (all services' readiness probes timed out, three catalog pods were liveness-killed). Do not create thousands of files in `captures/` on the shared export.
  `GET /api/files` with 2000 files takes 1.7-8 s on both services (it stats every file and two pcap siblings); the importer's 15 s read timeout to legacy-core then fails (`import.failed`), which only delays titles.
- **Gateway behaviour worth knowing**: Traefik does not relay an early answer to a request whose announced `Content-Length` was not sent (header-only oversize `POST /api/upload` hangs until the client sends data; straight to the Service the 400 is immediate). A client that sends the body gets the 400.
- Catalog `capture_meta` rows of files deleted directly in legacy-core are not removed (harmless, the list only shows existing files; cycle 12 events will clean them). A symlink in `captures/` that points into `legacy-core-data` (for example to `config/config.json`) is listed by legacy-core but dangles in the catalog and the other readers, which do not mount that volume.
- **Tester**: `tests/cycle5/run-all.sh` (01-13 and 99-cleanup; `ONLY="03 06"`, `FROM=08`, `SKIP_BASELINE=1`, `SIZE_GIB`, `KILL1_GIB`, `KILL2_GIB`, `LOAD_S`, `THREADS`, `SKIP_HPA_DOWN=1`, `KEEP_MEDIA=1`). Runs from an in-cluster tools pod, uses scratch pods on the schema `catscratch`
  for outages, never takes down the shared PostgreSQL/legacy-core. 08 is the 10 GiB gate (about 20 min; the SIGKILL needs `sudo crictl` on the node).

**Rollback.**
- Traffic: `helm upgrade media-catalog deploy/media-catalog -n streaminsight-ingest --reset-then-reuse-values --set route.enabled=false`. legacy-core then serves the same files on the same NFS paths;
  metadata edited through the catalog was written through, except the `source` of uploads. Pods: `helm rollback media-catalog`. The `catalog` database and `si-media` stay.
- Step A (independent of the catalog route), in reverse order: (1) `helm upgrade ... --set legacy.claimName=legacy-core-data` for media-inspector, media-batch and pq-service;
  (2) copy the files created since the move back (`cp -a` from `si-media` into `legacy-core-data`, after checking the free root-disk space with `df /` on the node);
  (3) `helm upgrade legacy-core deploy/legacy-core -n streaminsight-ingest --reset-then-reuse-values --set media.claimName=` (empty = off; Recreate again, no recording active).
  Files that stay hidden under the overlays in `legacy-core-data` take root-disk space; today that is nothing.

### 5.7 Cycle 7: legacy-bridge and alarm-service

Two independently deployable services. **legacy-bridge** (`streaminsight-ingest`, Deployment, `Recreate`, no database, no route) tails legacy-core's SQLite read-only (separate pod on the
legacy-core node, PVC `legacy-core-data` mounted `readOnly`, `file:...?mode=ro`, a fresh connection per pass, never `immutable=1`) and publishes `si.v1.alarm.raised` to `EVENTS`.
**alarm-service** (`streaminsight-staging`: `alarm-service-api` 2..6 pods with HPA and PDB, `alarm-service-ingest` 1 pod) owns PostgreSQL database `alarms` and serves `GET /api/alarms/list|summary|timeline|facets`,
`GET /api/alarms` (byte-identical JSON to the monolith) plus the additive `/v1/alarms` API (ack, report). Window: **no backfill**; the bridge's `window_start_ts` (first start) is the oldest alarm the service
holds. Design: `docs/design/cycle7-bridge-alarms.md`; implementation notes: `archive/cycles-0-25:docs/cycle7-implementation-notes.md`.

```bash
aws ecr create-repository --repository-name streaminsight/alarm-service --image-tag-mutability IMMUTABLE --region us-east-1
aws ecr create-repository --repository-name streaminsight/legacy-bridge --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session): role `alarms` in deploy/platform/cnpg/cluster.yaml; EVENTS subject si.v1.alarm.> + max_bytes 768MiB and KV bucket SI_LEGACY_BRIDGE in deploy/platform/nats/streams.yaml.
deploy/platform/install.sh                                # or only the nats-streams-bootstrap Job
kubectl -n streaminsight-data run nats-check --rm -i --restart=Never --image=natsio/nats-box:0.20.0 -- nats --server nats://nats:4222 stream info EVENTS -j   # si.v1.alarm.>, max_bytes 805306368
# 2. database: role + Database CR in si-pg, Secret alarm-service-db in streaminsight-staging (no password is printed)
DB=alarms ROLE=alarms APP_SECRET=alarm-service-db COMMENT=alarm-service ING_NS=streaminsight-staging deploy/alarm-service/db-init.sh
# 3. spike T0 (archive/cycles-0-25:docs/cycle7-implementation-notes.md section 5): read-only WAL access on the live legacy database. STOP if it fails.
# 4. images
services/alarm-service/prepare-context.sh                 # baseline 1eab3b9 streamscope + alarm_service -> build-context/alarm-service
deploy/kaniko/build.sh alarm-service build-context/alarm-service 1.0.0-<sha7>
services/legacy-bridge/prepare-context.sh                 # no baseline needed -> build-context/legacy-bridge
deploy/kaniko/build.sh legacy-bridge build-context/legacy-bridge 1.0.0-<sha7>
# 5. alarm-service first (route OFF), then the bridge (this sets window_start_ts)
helm upgrade --install alarm-service deploy/alarm-service -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/alarm-service --set image.tag=1.0.0-<sha7> --wait
helm upgrade --install legacy-bridge deploy/legacy-bridge -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/legacy-bridge --set image.tag=1.0.0-<sha7> --wait
# 6. gate A, then the 24 h soak; only after the soak passes switch traffic:
helm upgrade alarm-service deploy/alarm-service -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- A pre-install/pre-upgrade hook Job runs `python -m alarm_service migrate` (idempotent, expand-only). `db-init.sh` must run first. Keep `APP_SECRET` equal to `database.secretName`
  (default `alarm-service-db`). `ING_NS` must be `streaminsight-staging` (the script default).
- **`route.enabled` defaults to false.** Enable it only after the 24 h soak: without a backfill the Alarms tab would show an empty history for older ranges. Rollback of traffic:
  `--reset-then-reuse-values --set route.enabled=false` (legacy-core never stopped storing alarms; the bridge and ingest keep the service current for the next enable). Route:
  Exact `/api/alarms`, PathPrefix `/api/alarms`, PathPrefix `/v1/alarms`.
- **`config.idBase` (1000000000) must never be lowered after go-live** (native/probe alarm ids; legacy rowids stay far below).
- **Ack and report**: the monolith has neither an alarm ack nor an alarm spreadsheet (only the UI's client-side CSV). `/v1/alarms/ack|unack` and `/v1/alarms/report` are additive, service-only and
  not used by the UI. `acknowledged` in `/api/alarms*` is the service's value (0 until `/v1` is used).
- **Deletes in legacy** (`DELETE /api/database` scopes `all`/`stream`, shutdown prune) are mirrored by anti-entropy within about 2 x `config.antiEntropySeconds` (60 s). `POST /v1/admin/resync` runs a round immediately. The gauge `alarms_antientropy_mismatched_blocks` (ingest `/metrics`) counts repaired sync messages and is 0 in steady state.
- **DB down**: while `config.legacyFallback` is true the API forwards `GET /api/alarms*` to legacy-core (`X-SI-Upstream: legacy-core`); otherwise 503 `database unavailable`.
- **Bridge safety**: it never writes to the SQLite file (read-only mount and `mode=ro`), holds no lock between passes and exits 1 on a KV revision conflict (second bridge).
  `config.testExitAfterPublish` is a tester-only fault injection; keep it empty. `legacy.readOnly=false` (read-write mount) is the weaker fallback of design 2.1 and needs the user's approval.
- NATS and legacy-core are not readiness conditions of any pod.

**Cluster test (tester, 2026-11-03/04): `tests/cycle7/`**, `KUBECONFIG=... tests/cycle7/run-all.sh` (numbered scripts, `common.sh`, `99-cleanup.sh`; loops run in the cluster from the tools pods `si7-drv` / `si7-sqll`).

```bash
tests/cycle7/15-soak-install.sh     # hourly CronJob cycle7-soak -> ConfigMap cycle7-soak-results (install first: the 24 h clock is the bridge window)
tests/cycle7/04-gate-a-counts.sh    # after >= 2 h (GATE_A_MIN_S): SQL-L vs PostgreSQL vs /api/alarms/summary
tests/cycle7/16-soak-final.sh       # >= 24 h after the bridge window start: prints "SOAK NOT COMPLETE" before that
```

- **Scratch pipeline** (`tests/cycle7/scratch.sh`, label `app.kubernetes.io/name=si7-scratch`, `99-cleanup.sh` removes it): own NATS server, a legacy stand-in (baseline `Store` + `ApiHandler` on a scratch SQLite, own PVC), a second bridge, ingest and API on schema `alscratch`.
  All outage, stream-gap, delete, clean-all, id-reuse and crash tests run there; the shared PostgreSQL / NATS and legacy-core are never taken down. NetworkPolicies do not cut ESTABLISHED connections: an outage is the pod label (new connections refused) plus a dropped connection
  (`pg_terminate_backend` for the pod address, or delete / recreate the scratch NATS pod, whose store is on a PVC).
- **Operational notes found by the tests**
  - Gate A and the matrix are byte-equal. The only known divergence is the order of rows with exactly equal `ts` in `list` with several `stream_ids` (SQLite plan dependent); the staging table holds 0 equal-`ts` rows in 37.7k.
  - `GET /api/alarms/facets` without `since` (input editor code list) and `p1_last_hour` only cover the service window (no backfill): after the bridge window is older than 1 h `p1_last_hour` is equal; the all-time code list stays narrower until the window reaches 30 days.
  - A PostgreSQL outage longer than about 90 s (`/healthz` stalls after 30 s, liveness 6 x 10 s) restarts the ingest pod; it resumes from `last_seq`, nothing is lost.
  - With PostgreSQL blackholed (packets dropped) every `/api/alarms*` request waits the 5 s connect timeout before the legacy fallback answers; refused connections answer at once. `/readyz` takes 5 s in that case.
  - Two bridges on one KV bucket: a revision conflict ends one of them with exit 1 (normally the second; once the first); with a Deployment (`Recreate`) there is never a second one.
  - `helm rollback alarm-service` to a revision with `route.enabled=false` also removes the route (rollback of traffic and pods in one step).
  - The ingest `alarms_antientropy_mismatched_blocks` gauge shows the repairs of the previous round: it returns to 0 within two periods (not one).
  - A deliberately injected repair shows up in the soak records as `received_at - ts` up to the age of the repaired row (fault windows are in ConfigMap `cycle7-soak-results`, keys `fault-*`).

### 5.8 Cycle 11: source-registry, probe-gateway and the `LiveSource` CRD

Two independently deployable services and one platform change. **source-registry** owns the input configuration (`POST /api/streams`, `/enabled`, `DELETE /api/streams/{id}`, `GET /api/inputs/export`,
`POST /api/inputs/import|apply`, additive `/v1/sources`): `source-registry-api` (`streaminsight-staging`, 2..4 pods, HPA, PDB) and `source-registry-follower` (`streaminsight-ingest`, 1 pod, `Recreate`,
PVC `legacy-core-data` mounted `readOnly`, uid 0 with all capabilities dropped). **probe-gateway** (`streaminsight-staging`, 2..6 pods) routes the per-source commands (`GET|HEAD /api/streams/{id}/thumbnail|pidstats|bitrates|srt|series`,
`POST /api/capture`, `/api/capture/stop`, `POST|DELETE /api/capture/trigger`) to legacy-core, or per source to a probe pod over NATS. **In this cycle legacy-core stays authoritative**: the registry runs in *mirror
mode* (every mutation is forwarded verbatim to legacy-core, whose answer is returned; the follower mirrors legacy's `config.json` into `LiveSource` CRs and passphrase Secrets), and every source has engine `legacy`, so the
gateway proxies to legacy-core. Platform: the CRD `livesources.streaminsight.io` and the ValidatingAdmissionPolicy `si-source-secrets-guard` (main session, `deploy/platform/install.sh`). Design: `docs/design/cycle11-source-registry.md`;
implementation notes: `archive/cycles-0-25:docs/cycle11-implementation-notes.md`.

```bash
aws ecr create-repository --repository-name streaminsight/source-registry --image-tag-mutability IMMUTABLE --region us-east-1
aws ecr create-repository --repository-name streaminsight/probe-gateway --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session, serial): CRD + admission policy, then test T0 (RBAC matrix, policy denials, number types)
deploy/platform/install.sh
kubectl get crd livesources.streaminsight.io
# 2. images
services/source-registry/prepare-context.sh               # baseline 1eab3b9 streamscope + source_registry -> build-context/source-registry
deploy/kaniko/build.sh source-registry build-context/source-registry 1.0.2-<sha7>
services/probe-gateway/prepare-context.sh
deploy/kaniko/build.sh probe-gateway build-context/probe-gateway 1.0.0-<sha7>
# 3. source-registry first (route OFF): this creates the follower and the Roles in streaminsight-ingest; the follower's first pass seeds the CRs (13 in staging)
helm upgrade --install source-registry deploy/source-registry -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-registry --set image.tag=1.0.2-<sha7> --wait
kubectl -n streaminsight-ingest get livesources
# 4. probe-gateway (route OFF)
helm upgrade --install probe-gateway deploy/probe-gateway -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-gateway --set image.tag=1.0.0-<sha7> --wait
# 5. gates G2-G11 against the Services, then switch traffic (both charts) and run G12-G14:
helm upgrade source-registry deploy/source-registry -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
helm upgrade probe-gateway deploy/probe-gateway -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- **`route.enabled` defaults to false** in both charts. Rollback of traffic: `--reset-then-reuse-values --set route.enabled=false` (legacy-core never stopped being authoritative and the follower keeps the CRs equal; nothing to repair).
  Routes: source-registry `PathPrefix /api/streams` + `POST`/`DELETE`, `Exact /api/inputs/export|import|apply`, `PathPrefix /v1/sources`; probe-gateway `PathPrefix /api/streams` + `GET`/`HEAD`, `Exact /api/capture` + `POST`,
  `Exact /api/capture/stop|trigger`, `PathPrefix /v1/probe`. Where the gateway implementation has no method matching set `route.methodSplit=false` on both charts and `config.registryUrl` on probe-gateway.
- **The CRs live in `streaminsight-ingest`** (plan 5.2 said `streaminsight`, which does not exist; owner references cannot cross namespaces). Passphrases are Secrets of the same name as the CR, label `streaminsight.io/component=source-passphrase`.
  No service can read a Secret; the admission policy limits the registry's writes to that label. Secrets are **not encrypted at rest** in k3s today (design open question 1).
- **Mirror mode and the follower**: the follower reads `/legacy/config/config.json` read-only every 0.5 s and server-side-applies the difference. It refuses mass deletions (more than max(2, half of the CRs), or an empty file): release with
  `kubectl -n streaminsight-ingest annotate lease source-registry-follower streaminsight.io/allow-delete-count=<exact count>`. `GET /v1/sources/-/mirror` shows heartbeat age, errors and blocked deletes. Scaling the follower to 0 freezes the CRs and
  makes `GET /api/inputs/export` fall back to legacy-core after `config.followerStaleSeconds` (30).
- **Primary mode** (`config.mode=primary`, `rbac.write=true`) is for scratch namespaces only until cycle 13 (gate G5: `-n si-c11-scratch --set config.namespace=si-c11-scratch --set follower.enabled=false`).
- **History delete**: `DELETE /v1/sources/{id}/history` fans out to legacy-core, then to `config.historyOwners` (alarm-service once cycle 7 is live). The UI's route (`DELETE /api/database`, ts-analysis) is not changed in this cycle.
- **Probe commands**: `si.v1.probe.cmd.<source_id>.<verb>` (core NATS request-reply, `services/probe-gateway/api/probe-cmd.schema.json`). No probe subscribes before cycle 12; with every source on engine `legacy` the gateway never publishes one.
  Set the engine of one test source with `kubectl -n streaminsight-ingest annotate livesource <name> streaminsight.io/engine=probe` (the follower leaves such CRs alone).
- NATS, legacy-core and the Kubernetes API are never readiness conditions of the gateway; the registry's readiness is the informer being synced.

- **Tested 2026-11-04 (`tests/cycle11/`, `run-all.sh`; results in `docs/migration-plan.md` cycle 11)**: deployed source-registry `1.0.2-d3772f8` (chart appVersion 1.0.2) and probe-gateway `1.0.0-1578c09`, routes **OFF**. **1.0.2 is required**:
  1.0.0/1.0.1 counted no follower writes and logged no `follower.synced` on the seed pass (the kubernetes client returns `None` for the 201 of an apply-create), and would have created a passphrase Secret
  without its owner uid. After a seed, `follower_writes_total` > 0 and `follower.synced` appear; a follower restart over existing CRs writes no CR (it re-applies the passphrase Secrets once, a no-op).
- **Enabling the routes** (both charts, `--reset-then-reuse-values`) was verified per method and path through the gateway (`X-Served-By`), with the other route owners unchanged and the follower mirroring edits made with routes off.
  The registry's `X-SI-Mirror: synced|pending|stale` header tells whether the CR projection of a write is current. Rolling update, rollout restart and `helm rollback` of both services under a 6 rps loop: 0 non-2xx.
- **Operational notes found by the tests**
  - legacy-core runs with `hostNetwork` (its endpoint is `<node IP>:8080`, the same IP as the API server's `:6443`). A NetworkPolicy that must block one of them has to match the port (`tests/cycle11/11-failure-modes.sh`).
  - **Mass-delete guard release** (`kubectl annotate lease ... allow-delete-count=<n>`): the follower consults the annotation only when it runs a pass, i.e. at the next change of `config.json` or at the 300 s resync. An unconsumed annotation stays on the Lease.
  - With the follower stopped, the registry answers writes with `X-SI-Mirror: pending` and, 30 s after the last heartbeat, serves exports from legacy-core (`/v1/sources` is marked `stale`).
  - legacy-core's `POST /api/inputs/apply` rewrites **every** row of the workbook (also `unchanged` ones) in its full 16-key form: never apply an export of the real inputs for testing. The registry forwards it unchanged in mirror mode.
  - `DELETE /v1/sources/{id}/history` was exercised against staging legacy-core only for a disabled scratch input (no rows) and against a stub owner; alarm-service is not live as an owner yet.
  - Known differences, reported to the coder: non-text `name`/`url`/`id` and array bodies get 503 from the registry (legacy drops the connection); a recording input in an import preview counts one shadow mismatch;
    a blackholed NATS gives 400 `receiver command timed out` after about 13 s instead of 503.
  - HPA (staging): api 2 -> 4 at 200 rps of xlsx exports, gateway 2 -> 5 at 300 rps, back to 2 after about 5 minutes; per-pod peaks api 1.17 cores / 94 Mi, gateway 0.89 cores / 76 Mi, follower 15 m / 58 Mi.
- Cluster tests: `tests/cycle11/run-all.sh` (needs `KUBECONFIG`, `jq`, `helm`, `curl`, ssh to the node; the production export for 09 is read with GET only and kept in the git-ignored `tests/cycle11/.local/`); local checks: `tests/cycle11/run-local.sh`.

### 5.9 Cycle 8: scte35-service

**scte35-service** (`streaminsight-staging`: `scte35-service-api` 2..6 pods with HPA and PDB, `scte35-service-ingest` 1 pod) owns PostgreSQL database `scte35` and serves `GET /api/scte35` and
`GET /api/scte35/facets` (byte-identical JSON to the monolith) plus the additive `/v1/scte35` API. It consumes `si.v1.scte35.>` from `EVENTS`: legacy rows from a second bridge release
**legacy-bridge-scte35** (`streaminsight-ingest`, image legacy-bridge 1.1.0, read-only SQLite tail of table `scte35`) and file-analysis events from ts-analysis. Legacy window: **no backfill**
(the scte35 bridge's first start); native events: everything still retained in `EVENTS`. Design: `docs/design/cycle8-scte35-service.md`.

```bash
aws ecr create-repository --repository-name streaminsight/scte35-service --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session): role `scte35` in deploy/platform/cnpg/cluster.yaml (no NATS change)
DB=scte35 ROLE=scte35 APP_SECRET=scte35-service-db COMMENT=scte35-service ING_NS=streaminsight-staging deploy/scte35-service/db-init.sh
# 2. images
services/scte35-service/prepare-context.sh && deploy/kaniko/build.sh scte35-service build-context/scte35-service 1.0.0-<sha7>
services/legacy-bridge/prepare-context.sh  && deploy/kaniko/build.sh legacy-bridge  build-context/legacy-bridge  1.1.0-<sha7>
# 3. service first (route OFF), then the scte35 bridge. Do NOT upgrade the `legacy-bridge` (alarms) release here.
helm upgrade --install scte35-service deploy/scte35-service -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/scte35-service --set image.tag=1.0.0-<sha7> --wait
helm upgrade --install legacy-bridge-scte35 deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-scte35 \
  --set config.tables=scte35 --set config.resyncSubject=si.v1.legacy.bridge.resync.scte35 \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/legacy-bridge --set image.tag=1.1.0-<sha7> --wait
# 4. gate A, 24 h soak, (ts-analysis 1.1.0 purge fan-out), then:
helm upgrade scte35-service deploy/scte35-service -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- Route: Exact `/api/scte35`, PathPrefix `/api/scte35`, PathPrefix `/v1/scte35`. `route.enabled` defaults to false; rollback of traffic is `--set route.enabled=false`.
- **`config.idBase` (1000000000) must never be lowered after go-live** (native row ids; legacy rowids stay far below).
- Deletes in legacy (`scope=all|stream`, shutdown prune) are mirrored by anti-entropy within about 2 x 60 s. Native rows are deleted only through `POST /v1/admin/purge` (cycle 11 fan-out,
  ts-analysis 1.1.0 for `scope=all`). `scope=analysis` deletes no SCTE-35 events, as in the monolith.
- **DB down**: with `config.legacyFallback` true, GET `/api/scte35*` is answered by legacy-core (`X-SI-Upstream: legacy-core`, `X-SI-Partial: scte35-native`); otherwise 503.
- Two bridge releases now read legacy's SQLite (`legacy-bridge` for alarms, `legacy-bridge-scte35`); both are read-only, Recreate, one KV key each in `SI_LEGACY_BRIDGE`.
- Values: `config.ingestStart` (`first` replays the retained `EVENTS` stream on the first start, which closes the cycle 6 gap for file analyses; `new` skips it; ignored once the
  ingest has a cursor), `config.legacyFallback`, `config.legacyUrl`, `config.antiEntropySeconds`. Chart `deploy/legacy-bridge` 0.2.0 (app 1.1.0) adds `nameOverride`: the alarm release
  renders the same objects as 0.1.0 (only `app.kubernetes.io/version` and `BRIDGE_VERSION` change); do not `helm upgrade` the alarm release until its soak result is in.
- **ts-analysis 1.1.0** (chart 0.2.0) adds `config.dbOwners` (`TA_DB_OWNERS`, default `[]`): after legacy answers 200 for `DELETE /api/database` `scope=all` the facade calls
  `POST <url>/v1/admin/purge` on each owner and adds the count to `deleted.<table>` (502 `<name> is unavailable; records were partly deleted, retry` when an owner fails). Staging, once
  scte35-service is deployed and before `route.enabled=true`:
  `helm upgrade ts-analysis deploy/ts-analysis -n streaminsight-ingest --reset-then-reuse-values --set image.tag=1.1.0-<sha7> --set-json 'config.dbOwners=[{"name":"scte35-service","url":"http://scte35-service-api.streaminsight-staging.svc","table":"scte35"}]'`
  (build: `services/ts-analysis/prepare-context.sh && deploy/kaniko/build.sh ts-analysis ... 1.1.0-<sha7>`). Without it "clean all" leaves native SCTE-35 rows (accepted gap until cycle 15).
- Local checks (no cluster): `tests/cycle8/run-local.sh`.

### 5.10 Cycle 12: probe-worker (one source per pod, shadow mode)

Design `docs/design/cycle12-probe-worker.md`, notes `archive/cycles-0-25:docs/cycle12-implementation-notes.md`. Probe pods are created by the test fixture in this cycle (the operator comes in
cycle 13). legacy-core is not touched. probe-gateway 1.1.0 and media-catalog 1.1.0 are patch releases of earlier services (F-G1 fix, `GET /v1/in-use`, optional `source`).

```sh
# 1. platform (main session, serial): CRD additive fields, PriorityClass si-probe, KV SOURCE_STATE_SHADOW; then T0
kubectl apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml
kubectl apply -f deploy/platform/priorityclasses.yaml
kubectl -n streaminsight-data delete job nats-streams-bootstrap --ignore-not-found && kubectl apply -f deploy/platform/nats/streams.yaml
# 2. images (Kaniko, ECR repositories streaminsight/probe-worker, streaminsight/probe-gateway, streaminsight/media-catalog)
for s in probe-worker probe-gateway media-catalog; do
  services/$s/prepare-context.sh && deploy/kaniko/build.sh $s build-context/$s "$(cat services/$s/VERSION)-$(git rev-parse --short=7 HEAD)"
done
# 3. shared objects: ServiceAccount without token, settings ConfigMap, DaemonSet probe-worker-node (slot directory, image pre-pull)
helm upgrade --install probe-worker deploy/probe-worker -n streaminsight-ingest \
  --set image.repository=<account>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker --set image.tag=<tag> --set appArmorUnconfined=true
kubectl -n streaminsight-ingest rollout status ds/probe-worker-node
# 4. probe-gateway 1.1.0 (route unchanged), media-catalog 1.1.0 and its in-use checker list (values only)
helm upgrade probe-gateway deploy/probe-gateway -n streaminsight-staging --reuse-values --set image.tag=<1.1.0 tag>
helm upgrade media-catalog deploy/media-catalog -n streaminsight-ingest --reuse-values --set image.tag=<1.1.0 tag> \
  --set-json 'config.inUseUrls=["http://ts-analysis-api.streaminsight-ingest.svc.cluster.local","http://probe-gateway.streaminsight-staging.svc.cluster.local"]'
# 5. probes, in the SH0 order (multicast, one SRT, read-only check of production, other SRT one by one; RIST only after approval)
python tests/cycle12/fixture/fixture.py apply --image <account>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker:<tag> \
  --bitrate-from-legacy http://legacy-core.streaminsight-ingest.svc.cluster.local --only <cr-name>...
# Rollback: flip engines back, then delete the probe pods (legacy-core is unaffected throughout)
kubectl -n streaminsight-ingest annotate livesource <cr-name> streaminsight.io/engine=legacy --overwrite   # only CRs the tests flipped (la, SPORTS1-VVC)
python tests/cycle12/fixture/fixture.py delete      # = kubectl -n streaminsight-ingest delete pod -l streaminsight.io/fixture=cycle12
# Order matters when rolling probe-gateway back: remove the probe-gateway URL from config.inUseUrls first (1.0.0 answers 404 for /v1/in-use, media-catalog then answers 503)
```

## 6. Troubleshooting

| Symptom | Check |
|---|---|
| Pod stuck `Pending` for a multicast input | The node must carry `streaminsight.io/multicast=true`. |
| PVC stays `Pending` | `kubectl get sc` must show exactly one default (`nfs`); check the NFS CSI driver pods in `kube-system`. |
| Packet drops on a probe | `sysctl net.core.rmem_max` on the node must read `134217728`. |
| `ImagePullBackOff` from ECR | The ECR credential expired or the credential provider is misconfigured; check the refresh CronJob. |
| Pods refused at about 110 per node | `max-pods=250` is missing from the kubelet args; restart k3s after editing the config. |

## 7. Cycle 0 runbook

```bash
export KUBECONFIG=<path>                       # never print it
deploy/platform/install.sh                     # namespaces, PriorityClass, CRDs + policy, Gateway, CNPG + role Secrets + cluster, NATS + streams/KV, KEDA (site values: deploy/platform/site.env)
deploy/kaniko/create-aws-secret.sh             # Secret kaniko-aws from the local aws profile
deploy/kaniko/build.sh si-media-base services/si-media-base 1.0.0
BASELINE=7a24218 services/legacy-core/prepare-context.sh   # monolith 0.16.2; 0.15.0 was d4a0425, 0.14.1 b9bad56, 0.14.0 1eab3b9
deploy/kaniko/build.sh legacy-core build-context/legacy-core 0.18.0-59a07b5 \
  --build-arg BASE_IMAGE=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base:1.0.0
kubectl -n streaminsight-ingest create secret generic legacy-core-config --from-file=config.json=<copy of production config>
helm upgrade --install legacy-core deploy/legacy-core -n streaminsight-ingest \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/legacy-core --set image.tag=0.18.0-59a07b5 \
  --set config.existingSecret=legacy-core-config
LEGACY_IMAGE=<legacy-core ref> tests/cycle0/run-all.sh
```

### Kaniko on k3s / Ubuntu 26.04 (AppArmor)

containerd's default AppArmor profile denies the Kaniko executor signalling its RUN children (build fails with
`error building stage: failed to execute command: permission denied`; kernel log: `apparmor="DENIED" operation="signal"
profile="cri-containerd.apparmor.d" comm="executor"`). `deploy/kaniko/build.sh` therefore renders the Job with
`appArmorProfile: Unconfined` (env `APPARMOR_UNCONFINED`, default `true`; unset on EKS) and runs in the privileged
dedicated privileged namespace `streaminsight-build` (`NAMESPACE`, default there). Create the push secret there:
`deploy/kaniko/create-aws-secret.sh` (defaults to `streaminsight-build`).

### 5.11 Cycle 9: metrics-service` (after 5.10)

````markdown
### 5.11 Cycle 9: metrics-service

**metrics-service** (`streaminsight-staging`: `metrics-service-api` 2..6 pods with HPA and PDB, `metrics-service-writer` 1 pod, CronJobs `metrics-service-rollup` (*/5) and
`metrics-service-partitions` (*/15)) owns PostgreSQL database `metrics` (`samples_1s` hourly partitions, raw 8 days; `samples_1m`, `pid_1m`, `srt_1m` daily, 30 days). It serves
`GET /api/streams/{id}/bitrates|srt|series` (through probe-gateway `config.historyUrl`) and `GET /api/metrics` byte-identically to the monolith, plus `/v1/metrics/*`.
It consumes TELEMETRY: legacy rows from a third bridge release **legacy-bridge-metrics** (`streaminsight-ingest`, legacy-bridge 1.2.0, `ts`-tail of `metrics`, `pid_metrics`,
`srt_metrics`) and probe samples (shadow and inactive ones are skipped). **No backfill.** Design: `docs/design/cycle9-metrics-service.md`.

```bash
aws ecr create-repository --repository-name streaminsight/metrics-service --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session): role `metrics` in deploy/platform/cnpg/cluster.yaml (no NATS change)
DB=metrics ROLE=metrics APP_SECRET=metrics-service-db COMMENT=metrics-service ING_NS=streaminsight-staging deploy/metrics-service/db-init.sh
# 2. images
services/metrics-service/prepare-context.sh && deploy/kaniko/build.sh metrics-service build-context/metrics-service 1.0.0-<sha7>
services/legacy-bridge/prepare-context.sh  && deploy/kaniko/build.sh legacy-bridge  build-context/legacy-bridge  1.2.0-<sha7>
# 3. service first (route OFF, historyUrl unchanged), then the metrics bridge. Do NOT upgrade the alarm or scte35 bridge releases here.
helm upgrade --install metrics-service deploy/metrics-service -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/metrics-service --set image.tag=1.0.0-<sha7> --wait
helm upgrade --install legacy-bridge-metrics deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-metrics \
  --set config.tables=metrics\,pid_metrics\,srt_metrics --set config.resyncSubject=si.v1.legacy.bridge.resync.metrics \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/legacy-bridge --set image.tag=1.2.0-<sha7> --wait
# 4. gates, 24 h soak, then (user OK):
helm upgrade probe-gateway deploy/probe-gateway -n streaminsight-staging --reset-then-reuse-values \
  --set config.historyUrl=http://metrics-service-api.streaminsight-staging.svc
helm upgrade metrics-service deploy/metrics-service -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- The history paths reach the browser only while the **probe-gateway route** is enabled (cycle 11); `historyUrl` alone affects only traffic through probe-gateway.
- Rollback: `--set config.historyUrl=""` on probe-gateway and `route.enabled=false`; legacy-core never stopped storing.
- Responses that used 1-minute rollups (windows older than raw retention) carry `X-SI-Approximate: rollup-1m`.
- DB down: with `config.legacyFallback` true the legacy paths are answered by legacy-core (`X-SI-Upstream: legacy-core`), else 503.
- Three bridge releases now read legacy's SQLite read-only (alarms, scte35, metrics), one KV key set each in `SI_LEGACY_BRIDGE`.
````

In README section 5 "Deployment order", item 9 becomes "metrics-service (with the `legacy-bridge-metrics` release)".
