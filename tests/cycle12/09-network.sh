#!/usr/bin/env bash
# Gate N (design 11.2): N1 a second multicast pod for the same group as an existing probe schedules (hostNetwork, no hostPort conflict) and both receive; N2 PROBE_BIND_GROUP_ADDRESS=true
# on a scratch pod of the same group: same counters as the real probe over WINDOW seconds, and the group address is bound (/proc/net/udp shows <group>:<port>);
# N3 the `cni` RIST probe connects (no hostNetwork fallback needed). Scratch pods use their own source ids (c12-n1-la, c12-n2-la): nothing collides with the shadow data of `la`.
# Usage: 09-network.sh start | eval [window_s] | stop
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
case "${1:-start}" in
start)
  LA=ls-la-b737ca7ee5
  "$PY" "$CDIR/scratch_pod.py" c12-n1-la c12-n1-la --like $LA --apply
  "$PY" "$CDIR/scratch_pod.py" c12-n2-la c12-n2-la --like $LA --env PROBE_BIND_GROUP_ADDRESS=true --apply
  for p in c12-n1-la c12-n2-la; do KI wait --for=condition=Ready pod/probe-$p --timeout=90s >/dev/null && ok "N1: scratch pod probe-$p scheduled and Running next to the real la probe (hostNetwork, same group:port)" || bad "probe-$p not Ready"; done
  date +%s > "$LOCAL/n-start-epoch"
  for p in c12-n1-la c12-n2-la; do for i in $(seq 1 30); do l=$(drv d_kv.py SOURCE_STATE_SHADOW $p | grep "^KV $p"); [[ "$l" == *" running "* ]] && break; sleep 2; done; echo "  $l"; [[ "$l" == *" running "* ]] && ok "$p receiving" || bad "$p not running"; done
  ;;
eval)
  W="${2:-300}"
  KI exec probe-c12-n2-la -- sh -c 'grep -i "090122E9:C350" /proc/net/udp | head -2; echo ---; grep -c ":C350" /proc/net/udp' | sed 's/^/  /'
  KI exec probe-c12-n2-la -- sh -c 'grep -qi "090122E9:C350" /proc/net/udp' && ok "N2: /proc/net/udp shows the group bound (233.34.1.9:50000) while the other sockets bind the wildcard" || bad "N2: group address not bound"
  KI exec probe-ls-la-b737ca7ee5 -- sh -c 'grep -qi "00000000:C350" /proc/net/udp' && ok "default probes still bind the wildcard address (0.0.0.0:50000)" || bad "wildcard sockets missing"
  echo "  N1: default scratch probe vs real la probe, last ${W}s"; drv_checks d_n.py la c12-n1-la "$W" exact
  echo "  N2: bound-group scratch probe vs real la probe, last ${W}s"; drv_checks d_n.py la c12-n2-la "$W" exact
  ;;
stop)
  for p in c12-n1-la c12-n2-la; do "$PY" "$CDIR/scratch_pod.py" $p x --delete; done ;;
esac
finish
