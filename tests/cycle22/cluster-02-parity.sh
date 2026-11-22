#!/usr/bin/env bash
# G2: golden parity on REAL data: the same definition run by the monolith inside the cluster (legacy-core, needs streamscope >= 0.16.0 with the
# reports) and by report-service gives the same report (services/report-service/tests/test_parity_monolith.py normalisation). Periods start after
# both sides began their source history (PARITY_FROM, default: report-service's install time + 1 h) and end at least 1 h before now (both rollups
# done). TR 101 290 is left out: legacy-core counts exactly since its upgrade, the cluster has no exact counts yet (phase 2).
# Read-only on both sides except the run log rows of the two `run` calls. WRITTEN, NOT RUN by the coder.
source "$(dirname "$0")/cluster-common.sh"
echo "== G2 parity monolith vs report-service"
ensure_driver
J="$(get "$LEGACY_URL/api/reports/capabilities")"
jqchk "legacy-core has the reports (>= 0.16.0)" "$J" '.status==200'
NOW="$(date +%s)"
INSTALLED="$(KS get deploy "$RP" -o jsonpath='{.metadata.creationTimestamp}' | xargs -I{} date -j -u -f '%Y-%m-%dT%H:%M:%SZ' {} +%s 2>/dev/null || date -d "$(KS get deploy "$RP" -o jsonpath='{.metadata.creationTimestamp}')" +%s)"
FROM="${PARITY_FROM:-$((INSTALLED + 3600))}"; TO="${PARITY_TO:-$(( (NOW - 3600) / 900 * 900 ))}"
[[ $TO -gt $((FROM + 3600)) ]] || { echo "not enough common history yet (from $FROM to $TO): run later"; bad "common history"; finish; exit 1; }
SECTIONS='["summary","availability","outages","incidents","daily","alarms","bitrate","network","transport","scte35","monitoring"]'
for spec in "all|{\"all\":true}|settings" "utc-all|{\"all\":true}|utc"; do
  name="${spec%%|*}"; rest="${spec#*|}"; scope="${rest%|*}"; tz="${rest##*|}"
  DEF="{\"name\":\"c22-gate-$name\",\"scope\":$scope,\"timezone\":\"$tz\",\"sections\":$SECTIONS,\"range\":{\"preset\":\"custom\",\"from\":$FROM,\"to\":$TO}}"
  drv parity a="$LEGACY_URL" b="$RP_URL" definition="$DEF" tol="${TOL:-1e-6}"
done
FIRST="$(get "$RP_URL/api/reports/inputs" | jq -r '.body.inputs[0].id // empty')"
if [[ -n "$FIRST" ]]; then
  DEF="{\"name\":\"c22-gate-one\",\"scope\":{\"inputs\":[\"$FIRST\"]},\"timezone\":\"settings\",\"sections\":$SECTIONS,\"options\":{\"unknown_as\":\"down\",\"outage_min_s\":30},\"range\":{\"preset\":\"custom\",\"from\":$FROM,\"to\":$TO}}"
  drv parity a="$LEGACY_URL" b="$RP_URL" definition="$DEF"
fi
finish
