#!/usr/bin/env bash
# C2 pilot (A1 + A4): kwok v0.8.0, ONE fake node, 50 pods, 15 min. Checks real pod networking and the 13 real sources are unchanged and no k3s/flannel errors above baseline.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A4
KWOK_VERSION="${KWOK_VERSION:-v0.8.0}"
[ "$(g0 .pods_at_g0)" != null ] || { echo "run 00-g0-preconditions.sh first" >&2; exit 2; }
echo "== kwok $KWOK_VERSION in-cluster (pinned manifests in deploy/si-loadgen/kwok/; fetched ONCE by the tester, reviewed, then applied)"
[ -d "$ROOT/deploy/si-loadgen/kwok" ] || { echo "deploy/si-loadgen/kwok/ is missing: the tester vendors the pinned kwok $KWOK_VERSION manifests there first (not fetched by this script)" >&2; exit 2; }
K apply -f "$ROOT/deploy/si-loadgen/kwok/00-crd-stage.yaml" || { bad "kwok CRD apply"; finish; exit 1; }
K wait --for=condition=established crd/stages.kwok.x-k8s.io --timeout=60s >/dev/null || { bad "Stage CRD not established"; finish; exit 1; }
K apply -f "$ROOT/deploy/si-loadgen/kwok/" || { bad "kwok apply"; finish; exit 1; }
wait_for 120 "kwok controller ready" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSC get deploy kwok-controller -o json | jq -e '.status.readyReplicas==1' >/dev/null"
ensure_fake_nodes 1 || { bad "fake node apply"; finish; exit 1; }
BEFORE_REAL="$(K -n streaminsight-ingest get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[].status.containerStatuses[]?.restartCount]|add')"
prep_cp 1 1
echo "pilot: 50 fake sources for 15 min (driver stage C2P is the 50-pod plan)"
run_stage C2P || bad "driver start"
wait_stage C2P 1500 || echo "(pilot driver not finished)"
AFTER_REAL="$(K -n streaminsight-ingest get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq '[.items[].status.containerStatuses[]?.restartCount]|add')"
[ "$BEFORE_REAL" = "$AFTER_REAL" ] && ok "real probes: restarts unchanged ($AFTER_REAL)" || bad "real probe restarts $BEFORE_REAL -> $AFTER_REAL"
[ "$(guard_state)" = run ] && ok "guard still run" || bad "guard state $(guard_state)"
node_sh "journalctl -u k3s --since '-20min' --no-pager 2>/dev/null | grep -ci 'flannel.*error\|kube-router.*error'" | { read n; [ "${n:-0}" -le "${C14_K3S_ERR_BASELINE:-0}" ] && ok "no k3s/flannel errors above baseline ($n)" || bad "k3s/flannel errors: $n"; }
finish
