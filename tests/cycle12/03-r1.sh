#!/usr/bin/env bash
# R1 bring-up and socket evidence (design 11.2): 13 pods Running with 0 restarts; KV status running; kernel timestamps and 256 MiB receive buffer on the multicast probes;
# RIST probe receiving; CapEff 0 in every process of every probe; no AppArmor DENIED for python/ffmpeg/srt-live-transmit/ristreceiver; supervisor RSS (feeds R2).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
SINCE="${SINCE:-$(sed "s/T/ /; s/Z/ UTC/" "$LOCAL/bringup-start" 2>/dev/null || date -u -v-2H "+%F %T UTC")}"
pods=$(KI get pods -l streaminsight.io/fixture=cycle12 -o json | jq '.items|=map(select(.metadata.name|test("c12-synth")|not))')   # the 13 shadow probes (the synthetic probe is excluded)
n=$(echo "$pods" | jq '.items|length'); run=$(echo "$pods" | jq '[.items[]|select(.status.phase=="Running")]|length'); rs=$(echo "$pods" | jq '[.items[].status.containerStatuses[0].restartCount]|add')
[[ "$n" == 13 && "$run" == 13 ]] && ok "13 probe pods, 13 Running" || bad "pods $n, running $run"
[[ "$rs" == 0 ]] && ok "0 restarts across the 13 probe containers" || bad "restarts total $rs"
echo "$pods" | jq -r '.items[]|select(.status.containerStatuses[0].restartCount>0)|.metadata.name' | sed 's/^/  restarted: /'
echo "$pods" | jq -r '.items[]|"  \(.metadata.name) \(.metadata.labels["streaminsight.io/probe-class"]) node=\(.spec.nodeName) cpu=\(.spec.containers[0].resources.requests.cpu) mem=\(.spec.containers[0].resources.requests.memory)"'
kv=$(drv d_kv.py SOURCE_STATE_SHADOW)
echo "$kv" | sed 's/^/  /'
kv=$(echo "$kv" | grep '^KV ls-' | grep -v 'ls-c12-synth'); [[ "$(echo "$kv" | grep -c ' running ')" == 13 ]] && ok "KV status running for all 13 keys" || bad "KV running count $(echo "$kv" | grep -c ' running ')"
for cr in $CR_MULTICAST; do l=$(echo "$kv" | grep "^KV $cr "); [[ "$(echo "$l" | awk '{print $6}')" == kernel ]] && ok "$cr timestamp_source=kernel" || bad "$cr timestamp_source: $l"; [[ "$(echo "$l" | awk '{print $7}')" == 268435456 ]] && ok "$cr rcvbuf_bytes=268435456" || bad "$cr rcvbuf: $l"; done
l=$(echo "$kv" | grep "^KV ls-rist-test"); [[ "$(echo "$l" | awk '{print $4}')" -gt 1000000 ]] && ok "RIST probe receiving ($(echo "$l" | awk '{print $4}') b/s)" || bad "RIST probe not receiving: $l"
caps_bad=0; maxsup=0
for p in $(echo "$pods" | jq -r '.items[].metadata.name'); do
  out=$(KI exec "$p" -- sh -c 'for d in /proc/[0-9]*; do printf "%s|%s|%s|%s\n" "${d#/proc/}" "$(tr "\0" " " < $d/cmdline | cut -c1-30)" "$(grep CapEff $d/status | cut -f2)" "$(grep VmRSS $d/status | tr -s "\t " " " | cut -d" " -f2)"; done' 2>/dev/null)
  echo "$out" | awk -F'|' '$3!="0000000000000000" && $3!=""{bad=1} END{exit bad}' || { caps_bad=$((caps_bad+1)); echo "  CapEff != 0 in $p"; }
  sup=$(echo "$out" | awk -F'|' '/probe_worker run/{print $4}'); rt=$(echo "$out" | awk -F'|' '/multipr/{print $4}' | head -1); echo "  $p supervisor_rss_kb=$sup resource_tracker_rss_kb=$rt"
done
[[ $caps_bad == 0 ]] && ok "CapEff 0000000000000000 in every process of every probe pod" || bad "$caps_bad pods with non-zero CapEff"
den=$(ssh -o BatchMode=yes "$NODE_SSH" "journalctl -k --since '$SINCE' 2>/dev/null | grep 'apparmor=\"DENIED\"' | grep -E 'comm=\"(python|python3|ffmpeg|srt-live-transmit|ristreceiver|tini|sh)\"' | wc -l" 2>&1)
[[ "$den" == 0 ]] && ok "no AppArmor DENIED for python/ffmpeg/srt-live-transmit/ristreceiver since $SINCE" || bad "AppArmor denials since $SINCE: $den"
finish
