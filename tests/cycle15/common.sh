#!/usr/bin/env bash
# Sourced by the cycle 15 (health-service + node-agent) cluster gates. WRITTEN, NOT RUN by the coder. Uses the DEFAULT kubeconfig (never read, printed or passed with a flag).
#   ING = streaminsight-ingest (the MAIN releases `health-service` and `node-agent`, routes OFF)   SCR = si-c15-scratch (the scratch release `health-service-c15`, stub owners,
#   the driver pod si15-drv).  bash 3.2 / BSD userland compatible (macOS workstation); every cluster-side driver runs INSIDE a pod, never as a workstation loop.
# SAFETY (design section 10): (1) clean-database tests ONLY against the scratch release with stub owners: the driver never sends DELETE /api/database to legacy-core or the
# main release, and never POSTs to the main release; (2) G4 (deliberate UDP drops) only while the notifier has no enabled channel, else G4_APPROVED=yes (the user's go-ahead);
# (3) the main release keeps its routes OFF until 17-g17-routes.sh with ROUTES_APPROVED=yes; (4) production 192.0.2.159 is never contacted (refused below); (5) the one write
# against a production bucket (events-bridge cursor purge) is only in 10b-switch-real.sh behind SWITCH_APPROVED=yes.
set -uo pipefail
ING="${ING:-streaminsight-ingest}"; STG="${STG:-streaminsight-staging}"; SCR="${SCR:-si-c15-scratch}"; DATA_NS="${DATA_NS:-streaminsight-data}"
MAIN="${MAIN:-health-service}"; AGENT="${AGENT:-node-agent}"; REL="${REL:-health-service-c15}"; NODE="${NODE:-tsanalyzer}"; NODE_SSH="${NODE_SSH:-rulianov@192.0.2.105}"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; ROOT="$(cd "$CDIR/../.." && pwd)"
LOCAL="$CDIR/.local"; mkdir -p "$LOCAL"
case "${GATEWAY_URL:-}${LEGACY_URL:-}${HS_URL:-}" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
K() { kubectl "$@"; }
KI() { K -n "$ING" "$@"; }
KC() { K -n "$SCR" "$@"; }
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
finish() { echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
wait_for() {      # wait_for <seconds> <description> <command...>: poll every 2 s
  local t="$1" d="$2" i; shift 2
  for ((i=0; i<t; i+=2)); do "$@" >/dev/null 2>&1 && return 0; sleep 2; done
  echo "  (timeout waiting for: $d)"; return 1
}
jqchk() { local d="$1" j="$2" f="$3"; if jq -e "$f" >/dev/null 2>&1 <<<"$j"; then ok "$d"; else bad "$d"; fi; }          # jqchk "<description>" "<json>" '<jq filter that must be true>'
retry() { local n="$1" i; shift; for ((i=0; i<n; i++)); do "$@" && return 0; sleep 2; done; return 1; }       # read-only kubectl exec calls are retried (cycle 6 lesson)

# ---- the driver pod runs lib15.py (python on stdin); its PASS:/FAIL: lines are counted here -------------------------------------------------------------------------------
drv() {
  local out rc; out="$(KC exec -i si15-drv -- python - "$@" < "$CDIR/lib15.py" 2>&1)"; rc=$?
  echo "$out"; PASS=$((PASS + $(grep -c '^PASS:' <<<"$out"))); FAIL=$((FAIL + $(grep -c '^FAIL:' <<<"$out"))); return $rc
}
drv_bg() { KC exec -i si15-drv -- python - "$@" < "$CDIR/lib15.py"; }     # stdout only, for capture ($(drv_bg ...)) or a background redirect; not counted
drv_json() { local out; out="$(drv_bg "$@" 2>/dev/null | head -1)"; echo "$out"; }

# ---- the releases -------------------------------------------------------------------------------------------------------------------------------------------------------
pods() { KC get pods -l "app.kubernetes.io/instance=$REL,app.kubernetes.io/name=health-service" -o json | jq -r '.items[]|select(.metadata.deletionTimestamp==null)|.metadata.name'; }
main_pods() { KI get pods -l "app.kubernetes.io/instance=$MAIN,app.kubernetes.io/name=health-service" -o json | jq -r '.items[]|select(.metadata.deletionTimestamp==null)|.metadata.name'; }
leader() { KC get lease "$REL" -o jsonpath='{.spec.holderIdentity}' 2>/dev/null; }
epoch() { drv_json db-query sql="SELECT epoch FROM leader WHERE id=1" | jq -r '.[0][0]'; }
kill_pod() { KC delete pod "$1" --force --grace-period=0 --wait=false >/dev/null 2>&1; }         # SIGKILL-like
pod_metric() {   # pod_metric <ns> <pod> <regex>: the value of one series (summed over label sets)
  K get --raw "/api/v1/namespaces/$1/pods/$2:8080/proxy/metrics" 2>/dev/null | awk -v p="^$3" '$0 ~ p && $0 !~ /^#/ {s += $NF} END {printf "%g\n", s}'; }
api() { KC exec si15-drv -- python -c "import urllib.request;print(urllib.request.urlopen('$1',timeout=10).read().decode())"; }   # GET through the driver pod
hs() { api "http://$REL.$SCR.svc$1"; }
mainapi() { api "http://$MAIN.$ING.svc$1"; }
node_sh() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "$@"; }         # READ-ONLY commands on the k3s node only (cat /proc/..., journalctl -k); never a write
listen_bg() {    # listen_bg <file> <seconds> <subjects>: capture events into <file> in the background
  ( drv_bg listen "subjects=$3" "seconds=$2" 2>/dev/null | grep -v '^-- ' > "$1" ) &    # the driver's "-- listen: 0 passed, 0 failed" trailer is dropped: the file is ONE JSON array (round 3: it caused the jq parse errors in G11)
}
codes_in() { jq -r '.[]|.env.data.code' "$1" 2>/dev/null | sort | tr '\n' ' ' | sed 's/ $//'; }          # sorted event codes of a listen capture

# ---- LiveSource stubs that the CRD accepts (deploy/platform/crds/livesources.streaminsight.io.yaml: required spec.interface, expectedBitrateBps, captureSeconds, limits, link, position) ----
# livesource_yaml <cr-name> <sourceId> <displayName> <url> <true|false> <position> [namespace]; strings are always QUOTED ("off" / "on" would be YAML booleans).
livesource_yaml() {
  cat <<YAML
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: { name: "$1", namespace: "${7:-$SCR}" }
spec:
  sourceId: "$2"
  displayName: "$3"
  url: "$4"
  interface: "bond0"
  enabled: $5
  expectedBitrateBps: 5000000
  captureSeconds: 60
  position: $6
  limits: { bitrateTolerancePercent: 10, dfMs: 50, pcrJitterMs: 5, pcrAccuracyAlarm: false }
  link: { mode: caller, latencyMs: 120, encryptionBits: 0, ristBufferMs: 1000 }
YAML
}
