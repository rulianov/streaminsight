#!/usr/bin/env bash
# Stage M (G4): multicast socket-lookup cost on the dummy interface. Needs A1 + A2. Step 0 (60 s proof) decides whether anything else runs.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A2
node_sh "test -d /sys/class/net/si-bench0 && ! test -e /sys/class/net/si-bench0/device" || { bad "si-bench0 missing or hardware-backed: run 03-node-prep.sh"; finish; exit 1; }
echo "== step 0: one sender, one probe, 60 s; bond0 and every physical NIC TX must not grow beyond the baseline"
tx() { node_sh "for d in \$(ls /sys/class/net); do [ -e /sys/class/net/\$d/device ] && echo \$d \$(cat /sys/class/net/\$d/statistics/tx_packets); done"; }
BEFORE="$(tx)"; sleep 60; MID="$(tx)"; sleep 60
helm --kubeconfig="$KUBECONFIG_PATH" upgrade "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set mcast.enabled=true --set mcast.groups=1-1 >/dev/null
sleep 5; B2="$(tx)"; sleep 60; A2="$(tx)"
ONLY_DUMMY="$(node_sh "cat /proc/net/igmp" | python3 -c "
import re, sys
dev, devs = None, set()
for line in sys.stdin:
    m = re.match(r'^\d+\s+(\S+)', line)
    if m:
        dev = m.group(1).rstrip(':')
    elif re.match(r'^\s+[0-9A-Fa-f]{2}0EFFEF\b', line):          # 239.255.14.x in the kernel's little-endian hex
        devs.add(dev)
print('true' if devs == {'si-bench0'} else 'false')
")"
BASEDELTA="$(python3 - "$BEFORE" "$MID" "$B2" "$A2" <<'PY'
import sys
def parse(t): return {l.split()[0]: int(l.split()[1]) for l in t.splitlines() if l.strip()}
b, m, b2, a2 = (parse(x) for x in sys.argv[1:5])
base = sum(m[k] - b[k] for k in b); run = sum(a2[k] - b2[k] for k in b2)
print(round(100.0 * (run - base) / base, 3) if base else 0.0)
PY
)"
jq -n --argjson only "$ONLY_DUMMY" --argjson d "${BASEDELTA:-0}" '{step0:{igmp_only_on_dummy:$only, phys_tx_delta_pct:$d, probe_running:false}}' > "$LOCAL/g4.json"
echo "NOTE: probe_running and the 7 runs (50/100/min(235,H) sockets, INADDR_ANY then group bind, 100 distinct ports) are filled in by the tester from the collector figures: tests/cycle14/figures.py G4"
python3 "$CDIR/figures.py" G4 "$LOCAL/c14.jsonl" --merge "$LOCAL/g4.json" > "$LOCAL/g4-final.json" 2>/dev/null && gate G4 "$LOCAL/g4-final.json" || gate G4 "$LOCAL/g4.json"
finish
