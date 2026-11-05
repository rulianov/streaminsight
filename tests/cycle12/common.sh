#!/usr/bin/env bash
# Sourced by the cycle 12 (probe-worker, shadow mode) cluster checks. Uses the DEFAULT kubeconfig (no --kubeconfig flag; it is never read or printed).
#   L = legacy-core Service (streaminsight-ingest)   G = probe-gateway Service (streaminsight-staging)   W = gateway (Traefik) on the node
# Loops and large transfers run IN the cluster: tools pod `si12-drv` (probe-worker image: python, nats-py, streamscope, ffmpeg, srt tools) in streaminsight-ingest.
# SAFETY (user-approved boundaries): legacy-core is never restarted or changed; the 13 LiveSource CRs and staging inputs are never changed (only the engine annotation of
# la / SPORTS1-VVC during the command gates); probes are separate Pods labelled streaminsight.io/fixture=cycle12; no cluster-scoped object is created; no route is enabled;
# the production monolith (192.0.2.159) is only read with GET /api/status; credentials are never printed.
set -uo pipefail
ING_NS="${ING_NS:-streaminsight-ingest}"; STG_NS="${STG_NS:-streaminsight-staging}"; DATA_NS="${DATA_NS:-streaminsight-data}"
NODE_NAME="${NODE_NAME:-tsanalyzer}"; NODE_SSH="${NODE_SSH:-rulianov@192.0.2.105}"
GATEWAY_URL="${GATEWAY_URL:-http://192.0.2.105}"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; ROOT="$(cd "$CDIR/../.." && pwd)"
PY="${PY:-python3}"   # needs PyYAML (the fixture)
case "$GATEWAY_URL" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
K() { kubectl "$@"; }
KI() { K -n "$ING_NS" "$@"; }
KS() { K -n "$STG_NS" "$@"; }
HELM() { helm "$@"; }
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
finish() { echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
export L_URL="http://legacy-core.$ING_NS.svc.cluster.local" G_URL="http://probe-gateway.$STG_NS.svc" W_URL="$GATEWAY_URL"
now() { python3 -c "import time;print(time.time())"; }
probe_image() { KI get ds probe-worker-node -o jsonpath='{.spec.template.spec.containers[0].image}'; }
LOCAL="$CDIR/.local"; mkdir -p "$LOCAL"

# ---- tools pod -----------------------------------------------------------------------------------------------------------------
tools_up() {
  local want; want="$(probe_image)"
  if [[ "$(KI get pod si12-drv -o jsonpath='{.status.phase}' 2>/dev/null)" != Running || "$(KI get pod si12-drv -o jsonpath='{.spec.containers[0].image}')" != "$want" ]]; then
    KI delete pod si12-drv --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si12-drv, labels: { app.kubernetes.io/name: si12-tools } }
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
  KI wait --for=condition=Ready pod/si12-drv --timeout=180s >/dev/null || return 1
  sync_scripts
}
sync_scripts() { local f; for f in "$CDIR"/lib12.py "$CDIR"/d_*.py; do [[ -f "$f" ]] && KI exec -i si12-drv -- sh -c "cat > /work/$(basename "$f")" < "$f"; done; }
retry() { local i rc; for i in 1 2 3 4; do "$@" && return 0; rc=$?; sleep 2; done; return $rc; }
drv() { K -n "$ING_NS" exec -i si12-drv -- env L_URL="$L_URL" G_URL="$G_URL" W_URL="$W_URL" python -I /work/"$@"; }
drv_checks() {
  local out rc; out=$(drv "$@" 2>&1); rc=$?
  printf '%s\n' "$out" | sed 's/^/  /' | grep -v '^  PASS:\|^  FAIL:' | grep -v '^  *$'
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:')))
  printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
  (( rc == 0 )) || { bad "$* exited $rc"; }
}
bg_start() { local n="$1"; shift; KI exec si12-drv -- sh -c "rm -f /work/$n.out /work/$n.done; (L_URL=$L_URL G_URL=$G_URL W_URL=$W_URL python -I /work/$* > /work/$n.out 2>&1; echo \$? > /work/$n.done) >/dev/null 2>&1 &"; }
bg_wait() { local n="$1" t="$2" i; for ((i=0; i<t; i+=5)); do [[ -n "$(KI exec si12-drv -- sh -c "cat /work/$n.done 2>/dev/null" 2>/dev/null)" ]] && return 0; sleep 5; done; return 1; }
bg_out() { retry KI exec si12-drv -- sh -c "cat /work/$1.out"; }

# ---- fixture -------------------------------------------------------------------------------------------------------------------
CR_MULTICAST="ls-sports1-c8268a17f9 ls-euronews-ac680be5de ls-hbo-94a11a6c3e ls-la-b737ca7ee5 ls-sports2-b05ef99b50 ls-tsn-7337f672e9"
CR_SRT="ls-sports1-vvc-7d392d80c1 ls-hallmark-84ee60836b ls-apbio-tsoverhttp-158aa74270 ls-apbio-vdcm-patch-test-2d78b012b1 ls-news1-srt-direct-backup-ede5215dfd ls-news1-srt-direct-main-c8bfde914c"
CR_RIST="ls-rist-test-5bd0da6369"
fixture() { "$PY" "$ROOT/tests/cycle12/fixture/fixture.py" "$@"; }
# staging legacy status (read-only), through the API server service proxy (the workstation cannot reach the ClusterIP)
legacy_status() { KI get --raw "/api/v1/namespaces/$ING_NS/services/legacy-core:80/proxy/api/status"; }

# ---- production read-only check (GET /api/status only) -----------------------------------------------------------------------------
PROD_URL="${PROD_URL:-http://192.0.2.159}"
prod_snapshot() {   # prod_snapshot <tag>: id status reconnects receiver_restarts error-flag (no URLs, no secrets)
  curl -s -m 20 "$PROD_URL/api/status" -o "$LOCAL/prod-$1.json" || return 1
  jq -r '(if type=="object" then .streams else . end)|sort_by(.id)|.[]|[.id,.status,(.reconnects//0),(.receiver_restarts//0),((.error//"")|tostring|length>0)]|@tsv' "$LOCAL/prod-$1.json"
}
stg_snapshot() {    # same fields from staging legacy-core
  legacy_status | jq -r '(if type=="object" then .streams else . end)|sort_by(.id)|.[]|[.id,.status,(.reconnects//0),(.receiver_restarts//0),((.error//"")|tostring|length>0)]|@tsv'
}

# CR name of a source id (the gateway and the follower index CRs by source_registry.crmap.cr_name(sourceId), not by an arbitrary metadata.name)
cr_name_of() { KS exec deploy/source-registry-api -- python -I -c "from source_registry.crmap import cr_name;print(cr_name('$1'))"; }
synth_cr() { cr_name_of c12-synth-srt; }
