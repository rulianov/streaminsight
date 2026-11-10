#!/usr/bin/env bash
# G11 leader: SIGTERM of the leader -> lease released <= 2 s, standby ticking <= 5 s; kill -9 -> takeover <= 20 s; during both, a HIGH_CPU condition in progress is not re-fired,
# a counter burst is reported once and no outbox id is published twice. (A library replacing the SIGTERM handler is detected and repaired: unit test tests/test_misc.py::Signals.)
# Scratch release only. Env: RUNS (default 3).
source "$(dirname "$0")/common.sh"
echo "== G11"
RUNS="${RUNS:-3}"
SUBJ="si.v1.health.c15.shadow.event"
wait_for 60 "a leader" test -n "$(leader)"
# Round 3 rigor: a capture must be ONE valid, non-empty JSON array (a parse error is a FAIL, never an empty count), counts are per (node, code), duplicates are looked for in BOTH the
# JetStream Nats-Msg-Id and the envelope id, and the resolved event (HIGH_CPU_OK) must also appear exactly once (a re-fire after failover would add a second HIGH_CPU or HIGH_CPU_OK).
capvalid() { jq -e 'type=="array" and length>0' "$1" >/dev/null 2>&1; }
ncode() { jq --arg n "$2" --arg c "$3" '[.[]|select(.env.data.node==$n and .env.data.code==$c)]|length' "$1" 2>/dev/null; }      # prints nothing on a parse error
dups() { jq '([.[].msg_id]|length - (unique|length)) + ([.[].env.id]|length - (unique|length)) + ([.[]|select(.msg_id==null)]|length)' "$1" 2>/dev/null; }   # duplicates + missing ids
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
  check "run $run: capture is one valid non-empty JSON array ($(jq length "$f" 2>/dev/null) events)" capvalid "$f"
  C="$(ncode "$f" "$node" HIGH_CPU)"; check "run $run: HIGH_CPU for $node raised exactly once across the failover (no re-fire; got '${C}')" test "$C" = 1
  C="$(ncode "$f" "$node" HIGH_CPU_OK)"; check "run $run: HIGH_CPU_OK for $node exactly once (got '${C}')" test "$C" = 1
  D="$(dups "$f")"; check "run $run: no outbox id (Nats-Msg-Id or envelope id) published twice, none missing (got '${D}')" test "$D" = 0
  wait_for 60 "2 ready pods" bash -c "[[ \$(kubectl -n $SCR get deploy $REL -o jsonpath='{.status.readyReplicas}') == 2 ]]"
done
echo "== counter burst across a failover is reported once"
f="$LOCAL/g11-burst.json"; listen_bg "$f" 60 "$SUBJ"; sleep 3
drv_bg play scenario=udp node=c15-burst n=12 interval=2 >/dev/null 2>&1 &
sleep 6; kill_pod "$(leader)"; wait; sleep 5
check "burst capture is one valid non-empty JSON array" capvalid "$f"
C="$(ncode "$f" c15-burst KERNEL_UDP_DROPS)"; check "the UDP burst gave exactly one KERNEL_UDP_DROPS for c15-burst (got '${C}')" test "$C" = 1
check "burst: the reported count equals the injected drops (message 'dropped 500')" bash -c "jq -e '[.[]|select(.env.data.node==\"c15-burst\" and .env.data.code==\"KERNEL_UDP_DROPS\")|.env.data.message|test(\"dropped 500 UDP\")]|all' '$f'"
D="$(dups "$f")"; check "burst: no outbox id published twice (got '${D}')" test "$D" = 0
finish
