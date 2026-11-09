#!/usr/bin/env bash
# G3 node-agent values vs the node itself (read-only ssh) and vs legacy-core's /api/health: counters equal at the same moment (+/- one sample of increase), CPU within 5 points,
# memory within 1 point, load within 0.1, NIC byte counters monotonic with an equal rate within 2 %.
source "$(dirname "$0")/common.sh"
echo "== G3"
netrx() { node_sh "awk '/bond0:/ {print \$2}' /proc/net/dev; date +%s.%N" | tr '\n' ' '; }          # "<rx_bytes> <node epoch seconds>" read in ONE call
snmp() { node_sh "awk '/^Udp:/ {n++} n==2 {print \$6; exit}' /proc/net/snmp"; }                         # RcvbufErrors (5th column after the label)
A="$(drv_json kv-get bucket=NODE_STATE key=$NODE)"; S1="$(snmp)"; NET1="$(netrx)"; sleep "${G3_WINDOW:-30}"
B="$(drv_json kv-get bucket=NODE_STATE key=$NODE)"; S2="$(snmp)"; NET2="$(netrx)"
RA="$(jq -r .value.kernel.udp.RcvbufErrors <<<"$A")"; RB="$(jq -r .value.kernel.udp.RcvbufErrors <<<"$B")"
echo "RcvbufErrors: node $S1 -> $S2, agent $RA -> $RB"
check "RcvbufErrors from the agent lies between the node's reads (+/- one sample)" bash -c "(( $RA >= $S1 - 0 && $RB <= $S2 + 0 && $RB >= $RA ))"
RM="$(node_sh cat /proc/sys/net/core/rmem_max)"; jqchk "rmem_max equals the node's ($RM)" "$B" ".value.net_core.rmem_max == $RM"
BT="$(node_sh "awk '/^btime/ {print \$2}' /proc/stat")"; jqchk "boot_time within 2 s of the node's btime ($BT)" "$B" "(.value.boot_time - $BT)|fabs < 2"
H="$(drv_json get url="http://legacy-core.$ING.svc/api/health?range=300")"
jqchk "CPU within 5 points of legacy-core's" "{\"a\": $(jq .value.cpu.percent <<<"$B"), \"l\": $(jq .body.cpu.percent <<<"$H")}" '(.a-.l)|fabs < 5'
jqchk "memory within 1 point of legacy-core's" "{\"a\": $(jq .value.memory.used_percent <<<"$B"), \"l\": $(jq .body.memory.used_percent <<<"$H")}" '(.a-.l)|fabs < 1'
jqchk "load1 within 0.1 of legacy-core's" "{\"a\": $(jq '.value.cpu.load[0]' <<<"$B"), \"l\": $(jq '.body.cpu.load[0]' <<<"$H")}" '(.a-.l)|fabs < 0.1'
NA="$(jq -r '.value.interfaces[]|select(.name=="bond0")|.rx_bytes' <<<"$A")"; NB="$(jq -r '.value.interfaces[]|select(.name=="bond0")|.rx_bytes' <<<"$B")"
check "bond0 rx_bytes is monotonic" test "$NB" -ge "$NA"
# D-7: the two windows are NOT aligned (the agent samples every 5 s, the node was read at its own moments): compare RATES, each over its own timestamps (agent: `at` of the two values).
TA="$(jq -r .value.at <<<"$A")"; TB="$(jq -r .value.at <<<"$B")"
check "bond0 rx rate (bytes/s) equals the node's within 2 % (agent ${NA}->${NB} over ${TA}->${TB}; node ${NET1} -> ${NET2})" bash -c "awk -v a=$NA -v b=$NB -v ta=$TA -v tb=$TB -v s1='$NET1' -v s2='$NET2' 'BEGIN{split(s1,x,\" \"); split(s2,y,\" \"); r1=(b-a)/(tb-ta); r2=(y[1]-x[1])/(y[2]-x[2]); d=(r1>r2?r1-r2:r2-r1); exit !(r2<=0 || d/r2 < 0.02 || d < 1000)}'"
jqchk "no veth/cni interface in the agent's NIC list (filter)" "$B" '[.value.interfaces[].name|select(test("^(veth|cni|flannel)"))]|length==0'
finish
