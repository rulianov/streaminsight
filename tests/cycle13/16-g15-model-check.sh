#!/usr/bin/env bash
# G15: resource model refit check. (1) the operator's constants equal the cycle 12 refit and modelVersion is set; (2) the live fleet (13 real sources) matches the model within 20 %
# (tests/cycle13/g15_check.py: request vs p95 working set and mean CPU, peak working set <= 70 % of the limit). SAMPLES x INTERVAL decides the duration (default 120 x 30 s = 1 h).
source "$(dirname "$0")/common.sh"
cfg=$(KS get configmap source-controller-config -o jsonpath='{.data.config\.json}')
for kv in "cpuBaseMilli 75" "cpuPerMbpsMilli 9" "memoryBaseMiB 75" "memoryRingFactor 1.06" "memoryToolMiB 10" "memoryLimitHeadroomMiB 512"; do set -- $kv
  check "ConfigMap model.$1 == $2" bash -c "echo '$cfg' | jq -e '.model.$1 == $2'"
done
check "model.version is set" bash -c "echo '$cfg' | jq -e '.model.version|length>0'"
check "status.sizing.modelVersion equals the ConfigMap's on every CR with a pod" bash -c "v=\$(echo '$cfg' | jq -r .model.version); [[ \$(kubectl -n $ING_NS get livesource -o json | jq --arg v \$v '[.items[]|select(.status.sizing!=null)|select(.status.sizing.modelVersion!=\$v)]|length') -eq 0 ]]"
python3 "$CDIR/g15_check.py" --samples "${SAMPLES:-120}" --interval "${INTERVAL:-30}" --only-real | tee "$LOCAL/g15.txt"
[[ "$(grep -c '^FAIL' "$LOCAL/g15.txt")" -eq 0 ]] && ok "every real source within 20 % of the observed p95 / mean and peak <= 70 % of the limit" || bad "model does not fit; refit the constants (archive/cycles-0-25:docs/cycle12-shadow-final.md method) and bump model.version"
finish
