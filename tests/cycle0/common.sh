# Sourced by the cycle 0 checks. Requires KUBECONFIG (path only; never printed).
# Optional env:
#   NODE_NAME (default tsanalyzer)  NODE_SSH (default rulianov@192.0.2.105)
#   ING_NS (streaminsight-ingest)   STG_NS (streaminsight-staging)   DATA_NS (streaminsight-data)
#   LEGACY_IMAGE  full ref of the legacy-core image (needed by 04/05)
#   GATEWAY_URL   (default http://192.0.2.105)   P99_LIMIT_MS (default 20)
set -uo pipefail
: "${KUBECONFIG:?export KUBECONFIG=<path to k3s kubeconfig>}"
NODE_NAME="${NODE_NAME:-tsanalyzer}"
NODE_SSH="${NODE_SSH:-rulianov@192.0.2.105}"
ING_NS="${ING_NS:-streaminsight-ingest}"
STG_NS="${STG_NS:-streaminsight-staging}"
DATA_NS="${DATA_NS:-streaminsight-data}"
GATEWAY_URL="${GATEWAY_URL:-http://192.0.2.105}"
P99_LIMIT_MS="${P99_LIMIT_MS:-20}"
K() { kubectl --kubeconfig="$KUBECONFIG" "$@"; }
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
check() { # check "description" cmd...
  local d="$1"; shift
  if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi
}
finish() { echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
# run_pod <name> <ns> <image> [kubectl run overrides json] -- cmd...   (runs to completion, prints logs, deletes pod)
run_pod() {
  local name="$1" ns="$2" image="$3" overrides="$4"; shift 4
  K -n "$ns" delete pod "$name" --ignore-not-found --wait=true >/dev/null 2>&1
  K -n "$ns" run "$name" --image="$image" --restart=Never --rm -i --quiet \
    --overrides="$overrides" -- "$@"
}
