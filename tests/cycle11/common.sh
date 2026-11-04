#!/usr/bin/env bash
# Sourced by the cycle 11 (source-registry + probe-gateway + LiveSource CRD) cluster checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
#   L = legacy-core Service (streaminsight-ingest)   R = source-registry-api Service   G = probe-gateway Service   W = gateway (Traefik) on the node
# Everything that loops runs IN the cluster: tools pod `si11-drv` (source-registry image: python, streamscope, openpyxl/xlwt/xlrd, kubernetes) in streaminsight-staging.
# SAFETY (user-approved boundaries for this cycle):
#  - the production monolith (192.0.2.159) is only ever read with GET /api/inputs/export (script 10, kept in the git-ignored folder tests/cycle11/.local/)
#  - no cluster-scoped object is applied or changed (CRD, VAP, ClusterRoles, namespaces), legacy-core is never restarted
#  - the 13 original inputs are never changed: mutations through R/L use scratch ids si11-* created DISABLED and deleted again; the staging input export and a hash of
#    config.json's stream list are taken before (01) and compared after (99) to prove it
#  - captures/records/triggers on a real input (G4) are operational state only (analyze=false); nothing in config.json changes
#  - NetworkPolicies only select scratch pods (label app.kubernetes.io/name=si11-scratch)
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
LOCAL="$CDIR/.local"; mkdir -p "$LOCAL"
SCR_NS="${SCR_NS:-si-c11-scratch}"
case "$GATEWAY_URL" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" "$@"; }
KS() { K -n "$STG_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }
KX() { K -n "$SCR_NS" "$@"; }
SR_REL="${SR_REL:-source-registry}"; PG_REL="${PG_REL:-probe-gateway}"
export L_URL="http://legacy-core.$ING_NS.svc.cluster.local" R_URL="http://source-registry-api.$STG_NS.svc" G_URL="http://probe-gateway.$STG_NS.svc" W_URL="$GATEWAY_URL"
now() { python3 -c "import time;print(time.time())"; }
sr_image() { KS get deploy source-registry-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
pg_image() { KS get deploy probe-gateway -o jsonpath='{.spec.template.spec.containers[0].image}'; }

# ---- tools pod ---------------------------------------------------------------------------------------------------------------
tools_up() {
  local want; want="${DRV_IMAGE:-$(sr_image)}"
  if [[ "$(KS get pod si11-drv -o jsonpath='{.status.phase}' 2>/dev/null)" != Running || "$(KS get pod si11-drv -o jsonpath='{.spec.containers[0].image}')" != "$want" ]]; then
    KS delete pod si11-drv --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si11-drv, labels: { app.kubernetes.io/name: si11-tools } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $want
      command: ["sleep", "infinity"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 100m, memory: 128Mi }, limits: { memory: 1Gi } }
      volumeMounts: [ { name: work, mountPath: /work } ]
  volumes: [ { name: work, emptyDir: {} } ]
YAML
  fi
  KS wait --for=condition=Ready pod/si11-drv --timeout=120s >/dev/null || return 1
  sync_scripts
}
sync_scripts() { local f; for f in "$CDIR"/lib11.py "$CDIR"/d_*.py; do [[ -f "$f" ]] && KS exec -i si11-drv -- sh -c "cat > /work/$(basename "$f")" < "$f"; done; }
retry() { local i rc; for i in 1 2 3 4; do "$@" && return 0; rc=$?; sleep 2; done; return $rc; }
drv() { K -n "$STG_NS" exec -i si11-drv -- env L_URL="$L_URL" R_URL="$R_URL" G_URL="$G_URL" W_URL="$W_URL" python -I /work/"$@"; }   # drv d_x.py args...
drvr() { retry drv "$@"; }
# drv_checks <script> args... : runs an in-cluster script that prints PASS:/FAIL: lines, relays them, and tallies
drv_checks() {
  local out rc; out=$(drv "$@" 2>&1); rc=$?
  printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:' | grep -v '^  *$'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:')))
  printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
  (( rc == 0 )) || { bad "$* exited $rc"; }
}
bg_start() { local n="$1"; shift; KS exec si11-drv -- sh -c "rm -f /work/$n.out /work/$n.done; (L_URL=$L_URL R_URL=$R_URL G_URL=$G_URL W_URL=$W_URL python -I /work/$* > /work/$n.out 2>&1; echo \$? > /work/$n.done) >/dev/null 2>&1 &"; }
bg_wait() { local n="$1" t="$2" i; for ((i=0; i<t; i+=5)); do [[ -n "$(KS exec si11-drv -- sh -c "cat /work/$n.done 2>/dev/null" 2>/dev/null)" ]] && return 0; sleep 5; done; return 1; }
bg_out() { retry KS exec si11-drv -- sh -c "cat /work/$1.out"; }
bg_tally() { local out; out=$(bg_out "$1"); printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'; }

# ---- helm toggles -------------------------------------------------------------------------------------------------------------
sr_set() { HELM upgrade "$SR_REL" "$ROOT/deploy/source-registry" -n "$STG_NS" --reset-then-reuse-values "$@" >/dev/null; }
pg_set() { HELM upgrade "$PG_REL" "$ROOT/deploy/probe-gateway" -n "$STG_NS" --reset-then-reuse-values "$@" >/dev/null; }
routes_on()  { sr_set --set route.enabled=true && pg_set --set route.enabled=true; }
routes_off() { sr_set --set route.enabled=false && pg_set --set route.enabled=false; }
routes_state() { KS get httproute source-registry probe-gateway -o name 2>/dev/null | tr '\n' ' '; }

# ---- legacy input list helpers (workstation side; values never printed) ------------------------------------------------------------
# "<raw sha256> <effective sha256> <count>" of the stream list stored in legacy's config.json (read through the follower pod, which mounts the PVC read-only).
# raw = the stored dicts as written; effective = every dict passed through StreamConfig defaults (what the export shows).
config_hash() { KI exec deploy/source-registry-follower -- python -c "
import json,hashlib
from dataclasses import asdict
from streamscope.monitor import StreamConfig
d=json.load(open('/legacy/config/config.json'))['streams']
h=lambda x: hashlib.sha256(json.dumps(x,sort_keys=True).encode()).hexdigest()
print(h(d), h([asdict(StreamConfig(**s)) for s in d]), len(d))" 2>/dev/null; }

# ---- resource sampler (workstation, background): kubectl top every 10 s into \$TOPLOG ------------------------------------------------
TOPLOG="${TOPLOG:-/private/tmp/claude-501/si11-top.log}"
top_start() { mkdir -p "$(dirname "$TOPLOG")"; ( while :; do { date +%s; K top pods -A --no-headers 2>/dev/null | grep -E 'source-registry|probe-gateway|legacy-core|si11-'; } >> "$TOPLOG"; sleep 10; done ) >/dev/null 2>&1 & TOP_PID=$!; }
top_stop() { [[ -n "${TOP_PID:-}" ]] && kill "$TOP_PID" 2>/dev/null; TOP_PID=; }
top_peak() { awk -v re="$1" '$0 ~ re { c=$3; m=$4; sub(/m/,"",c); sub(/Mi/,"",m); if (c+0>pc) pc=c+0; if (m+0>pm) pm=m+0 } END{print pc+0 "m", pm+0 "Mi"}' "$TOPLOG"; }

# ---- NATS tools pod (probe-gateway image has nats-py) ------------------------------------------------------------------------------
nats_up() {
  local want; want="$(pg_image)"
  if [[ "$(KS get pod si11-nats -o jsonpath='{.status.phase}' 2>/dev/null)" != Running || "$(KS get pod si11-nats -o jsonpath='{.spec.containers[0].image}')" != "$want" ]]; then
    KS delete pod si11-nats --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KS apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si11-nats, labels: { app.kubernetes.io/name: si11-tools } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $want
      command: ["sleep", "infinity"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 50m, memory: 96Mi }, limits: { memory: 512Mi } }
      volumeMounts: [ { name: work, mountPath: /work } ]
  volumes: [ { name: work, emptyDir: {} } ]
YAML
  fi
  KS wait --for=condition=Ready pod/si11-nats --timeout=120s >/dev/null || return 1
  local f; for f in "$CDIR"/lib11.py "$CDIR"/d_*.py; do KS exec -i si11-nats -- sh -c "cat > /work/$(basename "$f")" < "$f"; done
}
ndrv() { K -n "$STG_NS" exec -i si11-nats -- env L_URL="$L_URL" R_URL="$R_URL" G_URL="$G_URL" python -I /work/"$@"; }
# probe CR helper: probe_cr <id> <enabled true|false> [namespace]  (engine=probe: the follower never touches it)
probe_cr() {
  local name; name=$(drv_name "$1")
  cat <<YAML | K apply -f - >/dev/null
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata:
  name: $name
  namespace: ${3:-$ING_NS}
  annotations: { streaminsight.io/engine: probe }
  labels: { app.kubernetes.io/name: si11-scratch-cr }
spec:
  sourceId: $1
  displayName: fake probe source
  url: srt://192.0.2.99:9000
  interface: ""
  enabled: $2
  expectedBitrateBps: 0
  captureSeconds: 60
  position: 9000
  limits: { bitrateTolerancePercent: 10, dfMs: 15, pcrJitterMs: 15, pcrAccuracyAlarm: false }
  link: { mode: caller, latencyMs: 0, encryptionBits: 0, ristBufferMs: 0 }
YAML
}
drv_name() { K -n "$STG_NS" exec si11-drv -- python -I -c "from source_registry.crmap import cr_name;print(cr_name('$1'))"; }
