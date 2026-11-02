# Sourced by the cycle 2 (pq-service) checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
# Optional env:
#   GATEWAY_URL (default http://192.0.2.105)   ING_NS (streaminsight-ingest)   HELM_RELEASE (pq-service)
#   LEGACY_PF_PORT (18180)  PQ_PF_PORT (18181)  JOB_TIMEOUT (900 s per comparison)  CLIP_SECONDS (8)
#   PQ_IMAGE_TAG / PQ_IMAGE_REPO  for helm-based steps (default: what is deployed)
#   NODE_SSH (rulianov@192.0.2.105)  used only to read the kernel log (journalctl -k) for AppArmor denials
# SAFETY: everything runs against the STAGING cluster through port-forwards to 127.0.0.1 or GATEWAY_URL. The
# production monolith (192.0.2.159) is never contacted; the only POSTs go to /api/pq/jobs (a picture-quality
# comparison of synthetic test clips: no notification, capture or input is touched). Jobs created by a script are
# deleted on exit; test clips (si-test-*) are removed by 99-cleanup.sh (run-all.sh calls it).
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HELM_RELEASE="${HELM_RELEASE:-pq-service}"
JOB_TIMEOUT="${JOB_TIMEOUT:-900}"
CLIP_SECONDS="${CLIP_SECONDS:-8}"
LPORT="${LEGACY_PF_PORT:-18180}"; PPORT="${PQ_PF_PORT:-18181}"
L="http://127.0.0.1:$LPORT"; P="http://127.0.0.1:$PPORT"
PQ_DIR=/var/lib/streamscope/pq
REF="$PQ_DIR/references/si-test-master-540i.mov"
OUT1="$PQ_DIR/outputs/si-test-encode-270p.ts"
OUT2="$PQ_DIR/outputs/si-test-encode-540i-crf30.ts"
case "$GATEWAY_URL $L $P" in *192.0.2.159*) echo "refusing to run: production address in a target URL" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" -n "$ING_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }

# ---- port-forwards --------------------------------------------------------------------------------------------
LPF_PID=""; PPF_PID=""
legacy_pf_start() {
  [[ -n "$LPF_PID" ]] && kill "$LPF_PID" 2>/dev/null
  KI port-forward svc/legacy-core "$LPORT:80" >/dev/null 2>&1 & LPF_PID=$!
  for _ in $(seq 30); do curl -s -o /dev/null --max-time 2 "$L/api/health" && return 0; sleep 1; done; return 1
}
pq_pf_start() {
  [[ -n "$PPF_PID" ]] && kill "$PPF_PID" 2>/dev/null
  KI port-forward svc/pq-api "$PPORT:80" >/dev/null 2>&1 & PPF_PID=$!
  for _ in $(seq 30); do curl -s -o /dev/null --max-time 2 "$P/api/pq/jobs" && return 0; sleep 1; done; return 1
}

# ---- job bookkeeping and cleanup ------------------------------------------------------------------------------
# Ids live in a file, not in shell arrays: submit() is normally called inside $(...) (a subshell), where array
# updates would be lost and cleanup_jobs would leave the jobs behind.
PJOBS=(); LJOBS=(); PAUSED=0; TRACK_FILE=$(mktemp)
track_p() { PJOBS+=("$1"); echo "P $1" >> "$TRACK_FILE"; }
track_l() { LJOBS+=("$1"); echo "L $1" >> "$TRACK_FILE"; }
pause_workers()   { KI annotate scaledjob pq-worker autoscaling.keda.sh/paused=true --overwrite >/dev/null && PAUSED=1; }
unpause_workers() { KI annotate scaledjob pq-worker autoscaling.keda.sh/paused- >/dev/null 2>&1; PAUSED=0; }
cleanup_jobs() {
  local w id
  while read -r w id; do
    [[ -z "$id" ]] && continue
    if [[ "$w" == "P" ]]; then curl -s -o /dev/null --max-time 10 -X DELETE "$P/api/pq/jobs/$id"
    else curl -s -o /dev/null --max-time 10 -X DELETE "$L/api/pq/jobs/$id"; fi
  done < "$TRACK_FILE"
  : > "$TRACK_FILE"; PJOBS=(); LJOBS=()
}
cleanup() {
  cleanup_jobs
  [[ "$PAUSED" == "1" ]] && unpause_workers
  [[ -n "$LPF_PID" ]] && kill "$LPF_PID" 2>/dev/null
  [[ -n "$PPF_PID" ]] && kill "$PPF_PID" 2>/dev/null
  [[ -n "${LOAD_PID:-}" ]] && kill "$LOAD_PID" 2>/dev/null
  [[ -n "${LOAD_LOG:-}" ]] && rm -f "$LOAD_LOG"
  rm -f "$TRACK_FILE"
  return 0
}
trap cleanup EXIT
need_pf() { legacy_pf_start && ok "port-forward legacy-core" || { bad "cannot reach legacy-core"; finish; exit 1; }
            pq_pf_start && ok "port-forward pq-api" || { bad "cannot reach pq-api"; finish; exit 1; }; }

# ---- helpers ---------------------------------------------------------------------------------------------------
code() { curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$@"; }
# Volatile fields dropped before comparing documents from the two services.
VOL='walk(if type=="object" then del(.id,.created,.started,.finished,.progress,.threads,.vmaf_filter,.mtime) else . end)'

# Submit a body to base URL ($1 = $P or $L); prints the response JSON. Tracks created ids for cleanup.
submit() {
  local base="$1" body="$2" out
  out=$(curl -s --max-time 120 -X POST -H 'Content-Type: application/json' -d "$body" "$base/api/pq/jobs")
  local id
  for id in $(echo "$out" | jq -r 'if type=="array" then .[].id else empty end' 2>/dev/null); do
    if [[ "$base" == "$P" ]]; then track_p "$id"; else track_l "$id"; fi
  done
  echo "$out"
}
body_two() { # extended flag: true|false
  printf '{"reference":{"path":"%s"},"outputs":[{"path":"%s"},{"path":"%s"}],"model":"hd","extended":%s}' "$REF" "$OUT1" "$OUT2" "$1"; }
body_one() { printf '{"reference":{"path":"%s"},"outputs":[{"path":"%s"}],"model":"hd","extended":%s%s}' "$REF" "$OUT1" "$1" "${2:-}"; }
status_of() { curl -s --max-time 15 "$1/api/pq/jobs/$2" | jq -r '.status // .error'; }
progress_of() { curl -s --max-time 15 "$1/api/pq/jobs/$2" | jq -r '.progress // 0'; }
# wait_status <base> <id> <status> [timeout_s]
wait_status() {
  local base="$1" id="$2" want="$3" t="${4:-$JOB_TIMEOUT}" i s
  for ((i=0; i<t; i++)); do
    s=$(status_of "$base" "$id"); [[ "$s" == "$want" ]] && return 0
    # No answer at all: the port-forward died (it follows one pod; a rollout of pq-api kills it). Restart it.
    if [[ -z "$s" || "$s" == "null" ]] && ! curl -s -o /dev/null --max-time 3 "$base/api/pq/jobs"; then
      [[ "$base" == "$P" ]] && pq_pf_start || legacy_pf_start
    fi
    [[ "$s" == "failed" && "$want" != "failed" ]] && { echo "job $id failed: $(curl -s "$base/api/pq/jobs/$id" | jq -r .error)"; return 1; }
    sleep 1
  done
  echo "timeout waiting for $id = $want (last: $s)"; return 1
}
# wait_progress <base> <id> <min> [timeout]
wait_progress() {
  local base="$1" id="$2" min="$3" t="${4:-$JOB_TIMEOUT}" i p s
  for ((i=0; i<t*2; i++)); do
    s=$(status_of "$base" "$id"); p=$(progress_of "$base" "$id")
    [[ "$s" == "complete" || "$s" == "failed" ]] && { echo "finished early ($s) at progress $p"; return 1; }
    awk -v p="$p" -v m="$min" 'BEGIN{exit !(p>=m)}' && return 0
    sleep 0.5
  done; return 1
}
worker_pods() { KI get pods -l app.kubernetes.io/component=worker -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}' 2>/dev/null; }
running_worker_pod() { worker_pods | awk '$2=="Running"{print $1; exit}'; }
wait_worker_pod() { local i p; for ((i=0; i<${1:-60}; i++)); do p=$(running_worker_pod); [[ -n "$p" ]] && { echo "$p"; return 0; }; sleep 1; done; return 1; }
# Number of worker Jobs that are active right now.
active_jobs() { KI get jobs -l app.kubernetes.io/component=worker -o jsonpath='{range .items[*]}{.status.active}{"\n"}{end}' 2>/dev/null | grep -c '^1$' || true; }
# Run SQL read/write inside a pq-api pod (credentials stay in the pod). $1 = SQL, $2.. = params. Prints tab-separated rows.
db_sql() {
  local args="null"   # no params at all: a literal % (LIKE 'x%') must not be parsed as a placeholder
  [[ $# -gt 1 ]] && args=$(printf '%s\n' "${@:2}" | jq -R . | jq -sc .)
  KI exec -i deploy/pq-api -- env "SQL=$1" "ARGS=$args" python - <<'PY'
import json, os, psycopg
with psycopg.connect(os.environ["PQ_DB_URL"], autocommit=True) as c:
    cur = c.execute(os.environ["SQL"], json.loads(os.environ["ARGS"]))
    if cur.description:
        for row in cur.fetchall():
            print("\t".join(str(v) for v in row))
PY
}
# Synthesise the test clips inside legacy-core (data PVC). Files are named si-test-*; 99-cleanup.sh removes them.
media_ensure() {
  if KI exec deploy/legacy-core -- sh -c "test -s $REF && test -s $OUT1 && test -s $OUT2" 2>/dev/null && [[ "${FORCE_MEDIA:-0}" != "1" ]]; then
    ok "test clips present"; return 0
  fi
  KI exec deploy/legacy-core -- sh -ec "
    d=$PQ_DIR; ff='ffmpeg -hide_banner -loglevel error -y'
    mkdir -p \$d/references \$d/outputs
    \$ff -f lavfi -i testsrc2=size=960x540:rate=60000/1001 -f lavfi -i mandelbrot=size=960x540:rate=60000/1001 -t $CLIP_SECONDS \
      -filter_complex '[0:v][1:v]blend=all_mode=average,tinterlace=mode=interleave_top,setfield=tff' \
      -c:v prores_ks -profile:v 1 -flags +ildct+ilme -field_order tt $REF
    \$ff -ss 1 -i $REF -vf bwdif=mode=send_frame,scale=480:270 -c:v libx264 -crf 24 -r 30000/1001 -an $OUT1
    \$ff -i $REF -c:v libx264 -crf 30 -an $OUT2" >/dev/null \
    && ok "test clips created (${CLIP_SECONDS}s)" || { bad "cannot create test clips"; finish; exit 1; }
}
