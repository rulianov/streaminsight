#!/usr/bin/env bash
# Sourced by the cycle 4 (media-inspector) checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
# L = legacy-core (staging), P = media-inspector-api Service, PA/PB = the two API pods individually.
# Optional env: GATEWAY_URL (http://192.0.2.105)  ING_NS  HELM_RELEASE (media-inspector)  NODE_SSH  PROXY_TIMEOUT (300 s)
#   LEGACY_PF_PORT 18290  MI_PF_PORT 18291  PODA_PF_PORT 18292  PODB_PF_PORT 18293
# SAFETY: everything runs against the STAGING cluster (port-forwards to 127.0.0.1, in-cluster pods, GATEWAY_URL). The production
# monolith (192.0.2.159) is never contacted. POSTs only go to the staging legacy-core and media-inspector, for synthetic clips
# named si4-* in uploads/ (and live buffer captures taken on staging). Everything created is removed by 99-cleanup.sh.
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
HELM_RELEASE="${HELM_RELEASE:-media-inspector}"
PROXY_TIMEOUT="${PROXY_TIMEOUT:-300}"
LPORT="${LEGACY_PF_PORT:-18290}"; PPORT="${MI_PF_PORT:-18291}"; APORT="${PODA_PF_PORT:-18292}"; BPORT="${PODB_PF_PORT:-18293}"
L="http://127.0.0.1:$LPORT"; P="http://127.0.0.1:$PPORT"; PA="http://127.0.0.1:$APORT"; PB="http://127.0.0.1:$BPORT"
UP=/var/lib/streamscope/uploads; CAPS=/var/lib/streamscope/captures
PROG="$UP/si4-prog.ts"; INT="$UP/si4-int.ts"; DISC="$UP/si4-disc.ts"; HDR="$UP/si4-hdr.ts"; SHORT="$UP/si4-short.ts"
PROGB="$UP/si4-progb.ts"; LONGA="$UP/si4-long-a.ts"; LONGB="$UP/si4-long-b.ts"; BADSRC="$UP/si4-bad.ts"
STEP_FILES="$UP/si4-step-1.ts $UP/si4-step-2.ts $UP/si4-step-3.ts $UP/si4-step-4.ts"
CLIPS="$PROG $INT $DISC $HDR $SHORT $PROGB $LONGA $LONGB $BADSRC $STEP_FILES"
LCACHE=/var/lib/streamscope/cache; MCACHE=/var/lib/media-inspector/cache
MARK_NAME=.si4-test-marker
Z40=0000000000000000000000000000000000000000
case "$GATEWAY_URL $L $P" in *192.0.2.159*) echo "refusing to run: production address in a target URL" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
command -v ffmpeg >/dev/null || { echo "local ffmpeg is required (framemd5 / pixel compare)" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" -n "$ING_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }
urlenc() { python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$1"; }

# ---- port-forwards --------------------------------------------------------------------------------------------
# kubectl port-forward dies now and then (pod replaced, API server hiccup) or stays alive without serving (lost stream). Each one runs under a
# supervisor loop that probes the local port every 3 s and restarts kubectl after four failed probes. Supervisors are tracked by pid files in
# $PFDIR (not shell variables: the helpers are also called inside $(...) subshells), start is idempotent, cleanup kills them all.
# Every curl has a default --max-time and retries refused / reset / empty replies.
PFDIR=$(mktemp -d)
curl() { # curl wrapper: default --max-time 300 (a stalled transfer must not hang a test), a few retries
  local a mt=1; for a in "$@"; do [[ "$a" == --max-time || "$a" == -m ]] && mt=0; done
  if (( mt )); then command curl --max-time 300 --retry 5 --retry-delay 1 --retry-all-errors "$@"; else command curl --retry 5 --retry-delay 1 --retry-all-errors "$@"; fi
}
pf_free() { local p; p=$(lsof -ti "tcp:$1" -sTCP:LISTEN 2>/dev/null); [[ -n "$p" ]] && kill $p 2>/dev/null; sleep 0.3; }   # an orphan from an aborted run
pf_stop() { local f="$PFDIR/$1" p; [[ -f "$f" ]] || return 0; p=$(cat "$f"); pkill -P "$p" 2>/dev/null; kill "$p" 2>/dev/null; rm -f "$f"; return 0; }
pf_stop_all() { local f; for f in "$PFDIR"/*; do [[ -f "$f" ]] && pf_stop "$(basename "$f")"; done; rm -rf "$PFDIR"; return 0; }
pf_wait() { local url="$1" i; for i in $(seq 60); do command curl -s -o /dev/null --max-time 2 "$url" && return 0; sleep 0.5; done; return 1; }
pf_run() { # port target remote-port health-path : idempotent
  local f="$PFDIR/$1"; [[ -f "$f" ]] && kill -0 "$(cat "$f")" 2>/dev/null && return 0
  pf_free "$1"
  ( while :; do
      kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" port-forward "$2" "$1:$3" >/dev/null 2>&1 & k=$!; fails=0   # (not via KI(): a function in the background hides kubectl one subshell deeper)
      while kill -0 "$k" 2>/dev/null; do
        sleep 3
        # a port-forward busy with a big transfer answers a probe slowly: only a long outage (4 probes of up to 10 s) counts as stuck
        if command curl -s -o /dev/null -m 10 "http://127.0.0.1:$1$4"; then fails=0; else fails=$((fails+1)); (( fails >= 4 )) && { kill "$k" 2>/dev/null; break; }; fi
      done
      wait "$k" 2>/dev/null; sleep 1
    done ) >/dev/null 2>&1 &
  echo $! > "$f"; disown $! 2>/dev/null
}
legacy_pf_start() { pf_run "$LPORT" svc/legacy-core 80 /api/health; pf_wait "$L/api/health"; }
p_pf_start() { pf_run "$PPORT" svc/media-inspector-api 80 /healthz; pf_wait "$P/healthz"; }
api_pods() { KI get pods -l app.kubernetes.io/name=media-inspector,app.kubernetes.io/component=api --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | sort; }
pods_pf_start() { # (re)target the pod port-forwards at the first two Running API pods
  local a b; read -r a b < <(api_pods | head -2 | tr '\n' ' ')
  pf_stop "$APORT"; pf_stop "$BPORT"; PODA="$a"; PODB="$b"
  pf_run "$APORT" "pod/$a" 8080 /healthz; pf_run "$BPORT" "pod/$b" 8080 /healthz
  pf_wait "$PA/healthz" && pf_wait "$PB/healthz"
}
ensure_pf() { # the supervisors heal kubectl; only a replaced API pod needs a new target
  legacy_pf_start; p_pf_start
  if [[ -f "$PFDIR/$APORT" ]] && ! { KI get pod "$PODA" >/dev/null 2>&1 && KI get pod "$PODB" >/dev/null 2>&1; }; then pods_pf_start; fi
  return 0
}
need_pf() { legacy_pf_start && ok "port-forward legacy-core" || { bad "cannot reach legacy-core"; finish; exit 1; }
            p_pf_start && ok "port-forward media-inspector-api" || { bad "cannot reach media-inspector-api"; finish; exit 1; }; }

# ---- bookkeeping and cleanup ----------------------------------------------------------------------------------
# Proxy keys created by the tests live in a file (subshell safe). Lines: "L <key>" or "P <key>".
TRACK_FILE=$(mktemp); PAUSED=""
track() { echo "$1 $2" >> "$TRACK_FILE"; }
cleanup_proxies() {
  local kp kl
  kp=$(awk '$1=="P"{print $2}' "$TRACK_FILE" | sort -u | tr '\n' ' '); kl=$(awk '$1=="L"{print $2}' "$TRACK_FILE" | sort -u | tr '\n' ' ')
  if [[ -n "$kp" ]]; then
    db_sql "DELETE FROM proxy_jobs WHERE key = ANY(string_to_array(%s, ' '))" "${kp% }" >/dev/null 2>&1
    KI exec deploy/media-inspector-api -- sh -c "cd $MCACHE/proxy && for k in $kp; do rm -f \$k.mp4 \$k.json \$k.tmp.mp4; done" >/dev/null 2>&1
  fi
  if [[ -n "$kl" ]]; then
    KI exec deploy/legacy-core -c legacy-core -- sh -c "cd $LCACHE/proxy 2>/dev/null && for k in $kl; do rm -f \$k.mp4 \$k.json \$k.tmp.mp4; done" >/dev/null 2>&1
  fi
  : > "$TRACK_FILE"
}
cleanup() {
  cleanup_proxies
  [[ -n "$PAUSED" ]] && unpause_all
  pf_stop_all
  for p in "${LOAD_PID:-}" "${SAMPLER_PID:-}"; do [[ -n "$p" ]] && kill $p 2>/dev/null; done
  [[ -n "${LOAD_LOG:-}" ]] && rm -f "$LOAD_LOG"
  rm -f "$TRACK_FILE"
  return 0
}
trap cleanup EXIT
unpause_all() { KI annotate scaledjob media-inspector-proxy autoscaling.keda.sh/paused- >/dev/null 2>&1; PAUSED=""; }
pause_sj() { KI annotate scaledjob media-inspector-proxy autoscaling.keda.sh/paused=true --overwrite >/dev/null && PAUSED=1; }

# ---- SQL (credentials stay in the pod) --------------------------------------------------------------------------
db_sql() { # $1 = SQL, $2.. = params. Tab-separated rows.
  local args="null"; [[ $# -gt 1 ]] && args=$(printf '%s\n' "${@:2}" | jq -R . | jq -sc .)
  KI exec -i deploy/media-inspector-api -- env "SQL=$1" "ARGS=$args" python - <<'PY'
import json, os, psycopg
with psycopg.connect(os.environ["MI_DB_URL"], autocommit=True) as c:
    cur = c.execute(os.environ["SQL"], json.loads(os.environ["ARGS"]))
    if cur.description:
        for row in cur.fetchall():
            print("\t".join(str(v) for v in row))
PY
}
status_row() { db_sql "SELECT status FROM proxy_jobs WHERE key=%s" "$1"; }
attempts_of() { db_sql "SELECT attempts FROM proxy_jobs WHERE key=%s" "$1"; }
worker_of() { db_sql "SELECT coalesce(worker,'') FROM proxy_jobs WHERE key=%s" "$1"; }

# ---- node (kernel log) -----------------------------------------------------------------------------------------
node() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "$@"; }
# signal denials of OUR workloads: CoreDNS (comm="coredns", signal=urg, Go preemption; confined profile signalling unconfined peers) is
# unrelated and recurs every few hours (cycle 4 tester finding), so it is excluded
denials() { node 'sudo -n dmesg | grep "apparmor=\"DENIED\" operation=\"signal\"" | grep -vc "comm=\"coredns\""' 2>/dev/null; }
denials_all_ops() { node 'sudo -n dmesg | grep "apparmor=\"DENIED\"" | grep -o "operation=\"[a-z_]*\"" | sort | uniq -c | tr "\n" " "' 2>/dev/null; }
oom_kills() { node 'sudo -n dmesg | grep -ci "out of memory: killed\|oom-kill"' 2>/dev/null; }

# ---- HTTP helpers ------------------------------------------------------------------------------------------------
code() { curl -s -o /dev/null -w '%{http_code}' --max-time 60 "$@"; }
now_s() { python3 -c "import time; print(time.time())"; }
# fetch <base> <path-with-query> <outprefix> [curl args]: writes <outprefix>.body and <outprefix>.hdr (CRs stripped), prints the status
fetch() { local b="$1" p="$2" o="$3"; shift 3; curl -s --max-time 120 -D "$o.hdr" -o "$o.body" "$@" "$b$p" -w '%{http_code}'; tr -d '\r' < "$o.hdr" > "$o.hdr.t" && mv "$o.hdr.t" "$o.hdr"; }
hdr_of() { grep -i "^$2:" "$1" | head -1 | sed -E 's/^[^:]+:[[:space:]]*//'; }
# post <base> <path> <json> : prints "<status>\n<body>"
post() { curl -s --max-time 60 -X POST -H 'Content-Type: application/json' --data-binary "$3" -w '\n%{http_code}' "$1$2" | awk '{a[NR]=$0} END{print a[NR]; for(i=1;i<NR;i++) print a[i]}'; }
q() { local base="$1"; shift; local out="" kv; for kv in "$@"; do out+="${out:+&}${kv%%=*}=$(urlenc "${kv#*=}")"; done; echo "$out"; }

# ---- in-cluster one-shot pods -------------------------------------------------------------------------------------
mi_image() { KI get deploy media-inspector-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }
# Tools pod: the service image (python, curl-less) running sleep; used as in-cluster load generator.
TOOLS_POD=mi4-tools
tools_start() {
  KI get pod "$TOOLS_POD" >/dev/null 2>&1 && return 0
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $TOOLS_POD, labels: { app.kubernetes.io/name: mi4-tools } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  terminationGracePeriodSeconds: 1
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $(mi_image)
      command: ["sleep", "7200"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      resources: { requests: { cpu: 500m, memory: 256Mi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp } ]
  volumes: [ { name: tmp, emptyDir: { sizeLimit: 1Gi } } ]
YAML
  KI wait --for=condition=Ready pod/"$TOOLS_POD" --timeout=90s >/dev/null
}
tools_stop() { KI delete pod "$TOOLS_POD" --ignore-not-found --wait=false >/dev/null 2>&1; }
tools_cmp() { KI exec -i "$TOOLS_POD" -- python - "$@" < "$CDIR/proxy_cmp.py"; }
tools_py() { KI exec -i "$TOOLS_POD" -- python - "$@" < "$CDIR/loadgen.py"; }

# ---- test media (synthetic; generated in legacy-core into uploads/ so both services see the same path) --------------------
# si4-prog   1080p25 H.264 yuv420p 20 s + AAC stereo      si4-int   1080i25 H.264 TFF 20 s + MP2
# si4-disc   two 640x360 segments concatenated (PTS reset) si4-hdr   HEVC Main10 PQ/BT.2020 (if libx265)
# si4-short  320x240 4 s (fast, for queue/cancel work)     si4-long-a/b  720p 300 s (proxy ~20-60 s: restart tests)
# si4-progb  = prog shifted by 1 s (A/B pair)              si4-step-N 640x360 25p 15 s (hit-rate runs, 375 frames)
# si4-bad    garbage bytes with a .ts name (failing proxy)
media_ensure() {
  if KI exec deploy/legacy-core -c legacy-core -- sh -c "for f in $CLIPS; do test -s \$f || exit 1; done" 2>/dev/null && [[ "${FORCE_MEDIA:-0}" != "1" ]]; then
    # a fresh mtime = fresh index/frame/proxy keys on both sides
    KI exec deploy/legacy-core -c legacy-core -- sh -c "touch $CLIPS" && ok "test clips present (mtime refreshed: fresh keys)"; return 0
  fi
  KI exec -i deploy/legacy-core -c legacy-core -- sh -ec "
    ff='ffmpeg -hide_banner -loglevel error -y'; cd $UP
    \$ff -f lavfi -i testsrc2=size=1920x1080:rate=25 -f lavfi -i sine=frequency=440:sample_rate=48000 -t 20 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -g 25 -c:a aac -ac 2 -f mpegts $PROG
    \$ff -ss 1 -i $PROG -c copy -f mpegts $PROGB
    \$ff -f lavfi -i testsrc2=size=1920x1080:rate=25 -f lavfi -i sine=frequency=330:sample_rate=48000 -t 20 -vf 'interlace=scan=tff:lowpass=0' -c:v libx264 -preset ultrafast -pix_fmt yuv420p -flags +ildct+ilme -x264-params tff=1 -g 25 -c:a mp2 -ac 2 -f mpegts $INT
    \$ff -f lavfi -i testsrc2=size=640x360:rate=25 -f lavfi -i sine=frequency=500:sample_rate=48000 -t 6 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -g 25 -c:a aac -f mpegts /tmp/si4-d1.ts
    \$ff -f lavfi -i mandelbrot=size=640x360:rate=25 -f lavfi -i sine=frequency=600:sample_rate=48000 -t 6 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -g 25 -c:a aac -f mpegts /tmp/si4-d2.ts
    cat /tmp/si4-d1.ts /tmp/si4-d2.ts > $DISC; rm -f /tmp/si4-d1.ts /tmp/si4-d2.ts
    if ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx265; then
      \$ff -f lavfi -i testsrc2=size=1280x720:rate=25 -t 4 -vf format=yuv420p10le -c:v libx265 -preset ultrafast -x265-params 'colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:log-level=none' -pix_fmt yuv420p10le -f mpegts $HDR
    else cp $SHORT $HDR 2>/dev/null || true; fi
    \$ff -f lavfi -i testsrc2=size=320x240:rate=25 -f lavfi -i sine=frequency=700:sample_rate=48000 -t 4 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -g 25 -c:a aac -f mpegts $SHORT
    [ -s $HDR ] || cp $SHORT $HDR
    for n in a b; do \$ff -f lavfi -i testsrc2=size=1280x720:rate=25 -f lavfi -i sine=frequency=440:sample_rate=48000 -t 300 -c:v libx264 -preset veryfast -pix_fmt yuv420p -g 25 -c:a aac -ac 2 -f mpegts $UP/si4-long-\$n.ts; done
    i=0; for f in $STEP_FILES; do i=\$((i+1)); \$ff -f lavfi -i testsrc2=size=640x360:rate=25 -t 15 -vf \"hue=h=\$((i*40))\" -c:v libx264 -preset ultrafast -pix_fmt yuv420p -g 25 -f mpegts \$f; done
    head -c 300000 /dev/urandom > $BADSRC
    mkdir -p $LCACHE; test -e $LCACHE/$MARK_NAME || { ls -A $LCACHE > $LCACHE/.si4-preexisting; touch $LCACHE/$MARK_NAME; }" >/dev/null \
    && ok "test clips created in uploads/ (si4-*)" || { bad "cannot create test clips"; finish; exit 1; }
  KI exec deploy/media-inspector-api -- sh -c "test -e $MCACHE/$MARK_NAME || touch $MCACHE/$MARK_NAME" >/dev/null 2>&1
}

# ---- real content: live buffer captures of a staging input (POST /api/capture on the STAGING legacy-core) ----------------
REAL_STREAM="${REAL_STREAM:-sports1}"
MANIFEST="$LCACHE/.si4-test-captures"
real_ensure() { # sets RC (path of a live buffer capture); reuses the manifest when present
  local have out
  have=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "cat $MANIFEST 2>/dev/null" 2>/dev/null | grep -c .)
  if (( have >= 1 )) && [[ "${FORCE_REAL:-0}" != "1" ]]; then
    RC=$(KI exec deploy/legacy-core -c legacy-core -- sed -n 1p "$MANIFEST"); KI exec deploy/legacy-core -c legacy-core -- touch "$RC"
    ok "real capture present ($(basename "$RC"))"; return 0
  fi
  out=$(curl -s --max-time 90 -X POST -H 'Content-Type: application/json' -d "{\"stream_id\":\"$REAL_STREAM\"}" "$L/api/capture")
  RC=$(echo "$out" | jq -r '.path // empty'); [[ -n "$RC" ]] || { echo "capture of $REAL_STREAM failed: $out" >&2; return 1; }
  KI exec deploy/legacy-core -c legacy-core -- sh -c "echo $RC >> $MANIFEST" >/dev/null 2>&1
  ok "real capture taken ($(basename "$RC"))"
}

# ---- proxies -------------------------------------------------------------------------------------------------------------
proxy_post() { # <L|P> <json> -> prints the response body; tracks the key
  local base out k; [[ "$1" == L ]] && base="$L" || base="$P"
  out=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' -d "$2" "$base/api/media/proxy"); k=$(echo "$out" | jq -r '.key // empty' 2>/dev/null)
  [[ -n "$k" ]] && track "$1" "$k"; echo "$out"
}
pbase() { case "$1" in L) echo "$L";; P) echo "$P";; A) echo "$PA";; B) echo "$PB";; esac; }
proxy_doc() { curl -s --max-time 20 "$(pbase "$1")/api/media/proxy/$2"; }
# wait_proxy <L|P> <key> [timeout]: polls until complete/failed; prints the final doc; 0 = complete, 1 = failed, 2 = timeout
wait_proxy() {
  local side="$1" key="$2" t="${3:-$PROXY_TIMEOUT}" i doc s
  for ((i=0; i<t; i++)); do
    doc=$(proxy_doc "$side" "$key"); s=$(echo "$doc" | jq -r '.status // empty' 2>/dev/null)
    [[ "$s" == complete ]] && { echo "$doc"; return 0; }
    [[ "$s" == failed ]] && { echo "$doc"; return 1; }
    if [[ -z "$s" ]]; then if [[ "$side" == P ]]; then curl -s -o /dev/null --max-time 3 "$P/healthz" || p_pf_start; else curl -s -o /dev/null --max-time 3 "$L/api/health" || legacy_pf_start; fi; fi
    sleep 1
  done
  echo "$doc"; return 2
}
proxy_jobs() { KI get jobs -l app.kubernetes.io/component=proxy -o jsonpath='{range .items[*]}{.metadata.name} active={.status.active} succeeded={.status.succeeded} failed={.status.failed}{"\n"}{end}' 2>/dev/null; }
proxy_active() { KI get pods -l app.kubernetes.io/component=proxy --field-selector=status.phase!=Succeeded,status.phase!=Failed -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | grep -c . || true; }
proxy_pods_live() { KI get pods -l app.kubernetes.io/component=proxy -o jsonpath='{range .items[*]}{.metadata.name} {.status.phase}{"\n"}{end}' 2>/dev/null | awk '$2=="Running"||$2=="Pending"{print $1}'; }
wait_no_workers() { local i; for ((i=0; i<${1:-90}; i++)); do [[ -z "$(proxy_pods_live)" ]] && return 0; sleep 1; done; return 1; }
tools_step() { KI exec -i "$TOOLS_POD" -- python - "$@" < "$CDIR/stepper.py"; }
