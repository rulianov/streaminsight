#!/usr/bin/env bash
# G5 rules on synthetic samples (scratch release, its own bucket NODE_STATE_C15 and subject si.v1.health.c15.shadow.event): every rule fires exactly once with its recovery.
# NODE_STALE / RMEM_MAX_LOW use the real node name (the scratch bucket is separate; Ready and the multicast label come from the real Node object).
source "$(dirname "$0")/common.sh"
echo "== G5"
SUBJ="si.v1.health.c15.shadow.event"
scenario() {  # scenario <name> <node> <expected sorted codes> [n]
  local name="$1" node="$2" want="$3" n="${4:-12}" f="$LOCAL/g5-$1.json"
  listen_bg "$f" $((n + 12)) "$SUBJ"; sleep 3
  drv_bg play "scenario=$name" "node=$node" "n=$n" interval=0.7 >/dev/null 2>&1
  wait; local got; got="$(codes_in "$f")"
  if [[ "$got" == "$want" ]]; then ok "G5 $name: $want"; else bad "G5 $name: expected [$want] got [$got]"; fi
}
scenario hicpu c15-hicpu "HIGH_CPU HIGH_CPU_OK"
scenario himem c15-himem "HIGH_MEMORY HIGH_MEMORY_OK"
scenario swap c15-swap "SWAP_IN_USE SWAP_IN_USE_OK"
scenario disklow c15-disk "DISK_LOW DISK_LOW_OK"
scenario nicdown c15-nic "NIC_DOWN NIC_DOWN_OK"
scenario udp c15-udp "KERNEL_UDP_DROPS"
scenario oom c15-oom "OOM_KILL"
scenario reboot c15-reboot "HOST_REBOOT"
scenario decrease c15-dec ""
scenario rmemlow "$NODE" "RMEM_MAX_LOW"
echo "== NODE_STALE: a Ready node whose agent goes silent"
f="$LOCAL/g5-stale.json"; listen_bg "$f" 75 "$SUBJ"; sleep 3
drv_bg play scenario=idle "node=$NODE" n=3 interval=0.7 >/dev/null 2>&1; sleep 50; wait
if [[ "$(jq '[.[]|select(.env.data.code=="NODE_STALE")]|length' "$f")" == 1 ]]; then ok "G5 NODE_STALE exactly once"; else bad "G5 NODE_STALE: $(codes_in "$f")"; fi
echo "== the events carry node, origin and the legacy text; rows in the scratch database"
check "scratch events table has the HIGH_CPU row with node c15-hicpu" bash -c "kubectl -n $SCR exec si15-drv -- python -c \"import os,psycopg;c=psycopg.connect(os.environ['HS_DB_URL']);c.execute('set search_path to hs15scratch');assert c.execute(\\\"select count(*) from events where code='HIGH_CPU' and node='c15-hicpu' and message='host CPU at 95%'\\\").fetchone()[0]==1\""
finish
