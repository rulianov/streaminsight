#!/usr/bin/env bash
# Sourced by the cycle 10 (notification-service) cluster gates. WRITTEN, NOT RUN by the coder. Uses the DEFAULT kubeconfig (never read, printed or passed with a flag).
#   STG = streaminsight-staging (the main release, `notification-service`, enabled=false, route OFF)   SCR = si-c10-scratch (the scratch release `notification-service-c10`,
#   the mock webhook, the driver pod si10-drv)
# SAFETY (design section 10): (1) only FAKE webhook URLs / tokens (lib10.py constants and generated canaries) are ever stored in a Secret; (2) every test channel lives in the scratch
# release, which runs NT_TEST_MODE=true with NT_TEST_REDIRECT to the in-cluster mock and has no internet egress (NetworkPolicy, proven by 00-preconditions.sh); (3) the main release stays
# enabled=false with 0 channels and its route OFF; (4) production gets GET requests only, and staging legacy-core's notification settings are never changed.
set -uo pipefail
STG="${STG:-streaminsight-staging}"; SCR="${SCR:-si-c10-scratch}"; DATA_NS="${DATA_NS:-streaminsight-data}"; ING_NS="${ING_NS:-streaminsight-ingest}"
REL="${REL:-notification-service-c10}"; MAIN="${MAIN:-notification-service}"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; ROOT="$(cd "$CDIR/../.." && pwd)"
LOCAL="$CDIR/.local"; mkdir -p "$LOCAL"
case "${GATEWAY_URL:-}${LEGACY_URL:-}" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
K() { kubectl "$@"; }
KS() { K -n "$STG" "$@"; }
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

# ---- the driver pod runs lib10.py (python on stdin); its output lines PASS:/FAIL: are counted here ----------------------------------------------------------------------
drv() {
  local out rc; out="$(KC exec -i si10-drv -- python - "$@" < "$CDIR/lib10.py" 2>&1)"; rc=$?
  echo "$out"; PASS=$((PASS + $(grep -c '^PASS:' <<<"$out"))); FAIL=$((FAIL + $(grep -c '^FAIL:' <<<"$out"))); return $rc
}
drv_bg() { KC exec -i si10-drv -- python - "$@" < "$CDIR/lib10.py"; }     # for background runs: output goes to the caller's redirect, counted by the caller

# ---- the scratch release -------------------------------------------------------------------------------------------------------------------------------------------------
pods() { KC get pods -l "app.kubernetes.io/instance=$REL,app.kubernetes.io/name=notification-service" -o json | jq -r '.items[]|select(.metadata.deletionTimestamp==null)|.metadata.name'; }
leader() { KC get lease "$REL" -o jsonpath='{.spec.holderIdentity}' 2>/dev/null; }
epoch() { drv_bg status 2>/dev/null | head -1 | jq -r '.epoch'; }
kill_pod() { KC delete pod "$1" --force --grace-period=0 --wait=false >/dev/null 2>&1; }    # SIGKILL-like: the in-doubt window is real
pod_metric() {   # pod_metric <pod> <regex>: the value of one series
  K get --raw "/api/v1/namespaces/$SCR/pods/$1:8080/proxy/metrics" 2>/dev/null | awk -v p="^$2" '$0 ~ p && $0 !~ /^#/ {s += $NF} END {printf "%g\n", s}'; }
indoubt_total() { local p s=0; for p in $(pods); do s=$(awk -v a="$s" -v b="$(pod_metric "$p" 'notify_indoubt_total')" 'BEGIN{print a+b}'); done; echo "$s"; }
outbox_idle() { [[ "$(drv_bg status 2>/dev/null | head -1 | jq -r '(.outbox.queued + .outbox.sending)')" == 0 ]]; }
settings() { drv settings "$@" >/dev/null; }                                                      # settings channels=aaaaaaaa prefix=c10-x n=50 extra='{"group_window_s":0}'
mock_reset() { drv mock-reset >/dev/null; }
mock_script() { drv mock-script "replies=$1" >/dev/null; }
mock_count() { drv_bg mock-requests 2>/dev/null | head -1 | jq '[.[]|select(.path|startswith("/services/") or startswith("/workflows/") or startswith("/bot"))]|length'; }
mock_reqs() { drv_bg mock-requests "$@" 2>/dev/null | head -1; }
count_body() { mock_reqs | jq --arg s "$1" '[.[]|select((.body|fromjson?|tojson)|contains($s))]|length'; }          # requests whose DECODED body contains the text (raw bodies carry \\u00d7 for the multiplication sign)
body_count_is() { [[ "$(count_body "$1")" == "$2" ]]; }
api() { KC exec si10-drv -- python -c "import urllib.request;print(urllib.request.urlopen('http://$REL.$SCR.svc$1',timeout=10).read().decode())"; }   # GET through the driver pod
deliveries() { api "/v1/notifications/deliveries?limit=100"; }
deliveries_jq() { deliveries | jq -e "$1"; }                                                       # check "..." deliveries_jq '<filter that must be true>'
mock_jq() { mock_reqs | jq -e "$1"; }
