#!/usr/bin/env bash
# Create/refresh Secret kaniko-aws from the local aws CLI profile. Credentials are piped in memory
# to kubectl and never written to disk or printed. Re-run when the credentials expire.
# Usage: KUBECONFIG=... AWS_PROFILE=<profile> deploy/kaniko/create-aws-secret.sh
set -euo pipefail
KC=(); [[ -n "${KUBECONFIG:-}" ]] && KC=(--kubeconfig="$KUBECONFIG")   # optional: default kubeconfig otherwise
NS="${NAMESPACE:-streaminsight-build}"
eval "$(aws configure export-credentials --format env)"
args=(--from-literal=AWS_ACCESS_KEY_ID="$AWS_ACCESS_KEY_ID" --from-literal=AWS_SECRET_ACCESS_KEY="$AWS_SECRET_ACCESS_KEY")
[[ -n "${AWS_SESSION_TOKEN:-}" ]] && args+=(--from-literal=AWS_SESSION_TOKEN="$AWS_SESSION_TOKEN")
kubectl ${KC[@]+"${KC[@]}"} -n "$NS" create secret generic kaniko-aws "${args[@]}" \
  --dry-run=client -o yaml | kubectl ${KC[@]+"${KC[@]}"} apply -f - >/dev/null
echo "secret kaniko-aws applied in $NS"
