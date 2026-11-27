#!/usr/bin/env bash
# Sourced by the cycle 13 (source-controller) cluster checks. Uses the DEFAULT kubeconfig (no --kubeconfig flag; it is never read or printed).
#   KI = streaminsight-ingest (LiveSources, probe pods)   KS = streaminsight-staging (operator, Lease)   SC = the leader's metrics through the API server proxy
# Scratch objects are LiveSources named c13-* (engine=probe, so the cycle 11 follower never touches them), generators c13-gen-* and placeholder pods c13-fill-*.
# Everything that loops runs IN the cluster (tools pod si13-drv: probe-worker image with python, nats-py, ffmpeg, srt tools).
# SAFETY (user decisions 14.1 of docs/design/cycle13-source-controller.md): legacy-core and the production monolith (192.0.2.159) are never changed; the 13 real CRs are only touched by the
# annotation flips of G10/G11 (one source at a time, restored afterwards); the cluster-scoped objects are the ones the main session installed; placeholders of G6b are removed by `trap`.
set -uo pipefail
ING_NS="${ING_NS:-streaminsight-ingest}"; STG_NS="${STG_NS:-streaminsight-staging}"; DATA_NS="${DATA_NS:-streaminsight-data}"
NODE_NAME="${NODE_NAME:-tsanalyzer}"; NODE_SSH="${NODE_SSH:-rulianov@192.0.2.105}"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; ROOT="$(cd "$CDIR/../.." && pwd)"
LOCAL="$CDIR/.local"; mkdir -p "$LOCAL"
case "${GATEWAY_URL:-}" in *192.0.2.159*) echo "refusing to run: production address" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
K() { kubectl "$@"; }
KI() { K -n "$ING_NS" "$@"; }
KS() { K -n "$STG_NS" "$@"; }
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
finish() { echo "-- $(basename "$0"): $PASS passed, $FAIL failed"; [[ $FAIL -eq 0 ]]; }
retry() { local i rc=1; for i in 1 2 3 4; do "$@" && return 0; rc=$?; sleep 2; done; return $rc; }
wait_for() {      # wait_for <seconds> <description> <command...>: poll every 2 s
  local t="$1" d="$2" i; shift 2
  for ((i=0; i<t; i+=2)); do "$@" >/dev/null 2>&1 && return 0; sleep 2; done
  echo "  (timeout waiting for: $d)"; return 1
}

# ---- scratch LiveSources ---------------------------------------------------------------------------------------------------------------------------------------------
# cr_name_of mirrors source_registry.crmap.cr_name so the gateway indexes the scratch CR (cycle 12 finding F-T6); scratch CRs that never go through the gateway use c13-* names
cr_of() { python3 - "$1" <<'PY'
import hashlib, re, sys
sid = sys.argv[1]
slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", sid.lower())).strip("-")[:40].strip("-")
print(f"ls-{slug + '-' if slug else ''}{hashlib.sha256(sid.encode()).hexdigest()[:10]}")
PY
}
# mkcr <name> <source-id> <url> [key=value ...]  keys: expected(bps) seconds engine record shadow enabled ring mode interface
mkcr() {
  local name="$1" sid="$2" url="$3"; shift 3
  local expected=0 seconds=30 engine=probe record="" shadow="" enabled=true ring=memory mode=caller iface="" kv
  for kv in "$@"; do case "$kv" in expected=*) expected="${kv#*=}";; seconds=*) seconds="${kv#*=}";; engine=*) engine="${kv#*=}";; record=*) record="${kv#*=}";;
    shadow=*) shadow="${kv#*=}";; enabled=*) enabled="${kv#*=}";; ring=*) ring="${kv#*=}";; mode=*) mode="${kv#*=}";; interface=*) iface="${kv#*=}";; esac; done
  jq -n --arg n "$name" --arg sid "$sid" --arg url "$url" --argjson exp "$expected" --argjson sec "$seconds" --arg eng "$engine" --arg rec "$record" --arg sh "$shadow" \
        --argjson en "$enabled" --arg ring "$ring" --arg mode "$mode" --arg iface "$iface" '
    {apiVersion:"streaminsight.io/v1alpha1", kind:"LiveSource",
     metadata:{name:$n, labels:{"streaminsight.io/fixture":"cycle13-scratch"},
               annotations:({"streaminsight.io/engine":$eng} + (if $rec != "" then {"streaminsight.io/record":$rec} else {} end) + (if $sh != "" then {"streaminsight.io/shadow":$sh} else {} end))},
     spec:{sourceId:$sid, displayName:$sid, url:$url, interface:$iface, enabled:$en, expectedBitrateBps:$exp, captureSeconds:$sec, position:9000, ringBuffer:$ring,
           limits:{bitrateTolerancePercent:15, dfMs:50, pcrJitterMs:25, pcrAccuracyAlarm:false}, link:{mode:$mode, latencyMs:120, encryptionBits:0, ristBufferMs:0}}}' | KI apply -f - >/dev/null
}
rmcr() { local n; for n in "$@"; do KI delete livesource "$n" --ignore-not-found --wait=false >/dev/null; done; }
scratch_crs() { KI get livesource -l streaminsight.io/fixture=cycle13-scratch -o name 2>/dev/null; }
ann() { KI annotate livesource "$1" --overwrite "$2=$3" >/dev/null; }          # ann <cr> <key> <value>   (engine / record / shadow flips)
patch_spec() { KI patch livesource "$1" --type merge -p "{\"spec\":$2}" >/dev/null; }

# ---- reading state -----------------------------------------------------------------------------------------------------------------------------------------------------
cr_json() { KI get livesource "$1" -o json; }
phase() { KI get livesource "$1" -o jsonpath='{.status.phase}' 2>/dev/null; }
live_pods() { KI get pods -l "streaminsight.io/cr=$1" -o json | jq -r '.items[]|select(.metadata.deletionTimestamp==null)|select(.status.phase!="Failed" and .status.phase!="Succeeded")|.metadata.name'; }
npods() { live_pods "$1" | grep -c . ; }
active_pod() { KI get pods -l "streaminsight.io/cr=$1" -o json | jq -r '[.items[]|select(.metadata.deletionTimestamp==null)|select(.metadata.annotations["streaminsight.io/active"]=="true")]|first|.metadata.name // empty'; }
pod_uid() { KI get pod "$1" -o jsonpath='{.metadata.uid}' 2>/dev/null; }
restarts() { KI get pod "$1" -o jsonpath='{.status.containerStatuses[0].restartCount}' 2>/dev/null; }
spec_res() { KI get pod "$1" -o json | jq -c '.spec.containers[0].resources'; }
applied_res() { KI get pod "$1" -o json | jq -c '.status.containerStatuses[0].resources'; }
sizing() { KI get livesource "$1" -o json | jq -c '.status.sizing'; }
cond() { KI get livesource "$1" -o json | jq -r --arg t "$2" '.status.conditions[]|select(.type==$t)|"\(.status) \(.reason)"'; }   # cond <cr> <Type>
cgroup_max() { KI exec "$1" -- cat /sys/fs/cgroup/memory.max; }
pod_running() { [[ "$(KI get pod "$1" -o jsonpath='{.status.phase}' 2>/dev/null)" == Running ]]; }
cr_running() { [[ "$(phase "$1")" == Running ]]; }

# ---- the operator --------------------------------------------------------------------------------------------------------------------------------------------------------
leader_pod() { KS get lease source-controller -o jsonpath='{.spec.holderIdentity}' 2>/dev/null; }
op_pods() { KS get pods -l app.kubernetes.io/name=source-controller -o name; }
metrics_raw() { KS get --raw "/api/v1/namespaces/$STG_NS/pods/$(leader_pod):8080/proxy/metrics"; }
metric() {        # metric <name-with-labels-regex>: sum of the matching series on the leader
  metrics_raw | awk -v pat="^$1" '$0 ~ pat && $0 !~ /^#/ {s += $NF} END {printf "%g\n", s}'
}
op_logs() { KS logs "$(leader_pod)" --since="${1:-10m}" 2>/dev/null; }
audit_writes() { echo "(API audit by field manager is read by the tester from the k3s audit log on the node: ssh $NODE_SSH; see 08-g8)"; }
node_pods() { K get pods -A --field-selector "spec.nodeName=$NODE_NAME" -o json; }

# ---- tools pod + generators ----------------------------------------------------------------------------------------------------------------------------------------------
probe_image() { KI get ds probe-worker-node -o jsonpath='{.spec.template.spec.containers[0].image}'; }
drv() { KI exec -i si13-drv -- env NATS_URL="nats://nats.$DATA_NS.svc:4222" python /work/"$@"; }
tools_up() {
  local want; want="$(probe_image)"
  if [[ "$(KI get pod si13-drv -o jsonpath='{.status.phase}{.metadata.deletionTimestamp}' 2>/dev/null)" != Running ]]; then
    KI delete pod si13-drv --ignore-not-found --wait=true >/dev/null 2>&1
    cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si13-drv, labels: { app.kubernetes.io/name: si13-tools, streaminsight.io/fixture: cycle13-scratch } }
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
  KI wait --for=condition=Ready pod/si13-drv --timeout=180s >/dev/null || return 1
  local f; for f in "$CDIR"/lib13.py "$CDIR"/d_*.py; do KI exec -i si13-drv -- sh -c "cat > /work/$(basename "$f")" < "$f"; done
}
kvline() { drv d_kv.py "${2:-SOURCE_STATE_SHADOW}" "$1" 2>/dev/null | grep '^KV'; }

# gen_up <name> [mbps]: SRT listener generator c13-gen-<name> (ClusterIP :9000/UDP). A low-bitrate real service from ffmpeg, padded with null packets to the rate in /work/rate (d_gen.py),
# so the bitrate can be STEPPED with `gen_rate <name> <mbps>` without restarting the stream (no reconnect, no gap).
gen_up() {
  local n="$1" mbps="${2:-20}" img; img="$(probe_image)"
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: apps/v1
kind: Deployment
metadata: { name: c13-gen-$n, labels: { app.kubernetes.io/name: c13-gen-$n, streaminsight.io/fixture: cycle13-scratch } }
spec:
  replicas: ${GEN_REPLICAS:-1}
  selector: { matchLabels: { app.kubernetes.io/name: c13-gen-$n } }
  template:
    metadata: { labels: { app.kubernetes.io/name: c13-gen-$n, streaminsight.io/fixture: cycle13-scratch } }
    spec:
      automountServiceAccountToken: false
      enableServiceLinks: false
      terminationGracePeriodSeconds: 2
      securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
      containers:
        - name: gen
          image: $img
          command: ["sh", "-c"]
          args:
            - |
              echo $mbps > /tmp/rate
              srt-live-transmit -chunk:1316 "udp://:5000" "srt://:9000?mode=listener&latency=120" -s:10000 -loglevel:error &
              sleep 1
              ffmpeg -hide_banner -loglevel error -re -f lavfi -i testsrc2=size=640x360:rate=25 -f lavfi -i sine=frequency=440:sample_rate=48000 \
                -c:v libx264 -preset ultrafast -tune zerolatency -b:v 1M -minrate 1M -maxrate 1M -bufsize 500k -x264-params nal-hrd=cbr:keyint=50 -c:a aac -b:a 64k \
                -muxrate 1500k -pcr_period 40 -f mpegts - | python -I /gen/d_gen.py --dest 127.0.0.1:5000 --rate-file /tmp/rate --mbps $mbps
          securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
          resources: { requests: { cpu: 500m, memory: 128Mi }, limits: { memory: 768Mi } }
          volumeMounts: [ { name: gen, mountPath: /gen, readOnly: true }, { name: tmp, mountPath: /tmp } ]
      volumes:
        - { name: gen, configMap: { name: c13-gen-script } }
        - { name: tmp, emptyDir: {} }
---
apiVersion: v1
kind: Service
metadata: { name: c13-gen-$n, labels: { streaminsight.io/fixture: cycle13-scratch } }
spec:
  selector: { app.kubernetes.io/name: c13-gen-$n }
  ports: [ { name: srt, port: 9000, protocol: UDP, targetPort: 9000 } ]
YAML
  KI create configmap c13-gen-script --from-file=d_gen.py="$CDIR/d_gen.py" --dry-run=client -o yaml | KI apply -f - >/dev/null
  KI rollout status "deploy/c13-gen-$n" --timeout=120s >/dev/null
}
gen_rate() { local p; for p in $(KI get pods -l app.kubernetes.io/name=c13-gen-$1 -o name); do KI exec "$p" -- sh -c "echo $2 > /tmp/rate"; done; }                # gen_rate <name> <mbps>
gen_url() { echo "srt://c13-gen-$1.$ING_NS.svc:9000"; }
gen_down() { local n; for n in "$@"; do KI delete deploy "c13-gen-$n" svc "c13-gen-$n" --ignore-not-found --wait=false >/dev/null; done; }

cleanup_scratch() {
  scratch_crs | xargs -r -n1 kubectl -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
  KI delete deploy,svc,pod -l streaminsight.io/fixture=cycle13-scratch --ignore-not-found --wait=false >/dev/null 2>&1
  KI delete configmap c13-gen-script --ignore-not-found >/dev/null 2>&1
}

# Helpers are used inside `bash -c "..."` by wait_for / check: export them (and the namespaces) so the child shell sees them (F-4 of archive/cycles-0-25:docs/cycle13-test-results.md).
export ING_NS STG_NS DATA_NS NODE_NAME NODE_SSH LOCAL CDIR
export -f K KI KS cr_json phase live_pods npods active_pod pod_uid restarts spec_res applied_res sizing cond cgroup_max pod_running cr_running leader_pod op_pods metrics_raw metric probe_image
