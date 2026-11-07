#!/usr/bin/env bash
# G16 Legacy impact: the bridge's read transaction max < 0.5 s; legacy /api/health p95 unchanged between "bridge up" and "bridge down" (our own Deployment is scaled to 0 for 3 minutes and back; this is the
# only operation on a real object and it touches no legacy object); no lock errors in legacy-core's log.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
txt=$(drvr d_tool.py http http://legacy-bridge-metrics.streaminsight-ingest.svc.cluster.local/metrics); mx=$(grep '^bridge_read_txn_seconds_max' <<<"$txt" | awk '{print $2}')
echo "  bridge_read_txn_seconds_max $mx"; python3 -c "import sys; sys.exit(0 if float('${mx:-9}') < 0.5 else 1)" && ok "bridge read transaction max < 0.5 s" || bad "read txn max $mx"
meas() { drv d_load.py rps legacy-core.streaminsight-ingest.svc.cluster.local:80 /api/health 4 90 | tail -1; }
fault_begin legacy-impact
up=$(meas); echo "  bridge up:   $up"
KI scale deploy/legacy-bridge-metrics --replicas=0 >/dev/null; sleep 5
down=$(meas); echo "  bridge down: $down"
KI scale deploy/legacy-bridge-metrics --replicas=1 >/dev/null; KI rollout status deploy/legacy-bridge-metrics --timeout=120s >/dev/null
fault_end
p95() { python3 -c "import ast,sys; print(ast.literal_eval(sys.argv[1])['p95'])" "$1"; }   # d_load prints a Python dict ({200: 361}: integer keys are not JSON)
p_up=$(p95 "$up"); p_dn=$(p95 "$down")
python3 -c "import sys; u,d=float('$p_up'),float('$p_dn'); sys.exit(0 if u <= max(d*1.5, d+0.05) else 1)" && ok "legacy /api/health p95 with the bridge up ($p_up s) is not worse than with it down ($p_dn s)" || bad "p95 up $p_up vs down $p_dn"
errs=$(KI logs deploy/legacy-core --since=30m 2>/dev/null | grep -ci 'database is locked\|SQLITE_BUSY'); [[ "${errs:-0}" == 0 ]] && ok "no 'database is locked' errors in legacy-core's log (30 min)" || bad "$errs lock errors"
wait_lag 120 && ok "bridge caught up after being scaled back" || bad "bridge did not catch up"
finish
