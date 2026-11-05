#!/usr/bin/env bash
# Gate RS (design 9.4, 11.2): 1 kill -9 of the receiver child; 2 kill -9 of the supervisor (container restart by the kubelet); 3 memory OOM (scratch pod, 150 MiB limit, big ring);
# 4 pod force-deleted + fixture re-apply (pod replaced); 5 graceful delete (no alarm). Each of 1-4: receiving again within 20 s AND RECEIVER_RESTART within 20 s.
# Usage: 07-restart-gates.sh synth|real   (synth = c12-synth-srt; real = the la multicast probe, ONLY outside the shadow window; ends with a fresh fixture pod)
source "$(dirname "$0")/common.sh"
MODE="${1:-synth}"; GAP="${GAP:-620}"
tools_up || { bad tools; finish; exit 1; }
if [[ "$MODE" == synth ]]; then SID=c12-synth-srt; CR=$(synth_cr); else SID=la; CR=ls-la-b737ca7ee5; fi
POD="probe-$CR"; IMG="$(probe_image)"; FXARGS=""
if [[ "$MODE" == real ]]; then   # same pod sizing as the bring-up: measured legacy bitrate
  KI port-forward svc/legacy-core 18081:80 >/dev/null 2>&1 & PFPID=$!; trap 'kill $PFPID 2>/dev/null' EXIT; sleep 3; FXARGS="--bitrate-from-legacy http://127.0.0.1:18081"
fi
pid_of() { KI exec -i "$POD" -- sh -s "$1" <<'EOS'
for d in /proc/[0-9]*; do [ "${d#/proc/}" = "$$" ] && continue; tr '\0' ' ' < $d/cmdline 2>/dev/null | grep -q -- "$1" && { echo ${d#/proc/}; break; }; done
EOS
}
mon() { bg_start "rs${MODE}$1" "d_rs.py $CR $SID ${2:-50}"; sleep 3; }
res() { local n="$1" t0="$2" exp="$3" out; sleep "${4:-35}"; out=$(bg_out "rs${MODE}$n"); echo "$out" | python3 "$CDIR/rs_analyze.py" "$t0" "$exp"; }
case_kill() {  # case_kill <n> <pattern> <desc>
  local n="$1" pat="$2" p t0; p=$(pid_of "$pat"); [[ -n "$p" ]] || { bad "case $n: pid of '$pat' not found"; return; }
  mon "$n"; t0=$(KI exec "$POD" -- sh -c "date +%s.%N; kill -9 $p" | head -1)
  echo "  case $n: $3 (pid $p) at $t0"; res "$n" "$t0" 1 && ok "RS case $n: $3: receiving again <= 20 s and RECEIVER_RESTART <= 20 s" || bad "RS case $n: $3"
}
echo "[$(date -u +%T)] RS on $SID ($POD)"
before=$(KI get pod "$POD" -o jsonpath='{.status.containerStatuses[0].restartCount}')
case_kill 1 "spawn_main" "kill -9 of the receiver child"
echo "  waiting ${GAP}s (kubelet back-off window)"; sleep "$GAP"
case_kill 2 "^python -m probe_worker run" "kill -9 of the supervisor (container restart)"
rc=$(KI get pod "$POD" -o jsonpath='{.status.containerStatuses[0].restartCount}'); [[ "$rc" == $((before+1)) ]] && ok "container restartCount $before -> $rc (kubelet restarted once)" || bad "restartCount $before -> $rc"
# case 3 (memory OOM) lives in 07c-oom.sh and the ungraceful case 4 (pod replaced) in 07b-pod-replaced.sh: they need a scratch pod / a race-free kill
# case 4 as literally written in the test plan ("pod delete + fixture re-apply"): the kubelet still sends SIGTERM (even with --force --grace-period=0), the probe writes the final `stopped`
# value and raises NOTHING. This case is therefore EXPECTED to report FAIL here (finding F-T1); 07b-pod-replaced.sh covers the ungraceful pod loss that does raise "(pod replaced)".
mon 4 60; t0=$(python3 -c "import time;print(time.time())")
KI delete pod "$POD" --grace-period=0 --force --wait=false >/dev/null 2>&1
fixture apply $FXARGS --image "$IMG" --only "$CR" --allow-disk-ring | sed 's/^/  /'
echo "  case 4: pod force-deleted and re-applied at $t0"; res 4 "$t0" 1 40 && ok "RS case 4: pod replaced: receiving again <= 20 s and RECEIVER_RESTART <= 20 s" || bad "RS case 4: pod replaced"
# case 5: graceful delete + re-apply (no alarm expected)
sleep 20; mon 5 60; t0=$(python3 -c "import time;print(time.time())")
KI delete pod "$POD" --wait=true >/dev/null 2>&1; fixture apply $FXARGS --image "$IMG" --only "$CR" --allow-disk-ring | sed 's/^/  /'
echo "  case 5: graceful delete at $t0"; res 5 "$t0" 0 40 && ok "RS case 5: graceful delete: no RECEIVER_RESTART, receiving again <= 20 s" || bad "RS case 5: graceful delete raised an alarm or did not recover"
bg_out rs${MODE}5 | grep '"status": "stopped"' | head -1 | sed 's/^/  final KV value seen: /'
finish
