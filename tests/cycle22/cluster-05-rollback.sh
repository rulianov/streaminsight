#!/usr/bin/env bash
# G5: N-1 rollback (design 10 "Rollback"). With ROLLBACK_APPROVED=yes: helm rollback of alarm-service to its previous revision (no /counts)
# -> report-service still answers 200 with a data note "not available from alarm-service"; then roll forward. Then report-service is rolled
# back to "not installed" is NOT done here (the main session decides); its database and PVC are kept (resource-policy keep). WRITTEN, NOT RUN.
source "$(dirname "$0")/cluster-common.sh"
echo "== G5 N-1 owners"
[[ "${ROLLBACK_APPROVED:-}" == "yes" ]] || { echo "skipped: needs ROLLBACK_APPROVED=yes"; finish; exit 0; }
ensure_driver
REV="$(helm -n "$STG" history alarm-service -o json | jq -r '.[-2].revision')"; CUR="$(helm -n "$STG" history alarm-service -o json | jq -r '.[-1].revision')"
helm -n "$STG" rollback alarm-service "$REV" --wait >/dev/null && ok "alarm-service rolled back to revision $REV"
J="$(post "$RP_URL/api/reports/run" '{"definition":{"name":"c22-gate-n1","scope":{"all":true},"range":{"preset":"last_24h"}}}')"
jqchk "report still 200 with an older alarm-service" "$J" '.status==200'
jqchk "data note names alarm-service" "$J" '[.body.report.meta.data_notes[]|select(test("alarm-service"))]|length>=1'
helm -n "$STG" rollback alarm-service "$CUR" --wait >/dev/null && ok "alarm-service rolled forward to revision $CUR"
J="$(post "$RP_URL/api/reports/run" '{"definition":{"name":"c22-gate-n1","scope":{"all":true},"range":{"preset":"last_24h"}}}')"
jqchk "no alarm-service note after roll-forward" "$J" '[.body.report.meta.data_notes[]|select(test("alarm-service"))]|length==0'
finish
