# Quickstart: deploy StreamInsight from ECR

The short path. The full reference is `docs/deployment-guide.md`; per-release tags and digests are in `docs/release-1.0.md`.
**Status:** `deploy/si-release.sh` was checked in plan mode only (`plan`, `--dry-run`); it has not been run against a cluster. The commands it
prints are the ones of guide sections 5.7 to 5.12.

## 1. What you need

- A Kubernetes cluster with the node labels and settings of guide 2.4, and a kubeconfig file you can read: `export KUBECONFIG=<path>` (it is never printed).
- Access to the images: ECR repositories `123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/*` and the AWS CLI logged in, **or** a copy of the images in your
  own registry (guide 4.2) and `REG=<your registry>/streaminsight`.
- The tags to deploy: `deploy/release/release-1.4.env` (one line per Helm release).

## 2. Steps

```bash
export KUBECONFIG=<path>
# a. platform once: namespaces, CRDs, Gateway, PostgreSQL, NATS, KEDA. Site values (hostname, storage classes) first: deploy/platform/site.env
GATEWAY_HOSTNAME=si.example.org RWX_STORAGE_CLASS=<rwx class> FAST_STORAGE_CLASS=<rwo class> deploy/platform/install.sh
# b. let the cluster pull from ECR (token lasts 12 h; repeat, or see guide 4.3 for a refresher). Skip on EKS or with a public mirror: PULL_SECRET=
deploy/si-release.sh pull-secret
# c. media volume (must finish before legacy-core starts)
RWX_CLASS=<rwx class> SI_MEDIA_SIZE=500Gi deploy/si-release.sh media-storage
# d. look first, then install everything (routes stay OFF; legacy-core keeps the catch-all route)
RWX_CLASS=<rwx class> FAST_CLASS=<rwo class> deploy/si-release.sh plan | less
RWX_CLASS=<rwx class> FAST_CLASS=<rwo class> deploy/si-release.sh install
# e. enable routes one at a time with the checks of guide 5.13
```

Later, to move to a new release: edit or copy `deploy/release/release-1.4.env` (new tags), then

```bash
deploy/si-release.sh status                          # desired tag vs running tag, per release
deploy/si-release.sh --dry-run upgrade pq-service    # what would run
deploy/si-release.sh upgrade pq-service web-ui       # named releases; no names = all except the five soaked legacy-bridge releases
```

`upgrade` uses `--reset-then-reuse-values` (your earlier settings are kept, new chart defaults are picked up) and waits for the rollout.
Rollback: `helm rollback <release> -n <namespace>` (guide 7.3). Image tags in ECR are immutable: a fix is a new tag.

Not done by the script: enabling routes (5.13), the settings files `deploy/site/*.values.yaml` (edit CIDRs and the time zone first, guide 0.1),
the ProbeRollout image of running probes, notification channels (6.1), report-service and media-ingest (see their charts).

## 3. Settings you can change

| Variable | Default | Meaning |
|---|---|---|
| `MANIFEST` | `deploy/release/release-1.4.env` | tags of the release |
| `REG` | the ECR prefix in the manifest | registry and prefix the images come from |
| `PULL_SECRET` | `ecr-pull` | imagePullSecret added to every release; empty = none |
| `RWX_CLASS` | `nfs` | ReadWriteMany class: `si-media`, pq results, media-batch data, media-inspector cache |
| `FAST_CLASS` | `local-path` | fast ReadWriteOnce class of legacy-core's SQLite volume (never NFS or any network share) |
| `SI_MEDIA_SIZE` | `500Gi` | size of `si-media` |
| `SI_MEDIA_VOLUME` | empty | name of an existing PV that `si-media` binds to (section 4) |
| `APPARMOR_UNCONFINED` | `true` | k3s on Ubuntu 26.04; `false` where the containerd AppArmor denial does not occur |

## 4. Using a specific PV (your own disk, NFS export, SAN volume)

Dynamic provisioning is the default (a class creates a volume per claim). To use volumes you made yourself, **pre-create the PV and point it at the claim**.
Binding rules: the PV's `storageClassName`, access mode and namespace/name in `claimRef` must match the claim, and its capacity must be at least the claim's size
(or lower the size in values). The claims the system creates:

| Claim | Namespace | Mode | Default size | Set the class / size with | Holds |
|---|---|---|---|---|---|
| `si-media` | streaminsight-ingest | RWX | 500Gi | `RWX_CLASS`, `SI_MEDIA_SIZE` (`SI_MEDIA_VOLUME` to bind by name) | captures, uploads, PQ files |
| `pq-service-results` | streaminsight-ingest | RWX | 10Gi | `results.storageClassName`, `results.size` | PQ results |
| `media-batch-data` | streaminsight-ingest | RWX | 20Gi | `data.storageClassName`, `data.size` | alignment, captions, audio cache |
| `media-inspector-cache` | streaminsight-ingest | RWX | 40Gi | `data.storageClassName`, `data.size` | proxies, indexes, signatures |
| `legacy-core-data` | streaminsight-ingest | RWO | 20Gi | `FAST_CLASS`, `persistence.size` | SQLite, config, cache of the monolith |
| PostgreSQL `si-pg` data/WAL, NATS | streaminsight-data | RWO | 8Gi+2Gi, 4Gi | `FAST_STORAGE_CLASS` in `deploy/platform/site.env`, or `storage.storageClass` in `deploy/platform/cnpg/cluster.yaml` | database and JetStream |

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
kubectl apply -f si-media-pv.yaml
RWX_CLASS=si-static SI_MEDIA_VOLUME=si-media-pv deploy/si-release.sh media-storage
```

For the three chart-created RWX claims use one PV each (`claimRef.name` = `pq-service-results`, `media-batch-data`, `media-inspector-cache`, same class) and
run `install` with `RWX_CLASS=si-static`. The share must let uid 65534 and the service users write (NFS: export with permissions `0777`/root-squash to 65534,
guide 2.3). For `legacy-core-data` use a `local` PV with `nodeAffinity` to the node that carries the multicast label (the SQLite readers must run on the same
node) and `FAST_CLASS=<its class>`. SQLite and PostgreSQL must stay on fast local or block storage, never NFS.

Caveats: this PV recipe uses standard Kubernetes binding and has not been tried on this cluster. A claim that stays `Pending` means one of the rules above is off:
`kubectl -n streaminsight-ingest describe pvc <name>` names the reason. The charts have no "use this existing claim" switch for the created claims (only for the
read-only `legacy.claimName` mounts), so pre-binding through the PV is the supported way.
