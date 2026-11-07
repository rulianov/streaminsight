#!/usr/bin/env bash
# Sourced by the cycle 9 (metrics-service + legacy-bridge-metrics) cluster checks. kubectl/helm use the DEFAULT kubeconfig (never read or printed here); set KUBECONFIG only if your setup needs it.
#   L = legacy-core Service (streaminsight-ingest)  P = metrics-service-api Service (streaminsight-staging)  B = legacy-bridge-metrics Service (streaminsight-ingest)
#   The writer has no Service: scripts use its pod IP (writer_ip). Everything is in-cluster; the route is OFF and probe-gateway historyUrl is unchanged until the user approves route-enable.sh.
# Everything that loops runs IN the cluster: tools pod `si9-drv` (metrics-service image: python, psycopg, nats-py, baseline streamscope; DB URL from the service Secret, never printed) in
# streaminsight-staging, and `si9-sqll` (legacy-bridge image, PVC legacy-core-data mounted readOnly, SQLite opened mode=ro) in streaminsight-ingest.
# SAFETY (design 8.3): production (192.0.2.159) is never contacted. Nothing writes to legacy-core's SQLite, restarts or reconfigures legacy-core or an input, calls DELETE /api/database on the staging
# legacy, uses BRIDGE_START=earliest, enables a route or sets historyUrl, or fills the node root disk above 80 %. The shared PostgreSQL and NATS are never taken down: outages, deletes, clean-all, gaps
# and the synthetic 2,000-source load run in the SCRATCH pipeline (scratch NATS, stand-in = baseline streamscope on its own PVC, scratch bridge/writer/api on schema `msscratch`); outages are
# NetworkPolicies on scratch pods only. Scratch objects live in the existing namespaces with label app.kubernetes.io/name=si9-scratch (99-cleanup.sh removes them).
set -uo pipefail
ING_NS="${ING_NS:-streaminsight-ingest}"; STG_NS="${STG_NS:-streaminsight-staging}"; DATA_NS="${DATA_NS:-streaminsight-data}"
K() { kubectl "$@"; }
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm "$@"; }
KS() { K -n "$STG_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }
MS_REL="${MS_REL:-metrics-service}"; LB_REL="${LB_REL:-legacy-bridge-metrics}"
SCR=si9-scratch
ms_image() { KS get deploy metrics-service-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
lb_image() { KI get deploy legacy-bridge-metrics -o jsonpath='{.spec.template.spec.containers[0].image}'; }
core_image() { KI get deploy legacy-core -o jsonpath='{.spec.template.spec.containers[0].image}'; }
writer_ip() { KS get pod -l app.kubernetes.io/name=metrics-service,app.kubernetes.io/component=writer -o jsonpath='{.items[0].status.podIP}'; }
now() { python3 -c "import time;print(time.time())"; }

# ---- tools pods -----------------------------------------------------------------------------------------------------------------
tools_up() {
  if [[ "$(KS get pod si9-drv -o jsonpath='{.status.phase}' 2>/dev/null)" != Running ]]; then
    KS delete pod si9-drv --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si9-drv, labels: { app.kubernetes.io/name: si9-tools } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $(ms_image)
      command: ["sleep", "infinity"]
      env:
        - { name: MS_DB_URL, valueFrom: { secretKeyRef: { name: metrics-service-db, key: uri } } }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 100m, memory: 128Mi }, limits: { memory: 2Gi } }
      volumeMounts: [ { name: work, mountPath: /work } ]
  volumes: [ { name: work, emptyDir: {} } ]
YAML
  fi
  if [[ "$(KI get pod si9-sqll -o jsonpath='{.status.phase}' 2>/dev/null)" != Running ]]; then
    KI delete pod si9-sqll --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si9-sqll, labels: { app.kubernetes.io/name: si9-tools } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $(lb_image)
      command: ["sleep", "infinity"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 1Gi } }
      volumeMounts: [ { name: d, mountPath: /var/lib/streamscope, readOnly: true }, { name: work, mountPath: /work } ]
  volumes: [ { name: d, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } }, { name: work, emptyDir: {} } ]
YAML
  fi
  KS wait --for=condition=Ready pod/si9-drv --timeout=120s >/dev/null && KI wait --for=condition=Ready pod/si9-sqll --timeout=120s >/dev/null || return 1
  sync_scripts
}
sync_scripts() {
  local f
  for f in "$CDIR"/lib9.py "$CDIR"/d_*.py "$CDIR"/s_*.py "$CDIR"/w_*.py; do
    [[ -f "$f" ]] || continue
    KS exec -i si9-drv -- sh -c "cat > /work/$(basename "$f")" < "$f"
    KI exec -i si9-sqll -- sh -c "cat > /work/$(basename "$f")" < "$f"
  done
}
# retry wrapper: kubectl exec streams over the workstation link sometimes die (websocket 1006); only for idempotent reads
retry() { local i rc; for i in 1 2 3 4; do "$@" && return 0; rc=$?; sleep 2; done; return $rc; }
drv() { K -n "$STG_NS" exec -i si9-drv -- python /work/"$@"; }
drvr() { retry drv "$@"; }
sqll() { K -n "$ING_NS" exec -i si9-sqll -- python /work/"$@"; }
sqllr() { retry sqll "$@"; }
# drv_checks <script> args... : runs an in-cluster script that prints PASS:/FAIL: lines, relays them and tallies
drv_checks() {
  local out rc; out=$(drv "$@" 2>&1); rc=$?
  printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:' | grep -v '^  *$'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:')))
  printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
  (( rc == 0 )) || { bad "$* exited $rc"; }
}
# background in-cluster job in si9-drv: bg_start <name> <script args...>; bg_wait <name> <seconds>; output /work/<name>.out
bg_start() { local n="$1"; shift; KS exec si9-drv -- sh -c "rm -f /work/$n.out /work/$n.done; (python /work/$* > /work/$n.out 2>&1; echo \$? > /work/$n.done) >/dev/null 2>&1 &"; }
bg_wait() { local n="$1" t="$2" i; for ((i=0; i<t; i+=5)); do [[ -n "$(KS exec si9-drv -- sh -c "cat /work/$n.done 2>/dev/null" 2>/dev/null)" ]] && return 0; sleep 5; done; return 1; }
bg_out() { retry KS exec si9-drv -- sh -c "cat /work/$1.out"; }
bg_tally() { local out; out=$(bg_out "$1"); printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'; }

bstatus() { retry drv d_tool.py bstatus; }
pstats() { retry drv d_tool.py pstats; }
wait_lag() { local t="${1:-60}" i; for ((i=0; i<t; i+=2)); do drv d_tool.py caughtup >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }
rev_of() { HELM -n "$1" history "$2" -o json | jq -r 'map(select(.status=="deployed"))|.[-1].revision'; }
tools_ok() { KS get pod si9-drv >/dev/null 2>&1 && KI get pod si9-sqll >/dev/null 2>&1; }
# SQL on the real database (read only use) / on the scratch schema
sql() { drvr d_tool.py sql public "$1"; }
ssql() { drvr d_tool.py sql msscratch "$1"; }

# ---- fault log for the 24 h soak: scripts that inject faults on the REAL pipeline record their window in ConfigMap cycle9-soak-results (fault-<name>-<start epoch>) ----
FAULT_NAME=""; FAULT_T0=""
fault_begin() { FAULT_NAME="$1"; FAULT_T0=$(date +%s); }
fault_end() { [[ -n "$FAULT_NAME" ]] && KS patch cm cycle9-soak-results --type merge -p "{\"data\":{\"fault-$FAULT_NAME-$FAULT_T0\":\"$(date -u -r "$FAULT_T0" +%FT%TZ) .. $(date -u +%FT%TZ)\"}}" >/dev/null 2>&1; FAULT_NAME=""; return 0; }
finish() { fault_end; echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
# Steps that need the user's approval (design section 11, Q2/Q3/Q5) refuse to run without it.
need_approval() { [[ "${I_HAVE_USER_APPROVAL:-}" == "$1" ]] || { echo "REFUSED: $2 needs the user's approval; rerun with I_HAVE_USER_APPROVAL=$1 only after the user said yes" >&2; exit 3; }; }
