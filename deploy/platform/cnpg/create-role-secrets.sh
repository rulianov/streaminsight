#!/usr/bin/env bash
# Create the password Secrets that the managed roles in deploy/platform/cnpg/cluster.yaml reference
# (spec.managed.roles[].passwordSecret): <role>-db-credentials in namespace streaminsight-data, type kubernetes.io/basic-auth.
# Run it BEFORE `kubectl apply -f deploy/platform/cnpg/cluster.yaml` on a clean cluster (install.sh does it). Passwords are random
# (openssl rand, 48 hex chars), generated into a 0700 temp dir that is removed on exit, never printed, never on a command line and never
# committed. Existing Secrets are left untouched (idempotent), so re-running never rotates a password. The per-service db-init.sh
# scripts reuse these Secrets ("password reused") when they build the application Secret `<service>-db` (key uri).
#
#   [KUBECONFIG=<path>] [DRY_RUN=1] [DATA_NS=streaminsight-data] deploy/platform/cnpg/create-role-secrets.sh
#
# The role list must match managed.roles of cluster.yaml (the script checks that when cluster.yaml is next to it).
set -euo pipefail
DATA_NS="${DATA_NS:-streaminsight-data}"
ROLES="${ROLES:-pq mediabatch mediainspector analysis catalog alarms scte35 metrics notify health}"
K() { if [[ -n "${KUBECONFIG:-}" ]]; then kubectl --kubeconfig="$KUBECONFIG" "$@"; else kubectl "$@"; fi; }

here="$(cd "$(dirname "$0")" && pwd)"
if [[ -f "$here/cluster.yaml" ]]; then
  for r in $ROLES; do
    grep -q "name: ${r}-db-credentials" "$here/cluster.yaml" || { echo "role $r has no passwordSecret in cluster.yaml" >&2; exit 1; }
  done
  declared="$(grep -c 'name: .*-db-credentials' "$here/cluster.yaml" || true)"
  [[ "$declared" == "$(wc -w <<<"$ROLES" | tr -d ' ')" ]] || echo "warning: cluster.yaml declares $declared credential Secrets, this script creates $(wc -w <<<"$ROLES" | tr -d ' ')" >&2
fi

if [[ "${DRY_RUN:-}" == "1" ]]; then
  for r in $ROLES; do echo "would: ensure Secret ${r}-db-credentials (basic-auth, user $r, random password) in $DATA_NS"; done
  exit 0
fi

K get namespace "$DATA_NS" >/dev/null 2>&1 || K create namespace "$DATA_NS" >/dev/null   # normally created by deploy/namespaces.yaml
TMP="$(mktemp -d)"; chmod 700 "$TMP"; trap 'rm -rf "$TMP"' EXIT
umask 077
for r in $ROLES; do
  s="${r}-db-credentials"
  if K -n "$DATA_NS" get secret "$s" >/dev/null 2>&1; then echo "secret $DATA_NS/$s exists, kept"; continue; fi
  openssl rand -hex 24 | tr -d '\n' > "$TMP/password"     # hex only: safe inside a connection URI
  printf '%s' "$r" > "$TMP/username"
  K -n "$DATA_NS" create secret generic "$s" --type=kubernetes.io/basic-auth \
    --from-file=username="$TMP/username" --from-file=password="$TMP/password" --dry-run=client -o yaml | K apply -f - >/dev/null
  K -n "$DATA_NS" label secret "$s" cnpg.io/reload=true app.kubernetes.io/part-of=streaminsight --overwrite >/dev/null
  echo "secret $DATA_NS/$s created"
done
rm -f "$TMP/password" "$TMP/username"
