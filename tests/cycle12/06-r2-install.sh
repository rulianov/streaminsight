#!/usr/bin/env bash
# R2 sampler: Pod `cycle12-r2` (probe image, non-root, hostPID, hostPath /sys/fs/cgroup read-only; namespace-scoped, Role = pods list + one ConfigMap patch) samples every 10 minutes
# cgroup cpu/memory of the 13 probes (and scratch probes) and legacy-core, plus per-class RSS/CPU of the processes in the probe cgroups (supervisor RSS feeds the `inline` decision).
source "$(dirname "$0")/common.sh"
KI get cm cycle12-r2-samples >/dev/null 2>&1 || KI create cm cycle12-r2-samples --from-literal=created_at="$(date -u +%FT%TZ)" >/dev/null
KI create cm cycle12-r2-scripts --from-file=d_r2.py="$CDIR/d_r2.py" --dry-run=client -o yaml | KI apply -f - >/dev/null
KI delete pod cycle12-r2 --ignore-not-found --wait=true >/dev/null; date -u '+%F %T UTC' > "$LOCAL/r2-start"   # pod spec is immutable
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: ServiceAccount
metadata: { name: si12-r2, labels: { app.kubernetes.io/name: si12-r2 } }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: { name: si12-r2, labels: { app.kubernetes.io/name: si12-r2 } }
rules:
  - { apiGroups: [""], resources: [pods], verbs: [list] }
  - { apiGroups: [""], resources: [configmaps], resourceNames: [cycle12-r2-samples], verbs: [get, patch] }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: { name: si12-r2, labels: { app.kubernetes.io/name: si12-r2 } }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: Role, name: si12-r2 }
subjects: [ { kind: ServiceAccount, name: si12-r2 } ]
---
apiVersion: v1
kind: Pod
metadata: { name: cycle12-r2, labels: { app.kubernetes.io/name: si12-r2 } }
spec:
  serviceAccountName: si12-r2
  hostPID: true
  restartPolicy: Always
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault }, appArmorProfile: { type: Unconfined } }   # Unconfined like the probes: the default containerd profile denies ptrace-read of /proc/<pid> of other containers
  containers:
    - name: r2
      image: $(probe_image)
      command: ["python", "-I", "/scripts/d_r2.py"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 256Mi } }
      volumeMounts: [ { name: s, mountPath: /scripts }, { name: cg, mountPath: /sys/fs/cgroup, readOnly: true } ]
  volumes:
    - { name: s, configMap: { name: cycle12-r2-scripts } }
    - { name: cg, hostPath: { path: /sys/fs/cgroup, type: Directory } }
YAML
KI wait --for=condition=Ready pod/cycle12-r2 --timeout=120s >/dev/null && ok "sampler pod cycle12-r2 Running" || bad "sampler pod"
sleep 15; KI logs cycle12-r2 | tail -3
finish
