#!/usr/bin/env bash
# G13: placement. A multicast CR whose interface no node carries -> Unschedulable with a reason (ConfigValid=False NoMulticastNode + the scheduler message in status.reason).
# Two listener CRs never share node:port (needs at least one node labelled streaminsight.io/listener=true: a platform change made by the main session; the gate SKIPs part 2 otherwise).
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
mkcr c13-g13m c13-g13m "udp://239.255.13.13:5000" interface=bond-none seconds=10
wait_for 90 "Unschedulable" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g13m -o jsonpath='{.status.phase}') == Unschedulable ]]" && ok "multicast CR without a node: Unschedulable" || bad "phase $(phase c13-g13m)"
echo "  reason: $(KI get livesource c13-g13m -o jsonpath='{.status.reason}')"
check "the reason names the scheduler's complaint or the missing label" bash -c "kubectl -n $ING_NS get livesource c13-g13m -o jsonpath='{.status.reason}' | grep -qiE 'node|affinity|selector|if-media'"
check "ConfigValid=False NoMulticastNode" bash -c "[[ \"\$(cond c13-g13m ConfigValid)\" == 'False NoMulticastNode' ]]"
check "si_sources_unschedulable >= 1" bash -c "awk -v v=\"$(metric 'si_sources_unschedulable')\" 'BEGIN{exit !(v>=1)}'"
if [[ -z "$(K get nodes -l streaminsight.io/listener=true -o name)" ]]; then echo "SKIP part 2: no node labelled streaminsight.io/listener=true"; finish; exit $?; fi
for i in 1 2 3 4 5; do mkcr "c13-g13l$i" "c13-g13l$i" "srt://:9000?mode=listener" mode=listener seconds=10; done
wait_for 120 "all listeners placed" bash -c "[[ \$(kubectl -n $ING_NS get livesource -l streaminsight.io/fixture=cycle13-scratch -o json | jq '[.items[]|select(.metadata.name|startswith(\"c13-g13l\"))|select(.status.listenAddress!=null)]|length') -eq 5 ]]" && ok "5 listener CRs have a listenAddress" || bad "listeners not placed"
addrs=$(KI get livesource -o json | jq -r '.items[]|select(.metadata.name|startswith("c13-g13l"))|.status.listenAddress' | sort)
echo "$addrs" | sed 's/^/  /'; check "all listenAddress values distinct (node:port unique)" test "$(echo "$addrs" | sort -u | wc -l | tr -d ' ')" -eq 5
check "each pod declares its port as a UDP containerPort (scheduler enforces uniqueness)" bash -c "kubectl -n $ING_NS get pods -l streaminsight.io/probe-class=listener-host -o json | jq -e '[.items[]|select(.metadata.name|test(\"c13-g13l\"))|.spec.containers[0].ports[0].protocol]|all(.==\"UDP\")'"
finish
