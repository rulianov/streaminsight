#!/usr/bin/env bash
# Sourced by the cycle 3 (media-batch) checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
# Optional env:
#   GATEWAY_URL (default http://192.0.2.105)   ING_NS (streaminsight-ingest)   HELM_RELEASE (media-batch)
#   LEGACY_PF_PORT (18280)  MB_PF_PORT (18281)  JOB_TIMEOUT (300 s per job)
#   NODE_SSH (rulianov@192.0.2.105)  used to read the kernel log (sudo dmesg) and node disk
# SAFETY: everything runs against the STAGING cluster through port-forwards to 127.0.0.1 or GATEWAY_URL. The production
# monolith (192.0.2.159) is never contacted. Writes (POST) only go to the staging legacy-core and media-batch, for
# synthetic clips named si-* in uploads/. Created jobs are removed on exit (rows, cache files); clips by 99-cleanup.sh.
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
HELM_RELEASE="${HELM_RELEASE:-media-batch}"
JOB_TIMEOUT="${JOB_TIMEOUT:-300}"
LPORT="${LEGACY_PF_PORT:-18280}"; MPORT="${MB_PF_PORT:-18281}"
L="http://127.0.0.1:$LPORT"; M="http://127.0.0.1:$MPORT"
UP=/var/lib/streamscope/uploads
CC="$UP/si-cc.ts"; CC2="$UP/si-cc2.ts"; CC3="$UP/si-cc3.ts"
ALA="$UP/si-align-a.ts"; ALB="$UP/si-align-b.ts"
LGA="$UP/si-alignlong-a.ts"; LGB="$UP/si-alignlong-b.ts"
AU1="$UP/si-audio-1.ts"; AU2="$UP/si-audio-2.ts"; AU3="$UP/si-audio-3.ts"; AUS="$UP/si-audio-short.ts"
CLIPS="$CC $CC2 $CC3 $ALA $ALB $LGA $LGB $AU1 $AU2 $AU3 $AUS"
LCACHE=/var/lib/streamscope/cache; MCACHE=/var/lib/media-batch/cache
MARK_NAME=.si-test-marker
case "$GATEWAY_URL $L $M" in *192.0.2.159*) echo "refusing to run: production address in a target URL" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" -n "$ING_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }

# ---- port-forwards --------------------------------------------------------------------------------------------
LPF_PID=""; MPF_PID=""
legacy_pf_start() {
  [[ -n "$LPF_PID" ]] && kill "$LPF_PID" 2>/dev/null
  KI port-forward svc/legacy-core "$LPORT:80" >/dev/null 2>&1 & LPF_PID=$!
  for _ in $(seq 30); do curl -s -o /dev/null --max-time 2 "$L/api/health" && return 0; sleep 1; done; return 1
}
mb_pf_start() {
  [[ -n "$MPF_PID" ]] && kill "$MPF_PID" 2>/dev/null
  KI port-forward svc/media-batch-api "$MPORT:80" >/dev/null 2>&1 & MPF_PID=$!
  for _ in $(seq 30); do curl -s -o /dev/null --max-time 2 "$M/healthz" && return 0; sleep 1; done; return 1
}
need_pf() { legacy_pf_start && ok "port-forward legacy-core" || { bad "cannot reach legacy-core"; finish; exit 1; }
            mb_pf_start && ok "port-forward media-batch-api" || { bad "cannot reach media-batch-api"; finish; exit 1; }; }

# ---- job bookkeeping and cleanup ------------------------------------------------------------------------------
# Keys live in a file, not in shell arrays: submit() is normally called inside $(...) (a subshell), where array
# updates would be lost and cleanup_jobs would leave the jobs behind. Lines: "L <key>" or "M <key>".
TRACK_FILE=$(mktemp); PAUSED=""
track() { echo "$1 $2" >> "$TRACK_FILE"; }
pause_sj()   { KI annotate scaledjob "$1" autoscaling.keda.sh/paused=true --overwrite >/dev/null && PAUSED="$PAUSED $1"; }
unpause_sj() { KI annotate scaledjob "$1" autoscaling.keda.sh/paused- >/dev/null 2>&1; PAUSED=" ${PAUSED//$1/} "; }
unpause_all() { local s; for s in media-batch-worker media-batch-audio; do KI annotate scaledjob "$s" autoscaling.keda.sh/paused- >/dev/null 2>&1; done; PAUSED=""; }
# Remove what the tracked jobs created: DB rows and cache files on the media-batch side, cache files on the legacy side
# (legacy's in-memory job table cannot be cleared without a restart; completed entries there are harmless).
cleanup_jobs() {
  local keys_m keys_l
  keys_m=$(awk '$1=="M"{print $2}' "$TRACK_FILE" | sort -u | tr '\n' ' '); keys_l=$(awk '$1=="L"{print $2}' "$TRACK_FILE" | sort -u | tr '\n' ' ')
  if [[ -n "$keys_m" ]]; then
    db_sql "DELETE FROM jobs WHERE key = ANY(string_to_array(%s, ' '))" "${keys_m% }" >/dev/null 2>&1
    KI exec deploy/media-batch-api -- sh -c "cd $MCACHE && for k in $keys_m; do rm -rf media-jobs/\$k.json media-jobs/artifacts/\$k audio/\$k.json; done" >/dev/null 2>&1
  fi
  if [[ -n "$keys_l" ]]; then
    KI exec deploy/legacy-core -c legacy-core -- sh -c "cd $LCACHE && for k in $keys_l; do rm -rf media-jobs/\$k.json media-jobs/artifacts/\$k audio/\$k.json; done" >/dev/null 2>&1
  fi
  : > "$TRACK_FILE"
}
cleanup() {
  cleanup_jobs
  [[ -n "$PAUSED" ]] && unpause_all
  [[ -n "$LPF_PID" ]] && kill "$LPF_PID" 2>/dev/null
  [[ -n "$MPF_PID" ]] && kill "$MPF_PID" 2>/dev/null
  [[ -n "${LOAD_PID:-}" ]] && kill "$LOAD_PID" 2>/dev/null
  [[ -n "${LOAD_LOG:-}" ]] && rm -f "$LOAD_LOG"
  [[ -n "${SAMPLER_PID:-}" ]] && kill "$SAMPLER_PID" 2>/dev/null
  rm -f "$TRACK_FILE"
  return 0
}
trap cleanup EXIT

# ---- helpers ---------------------------------------------------------------------------------------------------
code() { curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$@"; }
now_s() { python3 -c "import time; print(time.time())"; }
# req <base> <METHOD> <path> [body]: prints "<http_code> <time_total>" on line 1 and the body from line 2 on.
req() {
  local base="$1" m="$2" p="$3" b="${4:-}"
  if [[ "$m" == POST ]]; then
    curl -s --max-time 60 -X POST -H 'Content-Type: application/json' --data-binary "$b" -w '\n%{http_code} %{time_total}' "$base$p" | awk '{a[NR]=$0} END{print a[NR]; for(i=1;i<NR;i++) print a[i]}'
  else
    curl -s --max-time 60 -w '\n%{http_code} %{time_total}' "$base$p" | awk '{a[NR]=$0} END{print a[NR]; for(i=1;i<NR;i++) print a[i]}'
  fi
}
# Submit a POST; prints the response body and tracks the key for cleanup. $1 = L|M
submit() { # side path body
  local base out k; [[ "$1" == L ]] && base="$L" || base="$M"
  out=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' -d "$3" "$base$2")
  k=$(echo "$out" | jq -r '.key // empty' 2>/dev/null); [[ -n "$k" ]] && track "$1" "$k"
  echo "$out"
}
base_of() { [[ "$1" == L ]] && echo "$L" || echo "$M"; }
job_doc() { curl -s --max-time 20 "$(base_of "$1")/api/media/jobs/$2"; }
job_status() { job_doc "$1" "$2" | jq -r '.status // .error'; }
# wait_job <L|M> <key> [timeout]: polls until complete/failed; prints the final doc; returns 0 when complete.
wait_job() {
  local side="$1" key="$2" t="${3:-$JOB_TIMEOUT}" i doc s
  for ((i=0; i<t; i++)); do
    doc=$(job_doc "$side" "$key"); s=$(echo "$doc" | jq -r '.status // empty' 2>/dev/null)
    [[ "$s" == complete ]] && { echo "$doc"; return 0; }
    [[ "$s" == failed ]] && { echo "$doc"; return 1; }
    if [[ -z "$s" ]]; then   # no JSON answer: the port-forward (it follows one pod) may have died
      if [[ "$side" == M ]]; then curl -s -o /dev/null --max-time 3 "$M/healthz" || mb_pf_start
      else curl -s -o /dev/null --max-time 3 "$L/api/health" || legacy_pf_start; fi
    fi
    sleep 1
  done
  echo "$doc"; return 2
}
# wait_audio <L|M> <path> [timeout]: polls GET /api/audio until complete/failed; prints the doc.
wait_audio() {
  local side="$1" path="$2" t="${3:-$JOB_TIMEOUT}" i doc s
  for ((i=0; i<t; i++)); do
    doc=$(curl -s --max-time 20 -G --data-urlencode "path=$path" "$(base_of "$side")/api/audio"); s=$(echo "$doc" | jq -r '.status // empty' 2>/dev/null)
    [[ "$s" == complete ]] && { echo "$doc"; return 0; }
    [[ "$s" == failed ]] && { echo "$doc"; return 1; }
    sleep 1
  done
  echo "$doc"; return 2
}
status_row() { db_sql "SELECT status FROM jobs WHERE key=%s" "$1"; }
attempts_of() { db_sql "SELECT attempts FROM jobs WHERE key=%s" "$1"; }
worker_of()   { db_sql "SELECT coalesce(worker,'') FROM jobs WHERE key=%s" "$1"; }

# Worker pods / Jobs. Components: media-batch-worker (align+captions) and media-batch-audio.
comp_sel() { echo "app.kubernetes.io/component=$1"; }
worker_pods() { KI get pods -l 'app.kubernetes.io/component in (media-batch-worker,media-batch-audio)' -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{" "}{.metadata.labels.app\.kubernetes\.io/component}{"\n"}{end}' 2>/dev/null; }
live_worker_pods() { worker_pods | awk '$2=="Running"||$2=="Pending"'; }
running_pod_of() { worker_pods | awk -v c="$1" '$2=="Running" && $3==c{print $1; exit}'; }
wait_pod() { local i p; for ((i=0; i<${2:-60}; i++)); do p=$(running_pod_of "$1"); [[ -n "$p" ]] && { echo "$p"; return 0; }; sleep 1; done; return 1; }
# Number of active Jobs of a component.
active_jobs() { KI get jobs -l "$(comp_sel "$1")" -o jsonpath='{range .items[*]}{.status.active}{"\n"}{end}' 2>/dev/null | grep -c '^1$' || true; }
wait_idle() { local i; for ((i=0; i<${1:-90}; i++)); do [[ -z "$(live_worker_pods)" ]] && return 0; sleep 1; done; return 1; }

# Run SQL inside a media-batch-api pod (credentials stay in the pod). $1 = SQL, $2.. = params. Tab-separated rows.
db_sql() {
  local args="null"   # no params at all: a literal % must not be parsed as a placeholder
  [[ $# -gt 1 ]] && args=$(printf '%s\n' "${@:2}" | jq -R . | jq -sc .)
  KI exec -i deploy/media-batch-api -- env "SQL=$1" "ARGS=$args" python - <<'PY'
import json, os, psycopg
with psycopg.connect(os.environ["MB_DB_URL"], autocommit=True) as c:
    cur = c.execute(os.environ["SQL"], json.loads(os.environ["ARGS"]))
    if cur.description:
        for row in cur.fetchall():
            print("\t".join(str(v) for v in row))
PY
}

# Kernel log (node): apparmor denials by operation/profile, counted. Needs passwordless sudo over ssh.
node() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "$@"; }
denials() { node 'sudo -n dmesg | grep -c "apparmor=\"DENIED\" operation=\"signal\""' 2>/dev/null; }
denials_all_ops() { node 'sudo -n dmesg | grep "apparmor=\"DENIED\"" | grep -o "operation=\"[a-z_]*\"" | sort | uniq -c | tr "\n" " "' 2>/dev/null; }
oom_kills() { node 'sudo -n dmesg | grep -ci "out of memory: killed\|oom-kill"' 2>/dev/null; }

# ---- test media (synthetic; created through legacy-core into uploads/ so both services see the same path) -------------
# si-cc*.ts      4 s H.264 TS with CEA-608 + native CEA-708 caption data (generator copied from tests/test_accessibility.py)
# si-alignlong-*  the same pair at 150 s (jobs of ~10-20 s, long enough to queue behind each other)
# si-align-a.ts  20 s, 25 fps testsrc2/mandelbrot blend + stereo sine; si-align-b.ts = a shifted by 1 s (offset +-25 frames)
# si-audio-*.ts  AAC mono sine, 2400 s (a few MB, about 12-15 s to analyse), so 2 audio jobs overlap observably; -short is 60 s.
media_ensure() {
  if KI exec deploy/legacy-core -c legacy-core -- sh -c "for f in $CLIPS; do test -s \$f || exit 1; done" 2>/dev/null && [[ "${FORCE_MEDIA:-0}" != "1" ]]; then
    # Fresh mtime = fresh job keys: legacy keeps finished jobs in memory (audio_jobs, MediaJobs.jobs) until it restarts.
    KI exec deploy/legacy-core -c legacy-core -- sh -c "touch $CLIPS" && ok "test clips present (mtime refreshed: fresh job keys)"; return 0
  fi
  KI exec -i deploy/legacy-core -c legacy-core -- sh -ec "
    cat > /tmp/mk.py; ff='ffmpeg -hide_banner -loglevel error -y'; cd $UP
    python /tmp/mk.py $CC 4 >/dev/null; rm -f /tmp/mk.py; cp $CC $CC2; cp $CC $CC3
    \$ff -f lavfi -i testsrc2=size=320x240:rate=25 -f lavfi -i mandelbrot=size=320x240:rate=25 -f lavfi -i sine=frequency=440:sample_rate=48000 \
      -t 20 -filter_complex '[0:v][1:v]blend=all_mode=average[v]' -map '[v]' -map 2:a -c:v libx264 -g 25 -c:a aac -ac 2 -f mpegts $ALA
    \$ff -ss 1 -i $ALA -c:v libx264 -g 25 -c:a aac -f mpegts $ALB
    n=0; for f in $AU1 $AU2 $AU3; do n=\$((n+1)); \$ff -f lavfi -i sine=frequency=\$((300+n*70)):sample_rate=48000 -t 2400 -c:a aac -b:a 32k -f mpegts \$f; done
    \$ff -f lavfi -i testsrc2=size=320x240:rate=25 -f lavfi -i mandelbrot=size=320x240:rate=25 -f lavfi -i sine=frequency=440:sample_rate=48000 \
      -t 150 -filter_complex '[0:v][1:v]blend=all_mode=average[v]' -map '[v]' -map 2:a -c:v libx264 -g 25 -c:a aac -ac 2 -f mpegts $LGA
    \$ff -ss 2 -i $LGA -c:v libx264 -g 25 -c:a aac -f mpegts $LGB
    \$ff -f lavfi -i sine=frequency=500:sample_rate=48000 -t 60 -c:a aac -b:a 64k -f mpegts $AUS
    mkdir -p $LCACHE; test -e $LCACHE/$MARK_NAME || touch $LCACHE/$MARK_NAME" < "$CDIR/make_captions_ts.py" >/dev/null \
    && ok "test clips created in uploads/ (si-*)" || { bad "cannot create test clips"; finish; exit 1; }
  KI exec deploy/media-batch-api -- sh -c "mkdir -p $MCACHE && test -e $MCACHE/$MARK_NAME || touch $MCACHE/$MARK_NAME" >/dev/null 2>&1
}

# ---- real content: live buffer captures of the staging inputs (POST /api/capture on the STAGING legacy-core) -----------------
# Two sports1 buffers taken ~20 s apart overlap (about 60 s each at ~20 Mbps = ~150 MB): the real alignment pair and audio file.
# One euronews buffer (MPEG-2 + DVB teletext subtitles + 6 mp2 audio) is the real captions sample. The paths are written to
# a manifest on the legacy data volume (cache/.si-test-captures) so 99-cleanup.sh deletes them through DELETE /api/capture.
REAL_STREAM_AV="${REAL_STREAM_AV:-sports1}"; REAL_STREAM_CC="${REAL_STREAM_CC:-euronews}"
MANIFEST="$LCACHE/.si-test-captures"
capture_buffer() { # stream_id -> prints the path, records it in the manifest
  local out p
  out=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' -d "{\"stream_id\":\"$1\"}" "$L/api/capture")
  p=$(echo "$out" | jq -r '.path // empty'); [[ -n "$p" ]] || { echo "capture of $1 failed: $out" >&2; return 1; }
  KI exec deploy/legacy-core -c legacy-core -- sh -c "echo $p >> $MANIFEST" >/dev/null 2>&1
  echo "$p"
}
real_ensure() { # sets RA RB RC (two overlapping sports1 buffers, one euronews buffer); reuses the manifest when present
  local have; have=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "cat $MANIFEST 2>/dev/null" 2>/dev/null | grep -c .)
  if (( have >= 3 )) && [[ "${FORCE_REAL:-0}" != "1" ]]; then
    RA=$(KI exec deploy/legacy-core -c legacy-core -- sed -n 1p "$MANIFEST"); RB=$(KI exec deploy/legacy-core -c legacy-core -- sed -n 2p "$MANIFEST"); RC=$(KI exec deploy/legacy-core -c legacy-core -- sed -n 3p "$MANIFEST")
    KI exec deploy/legacy-core -c legacy-core -- touch "$RA" "$RB" "$RC"; ok "real captures present ($(basename "$RA"), $(basename "$RB"), $(basename "$RC"))"; return 0
  fi
  RA=$(capture_buffer "$REAL_STREAM_AV") || return 1; sleep 20; RB=$(capture_buffer "$REAL_STREAM_AV") || return 1; RC=$(capture_buffer "$REAL_STREAM_CC") || return 1
  ok "real captures taken ($(basename "$RA"), $(basename "$RB"), $(basename "$RC"))"
}
