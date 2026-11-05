#!/usr/bin/env bash
# RS case 4, ungraceful variant (design 9.4 row 3: "pod replaced"): a graceful delete (kubectl delete, even --grace-period=0 --force, the kubelet still sends SIGTERM first) makes the probe write the
# final `stopped` KV value and raise nothing (that is case 5). To have a pod disappear WITHOUT a graceful stop (node loss, kubelet kill), the supervisor is SIGKILLed and the pod is force-deleted at once;
# the fixture then re-applies it. The new pod finds the previous KV value (other pod_uid, status not stopped, younger than the KV ttl) and must raise RECEIVER_RESTART "(pod replaced)" within 20 s.
# Usage: 07b-pod-replaced.sh synth|real   (real only outside the shadow window; ends with a fresh fixture pod)
source "$(dirname "$0")/common.sh"
MODE="${1:-synth}"; tools_up || { bad tools; finish; exit 1; }
if [[ "$MODE" == synth ]]; then SID=c12-synth-srt; CR=$(synth_cr); FX=""; else SID=la; CR=ls-la-b737ca7ee5; KI port-forward svc/legacy-core 18082:80 >/dev/null 2>&1 & PFPID=$!; trap 'kill $PFPID 2>/dev/null' EXIT; sleep 3; FX="--bitrate-from-legacy http://127.0.0.1:18082"; fi
POD="probe-$CR"; IMG=$(probe_image)
SUP=$(KI exec -i "$POD" -- sh -s <<'EOS'
for d in /proc/[0-9]*; do [ "${d#/proc/}" = "$$" ] && continue; tr '\0' ' ' < $d/cmdline 2>/dev/null | grep -q -- "^python -m probe_worker run" && { echo ${d#/proc/}; break; }; done
EOS
)
bg_start "rsb$MODE" "d_rs.py $CR $SID 60"; sleep 3
t0=$(KI exec "$POD" -- sh -c "date +%s.%N; kill -9 $SUP" | head -1)
KI delete pod "$POD" --grace-period=0 --force --wait=false >/dev/null 2>&1
fixture apply $FX --image "$IMG" --only "$CR" --allow-disk-ring | sed 's/^/  /'
sleep 40; out=$(bg_out "rsb$MODE"); echo "  kill -9 of the supervisor and force delete at $t0"
echo "$out" | python3 "$CDIR/rs_analyze.py" "$t0" 1 && ok "RS case 4 (ungraceful): receiving again <= 20 s and RECEIVER_RESTART <= 20 s" || bad "RS case 4 (ungraceful)"
if echo "$out" | grep -q "pod replaced"; then ok "alarm text carries '(pod replaced)' (the force delete beat the kubelet restart)"; else echo "  INFO: the alarm came from the old pod's container restart (the kubelet restarted the killed container before the force delete landed); the (pod replaced) path was not hit in this run"; fi
finish
