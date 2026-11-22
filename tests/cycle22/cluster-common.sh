#!/usr/bin/env bash
# Sourced by the cycle 22 W4/W5 cluster gates (report-service, metrics-service report aggregates, owner endpoints). WRITTEN, NOT RUN by the coder.
# Uses the DEFAULT kubeconfig (never read, printed or passed with a flag). bash 3.2 / BSD userland compatible. Every HTTP call runs INSIDE the
# driver pod si22-drv (python image with no extra packages) through cluster-driver.py, never from the workstation.
# SAFETY: (1) production 192.0.2.159 is never contacted (refused below); (2) no mail is sent unless SCHED_APPROVED=yes and MAIL_DEST names a TEST email
# destination the user created (the cycle 17 Mailpit method); (3) routes stay OFF (route.enabled=false) unless ROUTES_APPROVED=yes; (4) report
# definitions created by the gates are named "c22-gate-*" and deleted by cluster-99-cleanup.sh; nothing else is written.
set -uo pipefail
STG="${STG:-streaminsight-staging}"; ING="${ING:-streaminsight-ingest}"; DATA_NS="${DATA_NS:-streaminsight-data}"
RP="${RP:-report-service}"; DRV="${DRV:-si22-drv}"
RP_URL="${RP_URL:-http://report-service.$STG.svc}"; MS_URL="${MS_URL:-http://metrics-service-api.$STG.svc}"
AL_URL="${AL_URL:-http://alarm-service-api.$STG.svc}"; SC_URL="${SC_URL:-http://scte35-service-api.$STG.svc}"
HS_URL="${HS_URL:-http://health-service.$STG.svc}"; NT_URL="${NT_URL:-http://notification-service.$STG.svc}"
LEGACY_URL="${LEGACY_URL:-http://legacy-core.$ING.svc.cluster.local}"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; LOCAL="$CDIR/.local"; mkdir -p "$LOCAL"
case "${RP_URL}${MS_URL}${LEGACY_URL}${GATEWAY_URL:-}" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
K() { kubectl "$@"; }
KS() { K -n "$STG" "$@"; }
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
finish() { echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
jqchk() { local d="$1" j="$2" f="$3"; if jq -e "$f" >/dev/null 2>&1 <<<"$j"; then ok "$d"; else bad "$d"; fi; }
wait_for() { local t="$1" d="$2" i; shift 2; for ((i=0; i<t; i+=2)); do "$@" >/dev/null 2>&1 && return 0; sleep 2; done; echo "  (timeout waiting for: $d)"; return 1; }
# the driver: `drv <command> key=value ...` prints JSON lines and PASS:/FAIL: lines (counted here)
drv() {
  local out rc; out="$(KS exec -i "$DRV" -- python - "$@" < "$CDIR/cluster-driver.py" 2>&1)"; rc=$?
  echo "$out"; PASS=$((PASS + $(grep -c '^PASS:' <<<"$out"))); FAIL=$((FAIL + $(grep -c '^FAIL:' <<<"$out"))); return $rc
}
drv_json() { KS exec -i "$DRV" -- python - "$@" < "$CDIR/cluster-driver.py" 2>/dev/null | grep -v '^PASS:\|^FAIL:\|^-- ' | head -1; }
get() { drv_json get url="$1"; }                       # -> {"status": n, "body": ...}
post() { drv_json post url="$1" json="$2"; }
ensure_driver() {
  KS get pod "$DRV" >/dev/null 2>&1 && return 0
  KS run "$DRV" --image=python:3.12-slim --restart=Never --labels=app.kubernetes.io/part-of=streaminsight-test --command -- sleep 86400 >/dev/null
  KS wait --for=condition=Ready "pod/$DRV" --timeout=120s >/dev/null
}
rp_pods() { KS get pods -l "app.kubernetes.io/name=report-service" -o json | jq -r '.items[]|select(.metadata.deletionTimestamp==null)|.metadata.name'; }
