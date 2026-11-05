#!/usr/bin/env bash
# Start the 24 h shadow window at the next whole hour H0 (UTC): records window_start_epoch in ConfigMap cycle12-shadow-results and takes the production read-only snapshot for the final comparison.
# Run it when all disruptive tests on the REAL inputs (kill / flip) are done; the 13 probes must be Running with 0 restarts.
source "$(dirname "$0")/common.sh"
H0=${H0:-$(( ($(date +%s)/3600 + 1) * 3600 ))}
shadow_pods() { KI get pods -l streaminsight.io/fixture=cycle12 -o json | jq '.items|map(select(.metadata.name|test("c12-synth")|not))'; }   # the 13 shadow probes (not the synthetic one)
n=$(shadow_pods | jq length); rs=$(shadow_pods | jq '[.[].status.containerStatuses[0].restartCount]|add')
[[ "$n" == 13 && "$rs" == 0 ]] && ok "13 probes, 0 restarts at window start" || bad "pods $n restarts $rs"
KI patch cm cycle12-shadow-results --type merge -p "{\"data\":{\"window_start_epoch\":\"$H0\",\"window_start\":\"$(date -u -r "$H0" +%FT%TZ)\",\"window_end\":\"$(date -u -r "$((H0+86400))" +%FT%TZ)\"}}" >/dev/null
prod_snapshot x > "$LOCAL/prod-window-start.tsv" && ok "production snapshot taken (GET /api/status)"
echo "  window $(date -u -r "$H0" +%FT%TZ) .. $(date -u -r "$((H0+86400))" +%FT%TZ)"
finish
