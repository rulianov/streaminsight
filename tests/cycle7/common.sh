#!/usr/bin/env bash
# Sourced by the cycle 7 (legacy-bridge + alarm-service) cluster checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
#   L = legacy-core Service (streaminsight-ingest)   P = alarm-service-api Service (streaminsight-staging)   B = legacy-bridge Service   G = gateway
# Everything that loops runs IN the cluster: a tools pod `si7-drv` (alarm-service image: python, psycopg, nats-py; DB URL from the service Secret, never printed)
# in streaminsight-staging, and `si7-sqll` (legacy-bridge image, PVC legacy-core-data mounted readOnly, opens the SQLite file mode=ro) in streaminsight-ingest.
# SAFETY: the production monolith (192.0.2.159) is never contacted. Nothing writes to legacy-core's SQLite or restarts / deletes in legacy-core. The shared
# PostgreSQL and NATS are never taken down: outages, stream gaps, deletes, clean-all and id reuse run in the SCRATCH pipeline (scratch NATS server, scratch
# SQLite on its own PVC with a scratch writer, scratch bridge, scratch ingest/API on schema `alscratch`); outages are NetworkPolicies on scratch pods.
# Writes against the real alarm-service: only /v1 (ack/unack, purge of NATIVE test rows with stream_id si7-*, admin resync) and synthetic probe-origin
# events with stream_id si7-* and ts before the bridge window (removed again by the purge; 99-cleanup.sh also removes them).
# Optional env: GATEWAY_URL  GATE_A_MIN_S (7200)  LAT_S (1800)  SKIP_...  see run-all.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
case "$GATEWAY_URL" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" "$@"; }
KS() { K -n "$STG_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }
AL_REL="${AL_REL:-alarm-service}"; LB_REL="${LB_REL:-legacy-bridge}"
GATE_A_MIN_S="${GATE_A_MIN_S:-7200}"
SCR=si7-scratch                                  # label app.kubernetes.io/name of every scratch object
al_image() { KS get deploy alarm-service-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
lb_image() { KI get deploy legacy-bridge -o jsonpath='{.spec.template.spec.containers[0].image}'; }
now() { python3 -c "import time;print(time.time())"; }

# ---- tools pods -----------------------------------------------------------------------------------------------------------------
tools_up() {
  if [[ "$(KS get pod si7-drv -o jsonpath='{.status.phase}' 2>/dev/null)" != Running ]]; then
    KS delete pod si7-drv --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si7-drv, labels: { app.kubernetes.io/name: si7-tools } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $(al_image)
      command: ["sleep", "infinity"]
      env:
        - { name: AL_DB_URL, valueFrom: { secretKeyRef: { name: alarm-service-db, key: uri } } }
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 100m, memory: 128Mi }, limits: { memory: 1Gi } }
      volumeMounts: [ { name: work, mountPath: /work } ]
  volumes: [ { name: work, emptyDir: {} } ]
YAML
  fi
  if [[ "$(KI get pod si7-sqll -o jsonpath='{.status.phase}' 2>/dev/null)" != Running ]]; then
    KI delete pod si7-sqll --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si7-sqll, labels: { app.kubernetes.io/name: si7-tools } }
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
  KS wait --for=condition=Ready pod/si7-drv --timeout=120s >/dev/null && KI wait --for=condition=Ready pod/si7-sqll --timeout=120s >/dev/null || return 1
  sync_scripts
}
sync_scripts() { # copy the in-cluster scripts into both tools pods
  local f
  for f in "$CDIR"/lib7.py "$CDIR"/d_*.py "$CDIR"/s_*.py "$CDIR"/w_*.py; do
    [[ -f "$f" ]] || continue
    KS exec -i si7-drv -- sh -c "cat > /work/$(basename "$f")" < "$f"
    KI exec -i si7-sqll -- sh -c "cat > /work/$(basename "$f")" < "$f"
  done
}
# retry wrapper: kubectl exec streams over the workstation link now and then die (websocket 1006); only for idempotent reads
retry() { local i rc; for i in 1 2 3 4; do "$@" && return 0; rc=$?; sleep 2; done; return $rc; }
drv() { K -n "$STG_NS" exec -i si7-drv -- python /work/"$@"; }     # drv d_x.py args...   (python -I: no cwd on sys.path; scripts add /work themselves)
drvr() { retry drv "$@"; }
sqll() { K -n "$ING_NS" exec -i si7-sqll -- python /work/"$@"; }
sqllr() { retry sqll "$@"; }
# drv_checks <script> args... : runs an in-cluster script that prints PASS:/FAIL: lines, relays them, and tallies
drv_checks() {
  local out rc; out=$(drv "$@" 2>&1); rc=$?
  printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:' | grep -v '^  *$'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:')))
  printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
  (( rc == 0 )) || { bad "$* exited $rc"; }
}
# background in-cluster job: bg_start <name> <script args...> ; bg_wait <name> <seconds> ; output in /work/<name>.out
bg_start() { local n="$1"; shift; KS exec si7-drv -- sh -c "rm -f /work/$n.out /work/$n.done; (python /work/$* > /work/$n.out 2>&1; echo \$? > /work/$n.done) >/dev/null 2>&1 &"; }
bg_wait() { local n="$1" t="$2" i; for ((i=0; i<t; i+=5)); do [[ -n "$(KS exec si7-drv -- sh -c "cat /work/$n.done 2>/dev/null" 2>/dev/null)" ]] && return 0; sleep 5; done; return 1; }
bg_out() { retry KS exec si7-drv -- sh -c "cat /work/$1.out"; }
bg_tally() { local out; out=$(bg_out "$1"); printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'; }

counts_check() { # S U label : SQL-L dump -> d_counts (retried: the exec stream over the workstation link sometimes truncates)
  local f i out; f=$(mktemp)
  for i in 1 2 3 4; do
    sqll s_dump.py "$1" "$2" > "$f" 2>/dev/null && jq -e . "$f" >/dev/null 2>&1 || { sleep 2; continue; }
    out=$(K -n "$STG_NS" exec -i si7-drv -- python /work/d_counts.py "$1" "$2" "$3" < "$f" 2>&1); printf '%s\n' "$out" | grep -q -- '-- d_counts.py' && break
    sleep 2
  done
  rm -f "$f"
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:')))
  printf '%s\n' "$out" | grep '^PASS:\|^FAIL:\|only'
  printf '%s\n' "$out" | grep -q -- '-- d_counts.py' || bad "$3: d_counts did not run"
}
bstatus() { retry drv d_tool.py bstatus; }                 # bridge /status JSON
pstats() { retry drv d_tool.py pstats; }                   # P /v1/alarms/stats JSON
wait_lag() { # wait until the bridge cursor is current and the service lag < 2 s  (timeout $1 s)
  local t="${1:-60}" i; for ((i=0; i<t; i+=2)); do
    drv d_tool.py caughtup >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }

# ---- helm toggles -----------------------------------------------------------------------------------------------------------
al_set() { HELM upgrade "$AL_REL" "$ROOT/deploy/alarm-service" -n "$STG_NS" --reset-then-reuse-values "$@" >/dev/null; }
lb_set() { HELM upgrade "$LB_REL" "$ROOT/deploy/legacy-bridge" -n "$ING_NS" --reset-then-reuse-values "$@" >/dev/null; }
rev_of() { HELM -n "$1" history "$2" -o json | jq -r 'map(select(.status=="deployed"))|.[-1].revision'; }

# ---- resource sampler (workstation, background): kubectl top every 10 s into $TOPLOG -------------------------------------------------------
TOPLOG="${TOPLOG:-/private/tmp/claude-501/si7-top.log}"
top_start() { mkdir -p "$(dirname "$TOPLOG")"; ( while :; do { date +%s; K top pods -A --no-headers 2>/dev/null | grep -E 'alarm-service|legacy-bridge|legacy-core|si7-'; } >> "$TOPLOG"; sleep 10; done ) >/dev/null 2>&1 & TOP_PID=$!; }
top_stop() { [[ -n "${TOP_PID:-}" ]] && kill "$TOP_PID" 2>/dev/null; TOP_PID=; }
top_peak() { # top_peak <pod-regex> -> "cpu_m mem_Mi" peaks over the log
  awk -v re="$1" '$0 ~ re { c=$3; m=$4; sub(/m/,"",c); sub(/Mi/,"",m); if (c+0>pc) pc=c+0; if (m+0>pm) pm=m+0 } END{print pc+0 "m", pm+0 "Mi"}' "$TOPLOG"; }
tools_ok() { KS get pod si7-drv >/dev/null 2>&1 && KI get pod si7-sqll >/dev/null 2>&1; }

# ---- fault log for the 24 h soak: every script that injects faults on the REAL pipeline records its window in ConfigMap cycle7-soak-results (fault-<name>-<start epoch>) ----
FAULT_NAME=""; FAULT_T0=""
fault_begin() { FAULT_NAME="$1"; FAULT_T0=$(date +%s); }
fault_end() { [[ -n "$FAULT_NAME" ]] && KS patch cm cycle7-soak-results --type merge -p "{\"data\":{\"fault-$FAULT_NAME-$FAULT_T0\":\"$(date -u -r "$FAULT_T0" +%FT%TZ) .. $(date -u +%FT%TZ)\"}}" >/dev/null 2>&1; FAULT_NAME=""; return 0; }
finish() { fault_end; echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
