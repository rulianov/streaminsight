#!/usr/bin/env bash
# Sourced by the cycle 8 (scte35-service + legacy-bridge-scte35) cluster checks. kubectl/helm use the DEFAULT kubeconfig (never read or printed here); set KUBECONFIG only if your setup needs it.
#   L = legacy-core Service (streaminsight-ingest)  P = scte35-service-api Service (streaminsight-staging)  B = legacy-bridge-scte35 Service  (all in-cluster; the route is OFF, no gateway)
# Everything that loops runs IN the cluster: tools pod `si8-drv` (scte35-service image: python, psycopg, nats-py; DB URL from the service Secret, never printed) in streaminsight-staging, and
# `si8-sqll` (legacy-bridge image, PVC legacy-core-data mounted readOnly, SQLite opened mode=ro) in streaminsight-ingest.
# SAFETY: production (192.0.2.159) is never contacted. Nothing writes to legacy-core's SQLite, restarts or deletes in legacy-core. The shared PostgreSQL and NATS are never taken down: outages, stream gaps,
# deletes, clean-all and the purge fan-out run in the SCRATCH pipeline (scratch NATS, scratch legacy stand-in = baseline streamscope on its own PVC, scratch bridge/ingest/api on schema `scscratch`,
# scratch ts-analysis on schema `tascratch`); outages are NetworkPolicies on scratch pods only. No namespace or other cluster-scoped object is created: scratch objects live in the existing
# namespaces with label app.kubernetes.io/name=si8-scratch (99-cleanup.sh removes them).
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
SC_REL="${SC_REL:-scte35-service}"; LB_REL="${LB_REL:-legacy-bridge-scte35}"
SCR=si8-scratch
sc_image() { KS get deploy scte35-service-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
lb_image() { KI get deploy legacy-bridge-scte35 -o jsonpath='{.spec.template.spec.containers[0].image}'; }
core_image() { KI get deploy legacy-core -o jsonpath='{.spec.template.spec.containers[0].image}'; }
ta_image() { KI get deploy ts-analysis-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
now() { python3 -c "import time;print(time.time())"; }

# ---- tools pods -----------------------------------------------------------------------------------------------------------------
tools_up() {
  if [[ "$(KS get pod si8-drv -o jsonpath='{.status.phase}' 2>/dev/null)" != Running ]]; then
    KS delete pod si8-drv --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si8-drv, labels: { app.kubernetes.io/name: si8-tools } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $(sc_image)
      command: ["sleep", "infinity"]
      env:
        - { name: SC_DB_URL, valueFrom: { secretKeyRef: { name: scte35-service-db, key: uri } } }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 100m, memory: 128Mi }, limits: { memory: 1Gi } }
      volumeMounts: [ { name: work, mountPath: /work } ]
  volumes: [ { name: work, emptyDir: {} } ]
YAML
  fi
  if [[ "$(KI get pod si8-sqll -o jsonpath='{.status.phase}' 2>/dev/null)" != Running ]]; then
    KI delete pod si8-sqll --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si8-sqll, labels: { app.kubernetes.io/name: si8-tools } }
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
      resources: { requests: { cpu: 20m, memory: 64Mi }, limits: { memory: 512Mi } }
      volumeMounts: [ { name: d, mountPath: /var/lib/streamscope, readOnly: true }, { name: work, mountPath: /work } ]
  volumes: [ { name: d, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } }, { name: work, emptyDir: {} } ]
YAML
  fi
  KS wait --for=condition=Ready pod/si8-drv --timeout=120s >/dev/null && KI wait --for=condition=Ready pod/si8-sqll --timeout=120s >/dev/null || return 1
  sync_scripts
}
sync_scripts() {
  local f
  for f in "$CDIR"/lib8.py "$CDIR"/d_*.py "$CDIR"/s_*.py "$CDIR"/w_*.py; do
    [[ -f "$f" ]] || continue
    KS exec -i si8-drv -- sh -c "cat > /work/$(basename "$f")" < "$f"
    KI exec -i si8-sqll -- sh -c "cat > /work/$(basename "$f")" < "$f"
  done
}
# retry wrapper: kubectl exec streams over the workstation link sometimes die (websocket 1006); only for idempotent reads
retry() { local i rc; for i in 1 2 3 4; do "$@" && return 0; rc=$?; sleep 2; done; return $rc; }
drv() { K -n "$STG_NS" exec -i si8-drv -- python /work/"$@"; }
drvr() { retry drv "$@"; }
sqll() { K -n "$ING_NS" exec -i si8-sqll -- python /work/"$@"; }
sqllr() { retry sqll "$@"; }
# drv_checks <script> args... : runs an in-cluster script that prints PASS:/FAIL: lines, relays them and tallies
drv_checks() {
  local out rc; out=$(drv "$@" 2>&1); rc=$?
  printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:' | grep -v '^  *$'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:')))
  printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
  (( rc == 0 )) || { bad "$* exited $rc"; }
}
# background in-cluster job in si8-drv: bg_start <name> <script args...>; bg_wait <name> <seconds>; output /work/<name>.out
bg_start() { local n="$1"; shift; KS exec si8-drv -- sh -c "rm -f /work/$n.out /work/$n.done; (python /work/$* > /work/$n.out 2>&1; echo \$? > /work/$n.done) >/dev/null 2>&1 &"; }
bg_wait() { local n="$1" t="$2" i; for ((i=0; i<t; i+=5)); do [[ -n "$(KS exec si8-drv -- sh -c "cat /work/$n.done 2>/dev/null" 2>/dev/null)" ]] && return 0; sleep 5; done; return 1; }
bg_out() { retry KS exec si8-drv -- sh -c "cat /work/$1.out"; }
bg_tally() { local out; out=$(bg_out "$1"); printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'; }

bstatus() { retry drv d_tool.py bstatus; }
pstats() { retry drv d_tool.py pstats; }
wait_lag() { local t="${1:-60}" i; for ((i=0; i<t; i+=2)); do drv d_tool.py caughtup >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }
rev_of() { HELM -n "$1" history "$2" -o json | jq -r 'map(select(.status=="deployed"))|.[-1].revision'; }
tools_ok() { KS get pod si8-drv >/dev/null 2>&1 && KI get pod si8-sqll >/dev/null 2>&1; }

# ---- fault log for the 24 h soak: scripts that inject faults on the REAL pipeline record their window in ConfigMap cycle8-soak-results (fault-<name>-<start epoch>) ----
FAULT_NAME=""; FAULT_T0=""
fault_begin() { FAULT_NAME="$1"; FAULT_T0=$(date +%s); }
fault_end() { [[ -n "$FAULT_NAME" ]] && KS patch cm cycle8-soak-results --type merge -p "{\"data\":{\"fault-$FAULT_NAME-$FAULT_T0\":\"$(date -u -r "$FAULT_T0" +%FT%TZ) .. $(date -u +%FT%TZ)\"}}" >/dev/null 2>&1; FAULT_NAME=""; return 0; }
finish() { fault_end; echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
