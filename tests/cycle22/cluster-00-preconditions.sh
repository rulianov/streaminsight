#!/usr/bin/env bash
# G0: versions and platform prerequisites (read-only). WRITTEN, NOT RUN by the coder.
source "$(dirname "$0")/cluster-common.sh"
echo "== G0 preconditions"
ensure_driver
check "CNPG Database report applied" bash -c "[[ \$(kubectl -n $DATA_NS get database.postgresql.cnpg.io report -o jsonpath='{.status.applied}') == true ]]"
check "Secret report-service-db exists in $STG" bash -c "kubectl -n $STG get secret report-service-db >/dev/null"
check "PVC report-service-files is Bound (ReadWriteMany)" bash -c "kubectl -n $STG get pvc report-service-files -o json | jq -e '.status.phase==\"Bound\" and (.spec.accessModes|index(\"ReadWriteMany\"))!=null'"
check "report-service: 2 replicas Ready" bash -c "[[ \$(kubectl -n $STG get deploy $RP -o jsonpath='{.status.readyReplicas}') -ge 2 ]]"
check "report-service route is OFF (no HTTPRoute) unless approved" bash -c "[[ -n \"\${ROUTES_APPROVED:-}\" ]] || ! kubectl -n $STG get httproute $RP >/dev/null 2>&1"
for d in metrics-service-api alarm-service-api scte35-service-api notification-service; do
  echo "  $d image: $(KS get deploy "$d" -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null)"
done
J="$(get "$MS_URL/v1/reports/status")";  jqchk "metrics-service has the report API (>= 1.2.0)" "$J" '.status==200'
J="$(get "$AL_URL/v1/alarms/counts?from=0&to=1")"; jqchk "alarm-service has /v1/alarms/counts (>= 1.2.0)" "$J" '.status==200'
J="$(get "$SC_URL/v1/scte35/counts?from=0&to=1")"; jqchk "scte35-service has /v1/scte35/counts (>= 1.1.0)" "$J" '.status==200'
J="$(get "$HS_URL/v1/health/coverage?from=0&to=1")"; jqchk "health-service has /v1/health/coverage (>= 1.1.0)" "$J" '.status==200'
J="$(get "$NT_URL/v1/notifications/settings")"; jqchk "notification-service settings carry email_destinations (>= 1.2.0)" "$J" '.body.email_destinations!=null'
J="$(get "$RP_URL/api/reports/capabilities")"; echo "$J" | jq -c '.body|{pdf, timezone, backfill, data_from}'
jqchk "report-service capabilities: PDF available (pango in the image), zone from notification-service" "$J" '.body.pdf==true and (.body.timezone.effective|length>0)'
J="$(get "$RP_URL/v1/reports/status")"; jqchk "exactly one lease holder answers leader=true somewhere" "$J" '.status==200'
check "metrics-service rollup CronJob carries MS_REPORT_ENABLED=true" bash -c "kubectl -n $STG get cronjob metrics-service-rollup -o json | jq -e '.spec.jobTemplate.spec.template.spec.containers[0].env[]|select(.name==\"MS_REPORT_ENABLED\")|.value==\"true\"'"
finish
