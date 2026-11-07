source /Users/rulianov/AppDevelopment/Claude/streaminsight/.claude/worktrees/main-merge/tests/cycle13/common.sh
mkcr c13-g13m c13-g13m "udp://239.255.13.13:5000" interface=bond-none seconds=10
wait_for 90 Unsch bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g13m -o jsonpath='{.status.phase}') == Unschedulable ]]"; echo phase $(phase c13-g13m)
sleep 20
KI get livesource c13-g13m -o json | jq -c '.status|{phase,reason,conditions}'
metrics_raw | grep -E 'si_sources_unschedulable|si_sources\{' 
echo ---deleting; rmcr c13-g13m; sleep 40; metrics_raw | grep -E 'si_sources_unschedulable'; echo end
