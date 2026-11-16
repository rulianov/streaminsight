#!/usr/bin/env bash
# Install the StreamInsight platform: namespaces, PriorityClass, CRDs, admission policy, Gateway, CloudNativePG + the si-pg
# cluster, NATS JetStream + streams, KEDA. Idempotent: re-running converges. Needs KUBECONFIG exported (path only; never printed).
#
#   KUBECONFIG=/path/to/kubeconfig deploy/platform/install.sh [--dry-run]
#
# Site values (hostname, class names, NFS, ...) are in deploy/platform/site.env and can be overridden from the environment.
# k3s specifics (Traefik HelmChartConfig, kube-system rollout) run only when the k3s HelmChartConfig CRD exists; on any other
# cluster install your Gateway controller first (see docs/deployment-guide.md section 5.2) and this script only creates the Gateway.
set -euo pipefail
cd "$(dirname "$0")"
: "${KUBECONFIG:?export KUBECONFIG=<path to the kubeconfig> first}"
# shellcheck source=versions.env
source ./versions.env
# shellcheck source=site.env
source ./site.env
DRY=""
[[ "${1:-}" == "--dry-run" ]] && DRY="--dry-run=client"
K="kubectl --kubeconfig=$KUBECONFIG"
H="helm --kubeconfig $KUBECONFIG"
TMPD="$(mktemp -d)"; trap 'rm -rf "$TMPD"' EXIT

echo ">> namespaces"
$K apply $DRY -f ../namespaces.yaml

echo ">> PriorityClass si-probe (probe pods, plan 5.4)"
$K apply $DRY -f priorityclasses.yaml

echo ">> LiveSource and ProbeRollout CRDs, source-secrets admission policy"
if [[ -z "$DRY" ]]; then
  # Helm never installs or upgrades CRDs: they are applied here, server-side, before any chart that uses them.
  for crd in livesources proberollouts; do
    $K apply --server-side -f "crds/${crd}.streaminsight.io.yaml"
    $K wait --for condition=established "crd/${crd}.streaminsight.io" --timeout=60s
  done
  $K apply --server-side -f policies/si-source-secrets-guard.yaml
else
  echo "(dry-run) kubectl apply --server-side crds/livesources.streaminsight.io.yaml crds/proberollouts.streaminsight.io.yaml policies/si-source-secrets-guard.yaml"
fi

helm_install() { # name repo-name repo-url chart version ns values [extra helm args...]
  local name=$1 repo=$2 url=$3 chart=$4 ver=$5 ns=$6 vals=$7; shift 7
  if [[ -n "$DRY" ]]; then echo "(dry-run) helm upgrade --install $name $repo/$chart --version $ver"; return; fi
  helm repo add "$repo" "$url" >/dev/null 2>&1 || true
  helm repo update "$repo" >/dev/null
  $H upgrade --install "$name" "$repo/$chart" --version "$ver" --namespace "$ns" --create-namespace -f "$vals" "$@" --wait --timeout 10m
}

if [[ "$INSTALL_NFS_CSI" == "true" ]]; then
  echo ">> NFS CSI driver ${NFS_CSI_CHART_VERSION} and CSIDriver fsGroupPolicy=None"
  helm_install csi-driver-nfs csi-driver-nfs "$NFS_CSI_REPO" csi-driver-nfs "$NFS_CSI_CHART_VERSION" kube-system /dev/null
  [[ -z "$DRY" ]] && KUBECONFIG="$KUBECONFIG" storage/fix-nfs-csidriver.sh
fi
if [[ "$INSTALL_NFS_STORAGECLASS" == "true" ]]; then
  echo ">> StorageClass $RWX_STORAGE_CLASS (NFS ${NFS_SERVER}:${NFS_SHARE})"
  sed -e "s|__NAME__|${RWX_STORAGE_CLASS}|" -e "s|__NFS_SERVER__|${NFS_SERVER}|" -e "s|__NFS_SHARE__|${NFS_SHARE}|" \
      -e "s|__DEFAULT__|\"${NFS_DEFAULT_CLASS}\"|" storage/nfs-storageclass.yaml.tmpl | $K apply $DRY -f -
fi

echo ">> Gateway API CRDs (must exist; on k3s they belong to the traefik-crd Helm release: do NOT apply upstream CRDs over them)"
$K get crd gateways.gateway.networking.k8s.io httproutes.gateway.networking.k8s.io >/dev/null

if $K get crd helmchartconfigs.helm.cattle.io >/dev/null 2>&1; then
  echo ">> k3s: Traefik config (Gateway API provider, no upload timeouts)"
  $K apply $DRY -f gateway/traefik-config.yaml
  if [[ -z "$DRY" ]]; then sleep 15; $K -n kube-system rollout status deploy/traefik --timeout=300s; fi
else
  echo ">> not k3s: skipping gateway/traefik-config.yaml. Your Gateway controller needs the Gateway API provider enabled and NO"
  echo "   request-body limit and read/write timeouts disabled for 50 GiB uploads (deploy/platform/gateway/traefik-config.yaml shows the Traefik settings)."
fi

echo ">> Gateway streaminsight (class $GATEWAY_CLASS, port $GATEWAY_PORT, hostname '${GATEWAY_HOSTNAME}')"
if [[ -z "$GATEWAY_HOSTNAME" ]]; then
  echo "WARNING: no listener hostname. The legacy-core route is a catch-all (PathPrefix /) and will answer EVERY host on this ingress IP." >&2
  host_json='null'
else
  host_json="\"${GATEWAY_HOSTNAME}\""
fi
$K patch --local -f gateway/gateway.yaml --type merge -o yaml -p "{\"spec\":{\"gatewayClassName\":\"${GATEWAY_CLASS}\",\"listeners\":[{\"name\":\"http\",\"port\":${GATEWAY_PORT},\"hostname\":${host_json},\"protocol\":\"HTTP\",\"allowedRoutes\":{\"namespaces\":{\"from\":\"Selector\",\"selector\":{\"matchLabels\":{\"app.kubernetes.io/part-of\":\"streaminsight\"}}}}}]}}" \
  > "$TMPD/gateway.yaml"
$K apply $DRY -f "$TMPD/gateway.yaml"
if [[ -z "$DRY" ]]; then
  for _ in $(seq 60); do $K get "gatewayclass/${GATEWAY_CLASS}" >/dev/null 2>&1 && break; sleep 5; done
  $K wait --for=condition=Accepted "gatewayclass/${GATEWAY_CLASS}" --timeout=300s
fi

echo ">> CloudNativePG operator"
helm_install cnpg cnpg https://cloudnative-pg.github.io/charts cloudnative-pg "$CNPG_CHART_VERSION" cnpg-system cnpg/values.yaml
if [[ -z "$DRY" ]]; then
  $K -n cnpg-system rollout status deploy -l app.kubernetes.io/name=cloudnative-pg --timeout=300s
  echo ">> managed-role password Secrets (random, never printed, existing ones kept)"
  KUBECONFIG="$KUBECONFIG" cnpg/create-role-secrets.sh
  # Cluster manifest with the site values: storage class, and AppArmor (APPARMOR_UNCONFINED=true keeps the Unconfined profile for
  # PostgreSQL, anything else REMOVES podSecurityContext so the operator defaults apply).
  cp cnpg/cluster.yaml "$TMPD/cluster.yaml"
  patch_cluster() { $K patch --local -f "$TMPD/cluster.yaml" --type merge -o yaml "$@" > "$TMPD/cluster.next" && mv "$TMPD/cluster.next" "$TMPD/cluster.yaml"; }
  patch_cluster -p "{\"spec\":{\"storage\":{\"storageClass\":\"${FAST_STORAGE_CLASS}\"},\"walStorage\":{\"storageClass\":\"${FAST_STORAGE_CLASS}\"}}}"
  if [[ "${APPARMOR_UNCONFINED:-}" == "true" ]]; then
    patch_cluster --patch-file cnpg/apparmor-unconfined.patch.yaml
  else
    patch_cluster -p '{"spec":{"podSecurityContext":null}}'
  fi
  $K apply -f "$TMPD/cluster.yaml"
  $K -n streaminsight-data wait --for=condition=Ready cluster/si-pg --timeout=600s
  if [[ "$INSTALL_PGDUMP_CRONJOBS" == "true" ]]; then
    echo ">> pg_dump CronJobs (optional backups)"
    sed -e "s|__RWX_STORAGE_CLASS__|${RWX_STORAGE_CLASS}|" -e 's|__SIZE__|20Gi|' cnpg/backup/pgdump-cronjobs.yaml.tmpl | $K apply -f -
  fi
else
  echo "(dry-run) create-role-secrets.sh, then apply cnpg/cluster.yaml (storage class ${FAST_STORAGE_CLASS}) after the operator CRDs exist"
fi

echo ">> NATS JetStream"
helm_install nats nats https://nats-io.github.io/k8s/helm/charts/ nats "$NATS_CHART_VERSION" streaminsight-data nats/values.yaml \
  --set "config.jetstream.fileStore.pvc.storageClassName=${FAST_STORAGE_CLASS}"
if [[ -z "$DRY" ]]; then
  $K -n streaminsight-data delete job nats-streams-bootstrap --ignore-not-found
  $K apply -f nats/streams.yaml
  $K -n streaminsight-data wait --for=condition=complete job/nats-streams-bootstrap --timeout=180s
fi

echo ">> KEDA"
helm_install keda kedacore https://kedacore.github.io/charts keda "$KEDA_CHART_VERSION" keda keda/values.yaml

echo "done. Next: docs/deployment-guide.md section 5.6 (si-media) onward, or tests/cycle0/run-all.sh"
