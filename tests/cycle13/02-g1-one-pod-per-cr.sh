#!/usr/bin/env bash
# G1: every enabled CR with `want` has exactly one pod (two only during make-before-break), a disabled CR none. 13 real CRs + 50 scratch.
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
gen_up g1 5 || bad "generator"
for i in $(seq 1 50); do mkcr "c13-g1-$i" "c13-g1-$i" "$(gen_url g1)" expected=5000000 seconds=10 enabled=$([[ $((i % 10)) -eq 0 ]] && echo false || echo true); done
sleep 30
bad_n=0
for cr in $(KI get livesource -o name | sed 's#.*/##'); do
  enabled=$(KI get livesource "$cr" -o jsonpath='{.spec.enabled}'); engine=$(KI get livesource "$cr" -o jsonpath='{.metadata.annotations.streaminsight\.io/engine}')
  shadow=$(KI get livesource "$cr" -o jsonpath='{.metadata.annotations.streaminsight\.io/shadow}'); n=$(npods "$cr")
  want=0; [[ "$enabled" == true && ( "$engine" == probe || "$shadow" != false ) ]] && want=1
  [[ "$n" -eq "$want" ]] || { echo "  $cr enabled=$enabled engine=$engine pods=$n (want $want)"; bad_n=$((bad_n+1)); }
done
check "every CR has the right number of pods (0 mismatches)" test "$bad_n" -eq 0
check "no pod without an owner CR" bash -c "! kubectl -n $ING_NS get pods -l app.kubernetes.io/managed-by=source-controller -o json | jq -e '.items[]|select(.metadata.ownerReferences==null or (.metadata.ownerReferences[0].controller!=true))'"
check "13 real CRs: all Running" bash -c "[[ \$(kubectl -n $ING_NS get livesource -o json | jq '[.items[]|select(.metadata.name|startswith(\"c13-\")|not)|select(.status.phase==\"Running\")]|length') -ge 13 ]]"
check "si_sources{phase=Running} >= 13" bash -c "awk -v v=\"$(metric 'si_sources\{.*phase="Running"')\" 'BEGIN{exit !(v>=13)}'"
finish
