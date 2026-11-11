#!/usr/bin/env bash
# Stage M (G4): multicast socket-lookup cost on the dummy interface si-bench0. Needs A1 + A2.
# Step 0 (60 s proof: one sender group, one probe) decides whether anything else runs. Steps 1-7 (design section 8): 50 / 100 / min(235, H) sockets on ONE port with INADDR_ANY then with
# the group bind (spec.bindGroupAddress), then 100 sockets on 100 distinct ports. Per run: the sender (c14-mcast-tx, groups 1-N) starts first; 2 min later its own softirq baseline;
# then the CRs and the hostNetwork probe pods (tests/cycle14/mrun.py: the cycle 12 fixture renderer over the BENCH pod template, pinned to the node by hostname); 2 min settle + 10 min
# hold; then pods and CRs are deleted. The bench operator is scaled to 0 for the whole stage (its multicast check wants the label `if-media=si-bench0`, which the real node does not have:
# the production label says bond0 and is never touched). No loop here is a safety loop: the in-cluster guard and reaper run throughout, and every wait below re-reads the guard state.
#   C14_TAG_PROBE  tag of the probe-worker -bench image (ECR_REGISTRY/streaminsight/probe-worker:<tag>)
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve_all A1 A2
: "${C14_TAG_PROBE:?tag of the probe-worker -bench image}"
need_yaml
[ -n "$ECR_REGISTRY" ] || { echo "set C14_ECR_REGISTRY" >&2; exit 2; }
[ -f "$LOCAL/g0.json" ] || { echo "run 00-g0-preconditions.sh first" >&2; exit 2; }
[ "$(guard_state)" = run ] || { echo "guard state is '$(guard_state)': not starting" >&2; exit 2; }
node_sh "test -d /sys/class/net/si-bench0 && ! test -e /sys/class/net/si-bench0/device" || { bad "si-bench0 missing or hardware-backed: run 03-node-prep.sh"; finish; exit 1; }
IMG="$ECR_REGISTRY/streaminsight/probe-worker:$C14_TAG_PROBE"
H="$(g0 .H)"; MR="python3 $CDIR/mrun.py"
guard_ok() { [ "$(guard_state)" = run ]; }
tx_set() {      # tx_set <groups> <distinct-ports true|false>: the sender Deployment for this run, the operator stays at 0
  helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set operator.replicas=0 --set mcast.enabled=true --set "mcast.groups=$1" --set "mcast.distinctPorts=$2" >/dev/null || return 1
  KB rollout restart deploy/c14-mcast-tx >/dev/null 2>&1
  wait_for 120 "sender ready" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get deploy c14-mcast-tx -o json | jq -e '.status.readyReplicas==1 and .status.unavailableReplicas==null' >/dev/null"
}
tx_off() { helm --kubeconfig="$KUBECONFIG_PATH" upgrade --force-conflicts "$RELEASE" "$ROOT/deploy/si-loadgen" -n "$NSB" --reuse-values --set operator.replicas=0 --set mcast.enabled=false >/dev/null; }
run_objects() { # run_objects <n>: CRs, then pods rendered with the created CRs' uids; waits for all pods Running
  local n="$1" want="$2"
  $MR crs --run "$n" --h "$H" | KB apply -f - >/dev/null || return 1
  KB get livesources -l "streaminsight.io/m-run=$n" -o json > "$LOCAL/m$n-crs.json" || return 1
  $MR pods --run "$n" --h "$H" --image "$IMG" --node "$NODE" --crs "$LOCAL/m$n-crs.json" | KB apply -f - >/dev/null || return 1
  wait_for 600 "all $want probe pods Running" bash -c "kubectl --kubeconfig='$KUBECONFIG_PATH' -n $NSB get pods -l streaminsight.io/m-run=$n -o json | jq -e '[.items[]|select(.status.phase==\"Running\")]|length==$want' >/dev/null"
}
run_clear() {   # run_clear <n>: pods first (no replacement can start), then the CRs
  KB delete pods -l "streaminsight.io/bench=c14,streaminsight.io/m-run=$1" --grace-period=5 --wait=true >/dev/null 2>&1
  KB delete livesources -l "streaminsight.io/bench=c14,streaminsight.io/m-run=$1" --wait=true >/dev/null 2>&1
}
hold() {        # hold <seconds>: a bounded wait in 30 s slices that stops early (rc 1) when the guard leaves `run`
  local t="$1" i; for ((i=0; i<t; i+=30)); do guard_ok || return 1; sleep 30; done
}
tx() { node_sh "for d in \$(ls /sys/class/net); do [ -e /sys/class/net/\$d/device ] && echo \$d \$(cat /sys/class/net/\$d/statistics/tx_packets); done"; }

echo "== step 0: one sender group, one probe, 60 s; bond0 and every physical NIC TX must not grow beyond the baseline"
tx_set 1-1 false || { bad "sender for step 0"; finish; exit 1; }
BEFORE="$(tx)"; sleep 60; MID="$(tx)"; sleep 60                      # 60 s of baseline TX growth (the sender is already on si-bench0)
run_objects 0 1 || { bad "step 0 probe did not start"; run_clear 0; tx_off; finish; exit 1; }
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
sleep 20; fetch_results
if python3 "$CDIR/figures.py" PROBE_RUNNING "$LOCAL/c14.jsonl" --source-prefix c14-m0- --mbps 5; then PROBE=true; else PROBE=false; fi
jq -n --argjson only "$ONLY_DUMMY" --argjson d "${BASEDELTA:-0}" --argjson p "$PROBE" '{step0:{igmp_only_on_dummy:$only, phys_tx_delta_pct:$d, probe_running:$p}}' > "$LOCAL/g4.json"
run_clear 0
if [ "$(jq '.step0|(.igmp_only_on_dummy==true) and (.phys_tx_delta_pct|fabs)<=1 and (.probe_running==true)' "$LOCAL/g4.json")" != true ]; then
  bad "G4 step 0 failed: ABORT. Remove si-bench0 (99-cleanup.sh --level 3, main session). The seven runs are void."
  tx_off; gate G4 "$LOCAL/g4.json"; finish; exit 1
fi
ok "G4 step 0 passed (bench groups only on si-bench0, physical TX within 1 %, probe running at the right bitrate)"

echo "== steps 1-7"
RUNS="$($MR plan --h "$H")"; echo "$RUNS" | jq -c '.[]'
echo '{"runs":[]}' > "$LOCAL/m-runs.json"
for n in $(echo "$RUNS" | jq -r '.[].run'); do
  R="$(echo "$RUNS" | jq -c ".[]|select(.run==$n)")"; SOCK="$(jq -r .sockets <<<"$R")"; GR="$(jq -r .groups <<<"$R")"; DIST="$(jq -r .distinct_ports <<<"$R")"
  guard_ok || { bad "guard left run before run $n: stopping"; break; }
  echo "-- run $n: $(jq -r .name <<<"$R") ($SOCK sockets)"
  tx_set "$GR" "$DIST" || { bad "sender for run $n"; break; }
  BL0="$(date +%s)"; hold 120 || { bad "guard stopped run $n (baseline)"; run_clear "$n"; break; }; BL1="$(date +%s)"
  run_objects "$n" "$SOCK" || { bad "run $n: probes did not all start"; run_clear "$n"; break; }
  S="$(date +%s)"; hold 720 || { bad "guard stopped run $n"; run_clear "$n"; break; }; E="$(date +%s)"
  jq --argjson r "$R" --argjson s "$S" --argjson e "$E" --argjson b0 "$BL0" --argjson b1 "$BL1" '.runs += [$r + {start:$s, end:$e, baseline:[$b0,$b1]}]' "$LOCAL/m-runs.json" > "$LOCAL/m-runs.tmp" && mv "$LOCAL/m-runs.tmp" "$LOCAL/m-runs.json"
  run_clear "$n"
done
tx_off
fetch_results
python3 "$CDIR/figures.py" G4 "$LOCAL/c14.jsonl" --merge "$LOCAL/g4.json" --runs "$LOCAL/m-runs.json" > "$LOCAL/g4-final.json" && gate G4 "$LOCAL/g4-final.json" || bad "no G4 figures"
finish
