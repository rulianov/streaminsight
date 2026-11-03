#!/usr/bin/env bash
# Sourced by the cycle 6 (ts-analysis) checks. Builds on tests/cycle0/common.sh (KUBECONFIG required, never printed).
# L = legacy-core Service (staging), P = ts-analysis-api Service, PA/PB = the two API pods individually, G = the gateway.
# Optional env: GATEWAY_URL (http://192.0.2.105)  ING_NS  HELM_RELEASE (ts-analysis)  NODE_SSH  JOB_TIMEOUT (300 s)
#   LEGACY_PF_PORT 18390  TA_PF_PORT 18391  PODA_PF_PORT 18392  PODB_PF_PORT 18393
# SAFETY: everything runs against the STAGING cluster (port-forwards to 127.0.0.1, in-cluster pods, GATEWAY_URL). The production
# monolith (192.0.2.159) is never contacted. POSTs only go to the staging legacy-core and ts-analysis, for synthetic clips named
# si6-* in uploads/ (and live buffer captures taken on staging). DELETE /api/database is only sent with scopes that cannot wipe
# legacy data (scope=analysis on ids this suite created; scope=all only against a stub legacy in a scratch pod). Everything created
# is removed by 99-cleanup.sh. The shared PostgreSQL/NATS are never taken down: outages are emulated with scratch pods that use a
# scratch schema (tascratch*) of the analysis database and unreachable URLs.
source "$(dirname "${BASH_SOURCE[0]}")/../cycle0/common.sh"
CDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$CDIR/../.." && pwd)"
HELM_RELEASE="${HELM_RELEASE:-ts-analysis}"
JOB_TIMEOUT="${JOB_TIMEOUT:-300}"
LPORT="${LEGACY_PF_PORT:-18390}"; PPORT="${TA_PF_PORT:-18391}"; APORT="${PODA_PF_PORT:-18392}"; BPORT="${PODB_PF_PORT:-18393}"
L="http://127.0.0.1:$LPORT"; P="http://127.0.0.1:$PPORT"; PA="http://127.0.0.1:$APORT"; PB="http://127.0.0.1:$BPORT"; G="$GATEWAY_URL"
UP=/var/lib/streamscope/uploads; CAPS=/var/lib/streamscope/captures; LCACHE=/var/lib/streamscope/cache
S1="$UP/si6-s1.ts"; RAND="$UP/si6-rand.ts"; EMPTY="$UP/si6-empty.ts"; PROGF="$UP/si6-prog.ts"; LINK="$UP/si6-s1b.ts"
BURST=""; for n in 1 2 3 4 5 6 7 8 9 10; do BURST="$BURST $UP/si6-b$n.ts"; done
CLIPS="$S1 $RAND $EMPTY $PROGF $LINK $UP/si6-r3x8.ts $UP/si6-vanish.ts $UP/si6-tie.ts $BURST"
MANIFEST="$LCACHE/.si6-test-captures"
ID_BASE=1000000
case "$GATEWAY_URL $L $P" in *192.0.2.159*) echo "refusing to run: production address in a target URL" >&2; exit 2;; esac
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
HELM() { helm --kubeconfig "$KUBECONFIG" -n "$ING_NS" "$@"; }
KI() { K -n "$ING_NS" "$@"; }
urlenc() { python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$1"; }

# ---- port-forwards --------------------------------------------------------------------------------------------
# kubectl port-forward dies now and then or stays alive without serving. Each one runs under a supervisor loop that probes the local port
# every 3 s and restarts kubectl after four failed probes. Supervisors are tracked by pid files in $PFDIR (not shell variables: the helpers
# are also called inside $(...) subshells); start is idempotent; cleanup kills them all. Every curl has a default --max-time and retries.
PFDIR=$(mktemp -d)
curl() {
  local a mt=1; for a in "$@"; do [[ "$a" == --max-time || "$a" == -m ]] && mt=0; done
  if (( mt )); then command curl --max-time 300 --retry 5 --retry-delay 1 --retry-all-errors "$@"; else command curl --retry 5 --retry-delay 1 --retry-all-errors "$@"; fi
}
pf_free() { local p; p=$(lsof -ti "tcp:$1" -sTCP:LISTEN 2>/dev/null); [[ -n "$p" ]] && kill $p 2>/dev/null; sleep 0.3; }
pf_stop() { local f="$PFDIR/$1" p; [[ -f "$f" ]] || return 0; p=$(cat "$f"); pkill -P "$p" 2>/dev/null; kill "$p" 2>/dev/null; rm -f "$f"; return 0; }
pf_stop_all() { local f; for f in "$PFDIR"/*; do [[ -f "$f" ]] && pf_stop "$(basename "$f")"; done; rm -rf "$PFDIR"; return 0; }
pf_wait() { local url="$1" i; for i in $(seq 60); do command curl -s -o /dev/null --max-time 2 "$url" && return 0; sleep 0.5; done; return 1; }
pf_run() { # port target remote-port health-path : idempotent
  local f="$PFDIR/$1"; [[ -f "$f" ]] && kill -0 "$(cat "$f")" 2>/dev/null && return 0
  pf_free "$1"
  ( while :; do
      kubectl --kubeconfig="$KUBECONFIG" -n "${PF_NS:-$ING_NS}" port-forward "$2" "$1:$3" >/dev/null 2>&1 & k=$!; fails=0
      while kill -0 "$k" 2>/dev/null; do
        sleep 3
        if command curl -s -o /dev/null -m 10 "http://127.0.0.1:$1$4"; then fails=0; else fails=$((fails+1)); (( fails >= 4 )) && { kill "$k" 2>/dev/null; break; }; fi
      done
      wait "$k" 2>/dev/null; sleep 1
    done ) >/dev/null 2>&1 &
  echo $! > "$f"; disown $! 2>/dev/null
}
legacy_pf_start() { pf_run "$LPORT" svc/legacy-core 80 /api/health; pf_wait "$L/api/health"; }
p_pf_start() { pf_run "$PPORT" svc/ts-analysis-api 80 /healthz; pf_wait "$P/healthz"; }
api_pods() { KI get pods -l app.kubernetes.io/name=ts-analysis,app.kubernetes.io/component=api --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | sort; }
pods_pf_start() { # (re)target the pod port-forwards at the first two Running API pods
  local a b; read -r a b < <(api_pods | head -2 | tr '\n' ' ')
  pf_stop "$APORT"; pf_stop "$BPORT"; PODA="$a"; PODB="$b"
  pf_run "$APORT" "pod/$a" 8080 /healthz; pf_run "$BPORT" "pod/$b" 8080 /healthz
  pf_wait "$PA/healthz" && pf_wait "$PB/healthz"
}
need_pf() { legacy_pf_start && ok "port-forward legacy-core" || { bad "cannot reach legacy-core"; finish; exit 1; }
            p_pf_start && ok "port-forward ts-analysis-api" || { bad "cannot reach ts-analysis-api"; finish; exit 1; }; }

# ---- bookkeeping and cleanup ----------------------------------------------------------------------------------
# Analysis ids created by the tests live in a file (subshell safe). Lines: "L <id>" or "P <id>".
TRACK_FILE=$(mktemp); PAUSED=""
track() { echo "$1 $2" >> "$TRACK_FILE"; }
cleanup_rows() {
  local ip il
  ip=$(awk '$1=="P"{print $2}' "$TRACK_FILE" | sort -u | tr '\n' ' '); il=$(awk '$1=="L"{print $2}' "$TRACK_FILE" | sort -u)
  [[ -n "$ip" ]] && db_sql "DELETE FROM analyses WHERE id = ANY(string_to_array(%s, ' ')::bigint[])" "${ip% }" >/dev/null 2>&1
  for i in $il; do   # staging legacy-core, the suite's own finished analyses only (scope=analysis)
    command curl -s -o /dev/null --max-time 20 -X DELETE -H 'Content-Type: application/json' -d "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$i}" "$L/api/database"
  done
  : > "$TRACK_FILE"
}
pause_sj() { KI annotate scaledjob ts-analysis-worker autoscaling.keda.sh/paused=true --overwrite >/dev/null && PAUSED=1; }
unpause_all() { KI annotate scaledjob ts-analysis-worker autoscaling.keda.sh/paused- >/dev/null 2>&1; PAUSED=""; }
cleanup() {
  cleanup_rows
  [[ -n "$PAUSED" ]] && unpause_all
  pf_stop_all
  for p in "${LOAD_PID:-}" "${SAMPLER_PID:-}"; do [[ -n "$p" ]] && kill $p 2>/dev/null; done
  [[ -n "${LOAD_LOG:-}" ]] && rm -f "$LOAD_LOG"
  rm -f "$TRACK_FILE"
  return 0
}
trap cleanup EXIT

# ---- SQL / NATS (credentials stay in the pod) -----------------------------------------------------------------------
db_sql() { # $1 = SQL, $2.. = params. Tab-separated rows. Database `analysis`, schema from DB_SCHEMA (default public)
  local args="null" i out rc tries=1; [[ $# -gt 1 ]] && args=$(printf '%s\n' "${@:2}" | jq -R . | jq -sc .)
  [[ "$1" == SELECT* ]] && tries=4        # reads are retried when the exec stream dies (writes are not: they may have been executed)
  for ((i=0; i<tries; i++)); do
    out=$(KI exec -i deploy/ts-analysis-api -- env "SQL=$1" "ARGS=$args" "SCH=${DB_SCHEMA:-public}" python - 2>"$PFDIR/db_sql.err" <<'PY'
import json, os, psycopg
with psycopg.connect(os.environ["TA_DB_URL"], autocommit=True) as c:
    c.execute("SET search_path TO " + os.environ["SCH"])
    cur = c.execute(os.environ["SQL"], json.loads(os.environ["ARGS"]))
    if cur.description:
        for row in cur.fetchall():
            print("\t".join(str(v) for v in row))
PY
    ); rc=$?
    (( rc == 0 )) && { [[ -n "$out" ]] && printf '%s\n' "$out"; return 0; }
    sleep 1
  done
  cat "$PFDIR/db_sql.err" >&2; return $rc
}
# (kubectl exec streams over the workstation link now and then die with "websocket: close 1006"; the read-only commands are retried)
nats_tool() {
  local i out rc
  for i in 1 2 3 4; do
    out=$(KI exec -i deploy/ts-analysis-api -- python - "$@" < "$CDIR/nats_tool.py" 2>"$PFDIR/nats_tool.err"); rc=$?
    if (( rc == 0 )); then printf '%s\n' "$out" | sed '/^$/d'; return 0; fi
    [[ "$1" == publish-dup || "$1" == purge ]] && break
    sleep 2
  done
  cat "$PFDIR/nats_tool.err" >&2; return $rc
}
status_row() { db_sql "SELECT status FROM analyses WHERE id=%s" "$1"; }
attempts_of() { db_sql "SELECT attempts FROM analyses WHERE id=%s" "$1"; }
worker_of() { db_sql "SELECT coalesce(worker,'') FROM analyses WHERE id=%s" "$1"; }
active_rows() { db_sql "SELECT count(*) FROM analyses WHERE status IN ('queued','running')"; }

# ---- node (kernel log) -----------------------------------------------------------------------------------------
node() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$NODE_SSH" "$@"; }
# CoreDNS (comm="coredns") produces signal denials every few hours; it is not ours (cycle 4 finding) and is excluded
# signal=urg is the Go runtime's goroutine preemption signal (CoreDNS and the NATS server, both confined, signal unconfined peers); never ours
denials() { node 'sudo -n dmesg | grep "apparmor=\"DENIED\" operation=\"signal\"" | grep -v "comm=\"coredns\"" | grep -vc "signal=urg"' 2>/dev/null; }
denials_all_ops() { node 'sudo -n dmesg | grep "apparmor=\"DENIED\"" | grep -o "operation=\"[a-z_]*\"" | sort | uniq -c | tr "\n" " "' 2>/dev/null; }
oom_kills() { node 'sudo -n dmesg | grep -ci "out of memory: killed\|oom-kill"' 2>/dev/null; }

# ---- HTTP helpers ------------------------------------------------------------------------------------------------
code() { curl -s -o /dev/null -w '%{http_code}' --max-time 60 "$@"; }
now_s() { python3 -c "import time; print(time.time())"; }
fetch() { local b="$1" p="$2" o="$3"; shift 3; curl -s --max-time 120 -D "$o.hdr" -o "$o.body" "$@" "$b$p" -w '%{http_code}'; tr -d '\r' < "$o.hdr" > "$o.hdr.t" && mv "$o.hdr.t" "$o.hdr"; }
hdr_of() { grep -i "^$2:" "$1" | head -1 | sed -E 's/^[^:]+:[[:space:]]*//'; }
post() { curl -s --max-time 60 -X POST -H 'Content-Type: application/json' --data-binary "$3" -w '\n%{http_code}' "$1$2" | awk '{a[NR]=$0} END{print a[NR]; for(i=1;i<NR;i++) print a[i]}'; }
pbase() { case "$1" in L) echo "$L";; P) echo "$P";; A) echo "$PA";; B) echo "$PB";; G) echo "$G";; esac; }
# analyze <L|P> <path> : POST /api/analyze, prints the analysis id, tracks it ("" when refused)
analyze() {
  local out i; out=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$2\"}" "$(pbase "$1")/api/analyze")
  i=$(echo "$out" | jq -r '.analysis_id // empty' 2>/dev/null); [[ -n "$i" ]] && track "$1" "$i"; echo "$i"
}
analysis_doc() { curl -s --max-time 30 "$(pbase "$1")/api/analysis/$2"; }
# wait_analysis <L|P> <id> [timeout] : polls the detail until complete/failed; 0 = complete, 1 = failed, 2 = timeout
wait_analysis() {
  local side="$1" id="$2" t="${3:-$JOB_TIMEOUT}" i s
  for ((i=0; i<t; i++)); do
    s=$(curl -s --max-time 20 "$(pbase "$side")/api/analysis/$id" | jq -r '.status // empty' 2>/dev/null)
    [[ "$s" == complete ]] && return 0; [[ "$s" == failed ]] && return 1
    if [[ -z "$s" ]]; then if [[ "$side" == P ]]; then curl -s -o /dev/null --max-time 3 "$P/healthz" || p_pf_start; else curl -s -o /dev/null --max-time 3 "$L/api/health" || legacy_pf_start; fi; fi
    sleep 1
  done
  return 2
}
list_row() { curl -s --max-time 20 "$(pbase "${3:-P}")/api/analyses?limit=5000" | jq -c --argjson i "$1" '.[]|select(.id==$i)'; }

# ---- Workers ---------------------------------------------------------------------------------------------------------
worker_pods() { KI get pods -l app.kubernetes.io/component=worker,app.kubernetes.io/name=ts-analysis -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}' 2>/dev/null; }
live_worker_pods() { worker_pods | awk '$2=="Running"||$2=="Pending"{print $1}'; }
wait_idle() { local i; for ((i=0; i<${1:-90}; i++)); do [[ -z "$(live_worker_pods)" ]] && return 0; sleep 1; done; return 1; }
active_jobs() { KI get jobs -l app.kubernetes.io/component=worker,app.kubernetes.io/name=ts-analysis -o jsonpath='{range .items[*]}{.status.active}{"\n"}{end}' 2>/dev/null | grep -c '^1$' || true; }
img_of() { KI get deploy ts-analysis-api -o jsonpath='{.spec.template.spec.containers[0].image}'; }

# ---- test media (generated in legacy-core into uploads/ so that both services see the same path) --------------------------------
# si6-s1     S1: synthetic 30 s 1080i25 H.264 + AC-3 with 4 SCTE-35 cues (one bad CRC) and one CC error (make_scte_ts.py)
# si6-rand   188-byte aligned random bytes   si6-empty  0 bytes   si6-s1b  S1 with a different mtime (second copy, same content)
# si6-b1..10 copies of S1 (burst test)       si6-prog   S1 x N concatenated: long enough to see progress for > 10 s
media_ensure() {
  if KI exec deploy/legacy-core -c legacy-core -- sh -c "for f in $S1 $RAND $PROGF $BURST $LINK; do test -s \$f || exit 1; done; test -e $EMPTY" 2>/dev/null && [[ "${FORCE_MEDIA:-0}" != "1" ]]; then
    ok "test clips present"; return 0
  fi
  KI exec -i deploy/legacy-core -c legacy-core -- python - "$S1" 30 < "$CDIR/make_scte_ts.py" >/dev/null || { bad "cannot create S1"; finish; exit 1; }
  KI exec deploy/legacy-core -c legacy-core -- sh -ec "
    head -c \$((188*4000)) /dev/urandom > $RAND; : > $EMPTY; cp $S1 $LINK
    for f in $BURST; do cp $S1 \$f; done
    rm -f $PROGF; i=0; while [ \$i -lt ${PROG_COPIES:-48} ]; do cat $S1 >> $PROGF; i=\$((i+1)); done" >/dev/null \
    && ok "test clips created in uploads/ (si6-*)" || { bad "cannot create test clips"; finish; exit 1; }
}

# ---- real content (POST /api/capture on the STAGING legacy-core; legacy auto-analyses the capture = the L result) ---------------
# manifest lines: "R1 <path> <L analysis id>" (Hallmark with SCTE-35), "R2 <path> <id>" (SPORTS1-VVC 60 s buffer), "R3 <path> <id>" (20 Mb/s Hallmark buffer)
real_get() { KI exec deploy/legacy-core -c legacy-core -- sh -c "grep '^$1 ' $MANIFEST 2>/dev/null | head -1" 2>/dev/null; }
real_add() { KI exec deploy/legacy-core -c legacy-core -- sh -c "echo '$1' >> $MANIFEST" >/dev/null 2>&1; }
r2_ensure() { # R2: 60 s SPORTS1-VVC buffer
  local line out path id
  line=$(real_get R2); [[ -n "$line" ]] && { R2=$(echo "$line" | awk '{print $2}'); R2_L=$(echo "$line" | awk '{print $3}'); KI exec deploy/legacy-core -c legacy-core -- touch "$R2"; return 0; }
  out=$(curl -s --max-time 90 -X POST -H 'Content-Type: application/json' -d '{"stream_id":"SPORTS1-VVC"}' "$L/api/capture")
  path=$(echo "$out" | jq -r '.path // empty'); id=$(echo "$out" | jq -r '.analysis_id // empty'); [[ -n "$path" ]] || { echo "SPORTS1-VVC capture failed: $out" >&2; return 1; }
  real_add "R2 $path $id"; R2=$path; R2_L=$id; wait_analysis L "$id" 300 || { echo "L analysis of R2 failed" >&2; return 1; }
}
r1_ensure() { # R1: Hallmark recording with SCTE-35: an armed scte35 trigger (pre 10 s, post 20 s); legacy analyses the recording by itself
  local line before out i path id
  line=$(real_get R1); [[ -n "$line" ]] && { R1=$(echo "$line" | awk '{print $2}'); R1_L=$(echo "$line" | awk '{print $3}'); KI exec deploy/legacy-core -c legacy-core -- touch "$R1"; return 0; }
  before=$(curl -s "$L/api/analyses?limit=1" | jq -r '.[0].id')
  out=$(curl -s --max-time 30 -X POST -H 'Content-Type: application/json' -d '{"stream_id":"hallmark","scte35":true,"pre_s":10,"post_s":20}' "$L/api/capture/trigger")
  echo "$out" | jq -e .armed_at >/dev/null 2>&1 || { echo "arming the trigger failed: $out" >&2; return 1; }
  echo "  trigger armed on hallmark; waiting up to ${R1_WAIT:-1500} s for a SCTE-35 event and the analysis of the recording"
  for ((i=0; i<${R1_WAIT:-1500}; i+=5)); do
    row=$(curl -s "$L/api/analyses?limit=20" | jq -c --argjson b "$before" '[.[]|select(.id>$b and (.path|test("hallmark")))]|.[0]//empty')
    if [[ -n "$row" ]]; then id=$(echo "$row" | jq -r .id); path=$(echo "$row" | jq -r .path); real_add "R1 $path $id"; R1=$path; R1_L=$id; wait_analysis L "$id" 300; return 0; fi
    sleep 5
  done
  echo "no recording within the wait; fallback needed" >&2; return 1
}
r3_ensure() { # R3: a 20 Mb/s buffer (throughput)
  local line out path id
  line=$(real_get R3); [[ -n "$line" ]] && { R3=$(echo "$line" | awk '{print $2}'); R3_L=$(echo "$line" | awk '{print $3}'); KI exec deploy/legacy-core -c legacy-core -- touch "$R3"; return 0; }
  out=$(curl -s --max-time 90 -X POST -H 'Content-Type: application/json' -d '{"stream_id":"NEWS1-SRT-DIRECT-MAIN"}' "$L/api/capture")
  path=$(echo "$out" | jq -r '.path // empty'); id=$(echo "$out" | jq -r '.analysis_id // empty'); [[ -n "$path" ]] || { echo "R3 capture failed: $out" >&2; return 1; }
  real_add "R3 $path $id"; R3=$path; R3_L=$id; wait_analysis L "$id" 300
}

# ---- one-shot / long-lived pods built from the service image -----------------------------------------------------------------------
TOOLS_POD=ta6-tools
tools_start() { # the service image running sleep: in-cluster client for the API Service / pods
  KI get pod "$TOOLS_POD" >/dev/null 2>&1 && return 0
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $TOOLS_POD, labels: { app.kubernetes.io/name: ta6-tools } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  terminationGracePeriodSeconds: 1
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: t
      image: $(img_of)
      command: ["sleep", "7200"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
      resources: { requests: { cpu: 100m, memory: 128Mi } }
      volumeMounts: [ { name: tmp, mountPath: /tmp } ]
  volumes: [ { name: tmp, emptyDir: { sizeLimit: 256Mi } } ]
YAML
  KI wait --for=condition=Ready pod/"$TOOLS_POD" --timeout=90s >/dev/null
}
tools_stop() { KI delete pod "$TOOLS_POD" --ignore-not-found --wait=false >/dev/null 2>&1; }

# ---- resource sampling from inside the pods (cgroup v2; `kubectl top` lags too much for short-lived worker pods) ------------------
# pod_sampler <outfile> <label-selector> [interval]: lines "epoch pod mem_current mem_peak cpu_usec" for every Running pod of the selector
pod_sampler() {
  local out="$1" sel="$2" iv="${3:-2}"
  ( while :; do
      for p in $(KI get pods -l "$sel" --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null); do
        ( r=$(KI exec "$p" -- sh -c 'echo $(cat /sys/fs/cgroup/memory.current) $(cat /sys/fs/cgroup/memory.peak) $(grep usage_usec /sys/fs/cgroup/cpu.stat | cut -d" " -f2)' 2>/dev/null); [[ -n "$r" ]] && echo "$(date +%s.%N | cut -c1-14) $p $r" >> "$out" ) &
      done
      sleep "$iv"
    done ) >/dev/null 2>&1 &
  echo $!; disown $! 2>/dev/null
}
# sample_peaks <file> : per pod: peak memory (MiB, memory.peak), peak and mean CPU (cores, from usage_usec deltas); one summary line per pod, then "ALL maxmem maxcpu"
sample_peaks() {
  python3 - "$1" <<'PY'
import collections, sys
rows = collections.defaultdict(list)
try:
    lines = open(sys.argv[1]).readlines()
except OSError:
    lines = []
for line in lines:
    f = line.split()
    if len(f) == 5:
        rows[f[1]].append((float(f[0]), int(f[2]), int(f[3]), int(f[4])))
mm = mc = 0
for pod, r in sorted(rows.items()):
    r.sort()
    peak = max(x[2] for x in r) / 1048576
    rates = [(b[3] - a[3]) / 1e6 / (b[0] - a[0]) for a, b in zip(r, r[1:]) if b[0] - a[0] > 0.5]
    pc = max(rates) if rates else 0.0
    mean = (r[-1][3] - r[0][3]) / 1e6 / (r[-1][0] - r[0][0]) if len(r) > 1 and r[-1][0] > r[0][0] else 0.0
    mm, mc = max(mm, peak), max(mc, pc)
    print(f"  {pod}: {len(r)} samples, memory peak {peak:.0f} MiB, cpu peak {pc:.2f} cores, mean {mean:.2f} cores")
print(f"ALL {mm:.0f} {mc:.2f}")
PY
}

# ---- row watcher: millisecond-resolution state changes of one analysis row (runs in the API pod, background) ---------------------------
# watch_row <id> <outfile> [seconds]: lines "epoch status worker progress attempts" on every change (polls every 50 ms)
watch_row() {
  ( KI exec -i deploy/ts-analysis-api -- env "ID=$1" "SECS=${3:-90}" python - <<'PY'
import os, time, psycopg
c = psycopg.connect(os.environ["TA_DB_URL"], autocommit=True)
last, end = None, time.time() + float(os.environ["SECS"])
while time.time() < end:
    r = c.execute("SELECT status, coalesce(worker,''), coalesce(progress,0), attempts FROM analyses WHERE id=%s", (int(os.environ["ID"]),)).fetchone()
    key = (r[0], r[1], r[3]) if r else None
    if key != last:
        print("%.3f %s %s %s %s" % (time.time(), r[0] if r else "gone", r[1] if r else "-", r[2] if r else 0, r[3] if r else 0), flush=True)
        last = key
    time.sleep(0.05)
PY
  ) > "$2" 2>/dev/null &
  echo $!; disown $! 2>/dev/null
}

# ---- scratch pods (never touch the shared deployment, PostgreSQL schema `public` or the real NATS subjects of the suite) -------------------
# A scratch pod runs the service image against the scratch schema `tascratch` of the analysis database (own tables, own outbox, own id base 7000000).
# Outages are emulated per pod: a label (ta6-block-nats / ta6-block-pg = "true") selects the pod in a NetworkPolicy that refuses new connections to
# NATS / PostgreSQL (the shared servers keep running); removing the label ends the outage in the same process.
SCR_SCHEMA=tascratch; SCR_BASE=7000000
scr_policies() {
  local nats_ip nats_svc pg_ips ex
  nats_svc=$(K -n "$DATA_NS" get svc nats -o jsonpath='{.spec.clusterIP}'); nats_ip=$(K -n "$DATA_NS" get pod nats-0 -o jsonpath='{.status.podIP}')
  pg_ips="$(K -n "$DATA_NS" get svc si-pg-rw -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-r -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get svc si-pg-ro -o jsonpath='{.spec.clusterIP}') $(K -n "$DATA_NS" get pods -l cnpg.io/cluster=si-pg -o jsonpath='{.items[*].status.podIP}')"
  for kind in nats pg; do
    if [[ $kind == nats ]]; then ex="$nats_svc/32 $nats_ip/32"; else ex=$(for i in $pg_ips; do echo -n "$i/32 "; done); fi
    cat <<YAML | KI apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: ta6-block-$kind, labels: { app.kubernetes.io/name: ta6-scratch } }
spec:
  podSelector: { matchLabels: { ta6-block-$kind: "true" } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ $(echo $ex | sed 's/ /, /g') ] } } ]
YAML
  done
}
# scr_pod <name> <role api|worker> [extra env as YAML flow entries, one per line] ; labels via SCR_LABELS (e.g. 'ta6-block-nats: "true"'); DB URL override via SCR_DBURL
scr_pod() {
  local name="$1" role="$2" extra="${3:-}" labels="${SCR_LABELS:-}" unconf=""
  [[ $role == worker ]] && unconf=", appArmorProfile: { type: Unconfined }"
  local dburl='valueFrom: { secretKeyRef: { name: ts-analysis-db, key: uri } }'; [[ -n "${SCR_DBURL:-}" ]] && dburl="value: \"$SCR_DBURL\""
  KI delete pod "$name" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $name, labels: { app.kubernetes.io/name: ta6-scratch, ta6-role: $role${labels:+, $labels} } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 10
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $(img_of)
      args: ["$role"]
      env:
        - { name: TA_DB_URL, $dburl }
        - { name: TA_DB_SCHEMA, value: $SCR_SCHEMA }
        - { name: TA_ID_BASE, value: "$SCR_BASE" }
        - { name: TA_MEDIA_ROOTS, value: '["/var/lib/streamscope/captures","/var/lib/streamscope/uploads"]' }
        - { name: TA_REAP_S, value: "2" }
        - { name: TA_HEARTBEAT_S, value: "2" }
        - { name: POD_NAME, value: $name }
$(echo "$extra" | sed 's/^/        /')
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true$unconf }
      resources: { requests: { cpu: 50m, memory: 128Mi }, limits: { memory: 2Gi } }
      volumeMounts: [ { name: media, mountPath: /var/lib/streamscope, readOnly: true }, { name: tmp, mountPath: /tmp } ]
  volumes: [ { name: media, persistentVolumeClaim: { claimName: legacy-core-data, readOnly: true } }, { name: tmp, emptyDir: { sizeLimit: 512Mi } } ]
YAML
}
scr_migrate() { # create the scratch schema and tables (one-shot pod)
  KI delete pod ta6-migrate --ignore-not-found --wait=true >/dev/null 2>&1
  SCR_LABELS="" scr_pod ta6-migrate migrate ""
  local i ph; for ((i=0; i<60; i++)); do ph=$(KI get pod ta6-migrate -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 1; done
  KI logs ta6-migrate 2>/dev/null | tail -1 | cut -c1-200; KI delete pod ta6-migrate --ignore-not-found --wait=false >/dev/null 2>&1
  [[ "$ph" == Succeeded ]]
}
scr_sql() { DB_SCHEMA=$SCR_SCHEMA db_sql "$@"; }
scr_api_up() { # <name> <local-port> [extra env] : pod + port-forward, waits until /healthz answers
  scr_pod "$1" api "${3:-}"; local i; for ((i=0; i<60; i++)); do [[ "$(KI get pod "$1" -o jsonpath='{.status.phase}' 2>/dev/null)" == Running ]] && break; sleep 1; done
  pf_run "$2" "pod/$1" 8080 /healthz; pf_wait "http://127.0.0.1:$2/healthz"
}
scr_down() { local n; for n in "$@"; do KI delete pod "$n" --ignore-not-found --wait=false >/dev/null 2>&1; done; }
scr_cleanup() { # drop the scratch pods, policies and schema
  KI get pods -l app.kubernetes.io/name=ta6-scratch -o name 2>/dev/null | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
  KI delete networkpolicy -l app.kubernetes.io/name=ta6-scratch --ignore-not-found >/dev/null 2>&1
  KI delete pod ta6-npcheck --ignore-not-found --wait=false >/dev/null 2>&1; KI delete networkpolicy ta6-block-data --ignore-not-found >/dev/null 2>&1
  [[ "$(DB_SCHEMA=public db_sql "SELECT count(*) FROM information_schema.schemata WHERE schema_name='$SCR_SCHEMA'" 2>/dev/null)" == 1 ]] && DB_SCHEMA=public db_sql "DROP SCHEMA $SCR_SCHEMA CASCADE" >/dev/null 2>&1
  return 0
}
