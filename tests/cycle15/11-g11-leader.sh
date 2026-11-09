#!/usr/bin/env bash
# G11 leader: SIGTERM of the leader -> lease released <= 2 s, standby ticking <= 5 s; kill -9 -> takeover <= 20 s; during both, a HIGH_CPU condition in progress is not re-fired,
# a counter burst is reported once and no outbox id is published twice. (A library replacing the SIGTERM handler is detected and repaired: unit test tests/test_misc.py::Signals.)
# Scratch release only. Env: RUNS (default 3).
source "$(dirname "$0")/common.sh"
echo "== G11"
RUNS="${RUNS:-3}"
SUBJ="si.v1.health.c15.shadow.event"
wait_for 60 "a leader" test -n "$(leader)"
for run in $(seq 1 "$RUNS"); do
  mode=$([[ $((run % 2)) == 1 ]] && echo term || echo kill)
  node="c15-lead-$run"; f="$LOCAL/g11-$run.json"
  listen_bg "$f" 100 "$SUBJ"; sleep 3
  ( drv_bg play scenario=hicpu "node=$node" n=14 interval=2 >/dev/null 2>&1 ) &            # HIGH_CPU in progress at the failover
  sleep 8
  L="$(leader)"; E0="$(epoch)"; t0=$(date +%s)
  if [[ $mode == term ]]; then KC delete pod "$L" --wait=false >/dev/null 2>&1; else kill_pod "$L"; fi
  wait_for 40 "a new holder" bash -c "[[ \$(kubectl -n $SCR get lease $REL -o jsonpath='{.spec.holderIdentity}') != '$L' && -n \$(kubectl -n $SCR get lease $REL -o jsonpath='{.spec.holderIdentity}') ]]"
  took=$(( $(date +%s) - t0 )); echo "run $run ($mode): new holder after ${took}s (old $L, epoch $E0 -> $(epoch))"
  if [[ $mode == term ]]; then check "run $run SIGTERM: standby leads within 5 s (+1 s polling)" test "$took" -le 6; else check "run $run kill -9: takeover within 20 s (+2 s polling)" test "$took" -le 22; fi
  check "run $run: the epoch increased" bash -c "(( $(epoch) > ${E0:-0} ))"
  wait; sleep 5
  C="$(jq '[.[]|select(.env.data.code=="HIGH_CPU")]|length' "$f")"; check "run $run: HIGH_CPU raised exactly once across the failover (no re-fire)" test "$C" = 1
  D="$(jq '[.[].msg_id]|length - (unique|length)' "$f")"; check "run $run: no outbox id published twice" test "$D" = 0
  wait_for 60 "2 ready pods" bash -c "[[ \$(kubectl -n $SCR get deploy $REL -o jsonpath='{.status.readyReplicas}') == 2 ]]"
done
echo "== counter burst across a failover is reported once"
f="$LOCAL/g11-burst.json"; listen_bg "$f" 60 "$SUBJ"; sleep 3
drv_bg play scenario=udp node=c15-burst n=12 interval=2 >/dev/null 2>&1 &
sleep 6; kill_pod "$(leader)"; wait; sleep 5
C="$(jq '[.[]|select(.env.data.code=="KERNEL_UDP_DROPS")]|length' "$f")"; check "the UDP burst gave exactly one KERNEL_UDP_DROPS" test "$C" = 1
finish
