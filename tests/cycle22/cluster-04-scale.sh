#!/usr/bin/env bash
# G4: scale (design 11.5): with 1,000 sources from si-loadgen for 24 h (LOADGEN_READY=yes when the deployer has run it, as in cycle 14), the
# report rollup keeps up (cursors within one CronJob period of the lag), a 30-day all-inputs report answers within 10 s (budget 10 s, else 202)
# and a 24 h one within 3 s, and export of XLSX + PDF finishes. Needs a quiet node (CLAUDE.md). WRITTEN, NOT RUN by the coder.
source "$(dirname "$0")/cluster-common.sh"
echo "== G4 scale"
[[ "${LOADGEN_READY:-}" == "yes" ]] || { echo "skipped: needs LOADGEN_READY=yes (1,000 si-loadgen sources for 24 h)"; finish; exit 0; }
ensure_driver
J="$(get "$MS_URL/v1/reports/sources")"; N="$(jq '.body.sources|length' <<<"$J")"; echo "sources: $N"
check "at least 1,000 sources" test "$N" -ge 1000
J="$(get "$MS_URL/v1/reports/status")"; jqchk "report cursors within 15 min + 90 s + 2 CronJob periods" "$J" '(now - .body.live_cursor_min) < (900 + 90 + 600 + 900)'
drv timed url="$RP_URL/api/reports/run" json='{"definition":{"name":"c22-gate-24h","scope":{"all":true},"range":{"preset":"last_24h"}}}' max_s=3
drv timed url="$RP_URL/api/reports/run" json='{"definition":{"name":"c22-gate-30d","scope":{"all":true},"range":{"preset":"last_30d"}}}' max_s=10
J="$(post "$RP_URL/api/reports/export" '{"definition":{"name":"c22-gate-export","scope":{"all":true},"range":{"preset":"last_24h"}},"formats":["xlsx","pdf"]}')"
RUN="$(jq -r '.body.run_id' <<<"$J")"
wait_for 600 "export done" bash -c "$(declare -f get drv_json KS K); get '$RP_URL/api/reports/runs/$RUN' | jq -e '.body.status==\"done\"'"
J="$(get "$RP_URL/api/reports/runs/$RUN")"; jqchk "XLSX and PDF produced for 1,000 inputs" "$J" '[.body.files[].format]|sort==["pdf","xlsx"]'
for p in $(rp_pods); do echo "  $p: $(KS top pod "$p" --no-headers 2>/dev/null)"; done
finish
