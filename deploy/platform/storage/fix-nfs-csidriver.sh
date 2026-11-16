#!/usr/bin/env bash
# Set CSIDriver nfs.csi.k8s.io spec.fsGroupPolicy to None (immutable field: the object is deleted and re-created, keeping its
# labels and annotations, so Helm still owns it). Without it kubelet tries to chown NFS volumes recursively and non-root pods
# (PostgreSQL pgdata 0700) stay in Init with "applyFSGroup failed ... permission denied". Idempotent. Run AFTER csi-driver-nfs is installed.
# Disruption: while the object is missing (about a second) new NFS mounts fail; existing mounts are unaffected.
#   [KUBECONFIG=<path>] [DRY_RUN=1] deploy/platform/storage/fix-nfs-csidriver.sh
set -euo pipefail
K() { if [[ -n "${KUBECONFIG:-}" ]]; then kubectl --kubeconfig="$KUBECONFIG" "$@"; else kubectl "$@"; fi; }
cur="$(K get csidriver nfs.csi.k8s.io -o jsonpath='{.spec.fsGroupPolicy}')"
if [[ "$cur" == "None" ]]; then echo "fsGroupPolicy already None"; exit 0; fi
echo "fsGroupPolicy is '${cur:-unset}', setting None"
TMP="$(mktemp)"; trap 'rm -f "$TMP"' EXIT
K get csidriver nfs.csi.k8s.io -o json | python3 -c '
import json, sys
o = json.load(sys.stdin)
for k in ("resourceVersion", "uid", "creationTimestamp", "managedFields", "generation"):
    o["metadata"].pop(k, None)
o["spec"]["fsGroupPolicy"] = "None"
json.dump(o, sys.stdout)' > "$TMP"
if [[ "${DRY_RUN:-}" == "1" ]]; then echo "(dry-run) would delete and re-create csidriver nfs.csi.k8s.io"; exit 0; fi
K delete csidriver nfs.csi.k8s.io
K apply -f "$TMP"
K get csidriver nfs.csi.k8s.io -o jsonpath='{.spec.fsGroupPolicy}{"\n"}'
