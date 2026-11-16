# Storage notes (cycle 0)

- `nfs` (provisioner `nfs.csi.k8s.io`) is the only default StorageClass. `local-path` is not default.
  It is defined with server `192.0.2.38`, share `/tsanalyzer`, mountOptions `nfsvers=4.1` and
  `parameters.mountPermissions: "0777"` (without it the provisioned directories are not writable by the
  postgres user and initdb fails with Permission denied).
  Both PostgreSQL (15Gi data + 3Gi WAL) and NATS (4Gi) use the default class.
- **CSIDriver `fsGroupPolicy: None` (required).** NFS root_squash stops kubelet from applying fsGroup
  recursively on volumes whose directories are 0700 (PostgreSQL `pgdata`), so pods stay in `Init` with
  `applyFSGroup failed ... permission denied`. The field is immutable: `kubectl get csidriver nfs.csi.k8s.io -o yaml`,
  set `spec.fsGroupPolicy: None`, keep the Helm annotations/labels (release `csi-driver-nfs`, kube-system), then
  delete and re-apply the object. Done on 2026-11-02.
- Fallback rule (plan 6.1): if `tests/cycle0/08-fsync-latency.sh` reports p99 fsync/commit latency above
  20 ms on NFS, set `storage.storageClass`/`walStorage.storageClass: local-path` in
  `cnpg/cluster.yaml` and `config.jetstream.fileStore.pvc.storageClassName: local-path` in
  `nats/values.yaml`, then re-create the PVCs (data is empty in cycle 0).
- Local budget (plan 6.4): about 22 GB usable on the 54 GB root disk (37 GB free). That fits PG+NATS up
  to about 100-120 sources. Never enable probe `ringBuffer: disk` on this node.
- Backups go to NFS, never local disk. Alert at 80% PVC usage.
- NFS PVCs use ReadWriteMany; CNPG and NATS PVCs are RWO and must not share a path.

## Exception: PostgreSQL and NATS on local-path (decided 2026-11-02)

- PostgreSQL (`cnpg/cluster.yaml`: 8Gi data + 2Gi WAL) and NATS JetStream (`nats/values.yaml`: 4Gi) use
  `local-path` on the node root disk. local-path does not enforce quotas, so the sizes are budgets only.
  Plan 6.4 disk budget: about 5 GB for PostgreSQL at 13 sources plus NATS capped at 3 GiB (stream 2 GiB),
  out of about 37 GB free on the node at the start of cycle 0. Re-check `df -h /` on the node each cycle.
- PostgreSQL crash-looped on both NFS and local-path with `FATAL: could not signal for checkpoint: Permission denied`,
  so storage was not the cause. Root cause (node kernel log): AppArmor denials such as
  `apparmor="DENIED" operation="signal" profile="cri-containerd.apparmor.d" comm="postgres" signal=urg|int
  peer="cri-containerd.apparmor.d//&unconfined"` (Ubuntu 26.04, kernel 7.0.0-42, containerd default profile).
  Fix: PostgreSQL pods run with `appArmorProfile: Unconfined` via `Cluster.spec.podSecurityContext`
  (`cnpg/apparmor-unconfined.patch.yaml`, applied by `install.sh` when `APPARMOR_UNCONFINED=true` in `versions.env`;
  runAsNonRoot, uid/gid 26 and seccomp RuntimeDefault are kept). Leave it unset on EKS (AppArmor is reportedly off
  by default on AL2023/Bottlerocket; unverified). Apply it to NATS/legacy-core only if `sudo dmesg` shows the same denials.
- `fsGroupPolicy: None` on the CSIDriver and `mountPermissions "0777"` on the StorageClass stay in place (needed for
  non-root pods on the root-squashed NFS export). The NFS server no longer has `no_root_squash`.
  PostgreSQL stays on local-path by decision, not because of a NFS defect.
- legacy-core media/data stay on `nfs`; its SQLite data PVC may fall back to `local-path` (RWO) if SQLite on NFS misbehaves.

## Namespace and addresses

PostgreSQL (`si-pg`, 8Gi + 2Gi WAL) and NATS JetStream (4Gi) live in `streaminsight-data` (PSA privileged) because the
baseline PSA of `streaminsight-staging` forbids `appArmorProfile: Unconfined`. In-cluster addresses:
`si-pg-rw.streaminsight-data.svc:5432` (database `si`), `nats.streaminsight-data.svc:4222`. NetworkPolicies and
Secrets for services in other namespaces must reference these names.

## Manifests and scripts in git (added for the release)

- `storage/nfs-storageclass.yaml.tmpl`: the `nfs` StorageClass above as a template (`__NFS_SERVER__`, `__NFS_SHARE__`, `__NAME__`,
  `__DEFAULT__`); `install.sh` renders it when `INSTALL_NFS_STORAGECLASS=true` (values in `site.env`).
- `storage/fix-nfs-csidriver.sh`: sets CSIDriver `nfs.csi.k8s.io` `fsGroupPolicy: None` (delete and re-create, labels and annotations kept).
  `INSTALL_NFS_CSI=true` installs the csi-driver-nfs chart (`NFS_CSI_CHART_VERSION` in `versions.env`) and runs it. Whether the chart can set the
  field through its values is not verified.
- Any other ReadWriteMany class works instead of NFS: set `RWX_STORAGE_CLASS` and the chart values listed in `deploy/site/README.md`.
  The RWX class must let uid 65534 and the non-root service users write (see `mountPermissions` above).
- The sizes quoted above for PostgreSQL (15Gi + 3Gi) are the cycle 0 text; the live values are 8Gi + 2Gi (see the exception section).
