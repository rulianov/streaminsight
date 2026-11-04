#!/usr/bin/env bash
# Install cycle 0 platform components. Needs KUBECONFIG exported (path only; never printed).
# Usage: KUBECONFIG=/path/to/k3s.yaml deploy/platform/install.sh [--dry-run]
set -euo pipefail
cd "$(dirname "$0")"
: "${KUBECONFIG:?export KUBECONFIG=<path to k3s kubeconfig> first}"
# shellcheck source=versions.env
source ./versions.env
DRY=""
[[ "${1:-}" == "--dry-run" ]] && DRY="--dry-run=client"
K="kubectl --kubeconfig=$KUBECONFIG"
H="helm --kubeconfig $KUBECONFIG"

echo ">> namespaces"
$K apply $DRY -f ../namespaces.yaml

echo ">> LiveSource CRD and source-secrets admission policy (cycle 11)"
if [[ -z "$DRY" ]]; then
  $K apply --server-side -f crds/livesources.streaminsight.io.yaml
  $K wait --for condition=established crd/livesources.streaminsight.io --timeout=60s
  $K apply --server-side -f policies/si-source-secrets-guard.yaml
else
  echo "(dry-run) kubectl apply --server-side crds/livesources.streaminsight.io.yaml policies/si-source-secrets-guard.yaml"
fi

echo ">> Gateway API CRDs (installed and owned by the k3s traefik-crd Helm release; do NOT apply upstream CRDs over them)"
$K get crd gateways.gateway.networking.k8s.io httproutes.gateway.networking.k8s.io >/dev/null

echo ">> Traefik config + Gateway"
$K apply $DRY -f gateway/traefik-config.yaml
$K apply $DRY -f gateway/gateway.yaml
if [[ -z "$DRY" ]]; then
  # k3s redeploys Traefik after the HelmChartConfig change; the GatewayClass appears only once the new pod runs.
  sleep 15
  $K -n kube-system rollout status deploy/traefik --timeout=300s
  for _ in $(seq 60); do $K get gatewayclass/traefik >/dev/null 2>&1 && break; sleep 5; done
  $K wait --for=condition=Accepted gatewayclass/traefik --timeout=300s
fi

helm_install() { # name repo-name repo-url chart version ns values
  if [[ -n "$DRY" ]]; then echo "(dry-run) helm upgrade --install $1 $2/$4 --version $5"; return; fi
  helm repo add "$2" "$3" >/dev/null 2>&1 || true
  helm repo update "$2" >/dev/null
  $H upgrade --install "$1" "$2/$4" --version "$5" --namespace "$6" --create-namespace -f "$7" --wait --timeout 10m
}

echo ">> CloudNativePG operator"
helm_install cnpg cnpg https://cloudnative-pg.github.io/charts cloudnative-pg "$CNPG_CHART_VERSION" cnpg-system cnpg/values.yaml
if [[ -z "$DRY" ]]; then
  $K -n cnpg-system rollout status deploy -l app.kubernetes.io/name=cloudnative-pg --timeout=300s
  if [[ "${APPARMOR_UNCONFINED:-}" == "true" ]]; then
    $K patch --local -f cnpg/cluster.yaml --type merge --patch-file cnpg/apparmor-unconfined.patch.yaml -o yaml | $K apply -f -
  else
    $K apply -f cnpg/cluster.yaml
  fi
  $K -n streaminsight-data wait --for=condition=Ready cluster/si-pg --timeout=600s
else
  echo "(dry-run) apply cnpg/cluster.yaml after the operator CRDs exist"
fi

echo ">> NATS JetStream"
helm_install nats nats https://nats-io.github.io/k8s/helm/charts/ nats "$NATS_CHART_VERSION" streaminsight-data nats/values.yaml
if [[ -z "$DRY" ]]; then
  $K -n streaminsight-data delete job nats-streams-bootstrap --ignore-not-found
  $K apply -f nats/streams.yaml
  $K -n streaminsight-data wait --for=condition=complete job/nats-streams-bootstrap --timeout=180s
fi

echo ">> KEDA"
helm_install keda kedacore https://kedacore.github.io/charts keda "$KEDA_CHART_VERSION" keda keda/values.yaml

echo "done. Next: tests/cycle0/run-all.sh"
