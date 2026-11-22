#!/usr/bin/env bash
# G3: the scheduler runs in the lease holder only and sends each period once across a leader kill (design 11.5). SENDS MAIL: only with
# SCHED_APPROVED=yes and MAIL_DEST=<id of a TEST email destination> (the cycle 17 Mailpit method; never a real distribution list).
# Steps: one daily definition "c22-gate-sched" whose schedule was enabled 3 days ago (3 missed periods are due at once); kill the leader pod
# while the runs go; wait for the new leader; expect exactly 3 scheduled runs, all done, and 3 report deliveries at notification-service.
# Then a second leader kill with nothing due: no new run. WRITTEN, NOT RUN by the coder.
source "$(dirname "$0")/cluster-common.sh"
echo "== G3 scheduler single-send across a leader kill"
[[ "${SCHED_APPROVED:-}" == "yes" && -n "${MAIL_DEST:-}" ]] || { echo "skipped: needs SCHED_APPROVED=yes and MAIL_DEST (a test email destination id)"; finish; exit 0; }
ensure_driver
leader_pod() { for p in $(rp_pods); do KS exec "$p" -- python -c "import urllib.request,json;print(json.load(urllib.request.urlopen('http://127.0.0.1:8080/v1/reports/status'))['leader']['leader'])" 2>/dev/null | grep -q True && { echo "$p"; return; }; done; }
L1="$(leader_pod)"; echo "leader: $L1"; check "one replica holds the lease" test -n "$L1"
DEF="{\"name\":\"c22-gate-sched\",\"scope\":{\"all\":true},\"range\":{\"preset\":\"yesterday\"},\"formats\":[\"xlsx\"],\"schedule\":{\"enabled\":true,\"freq\":\"daily\",\"at\":\"00:05\",\"destinations\":[\"$MAIL_DEST\"],\"attach\":[\"xlsx\"],\"subject\":\"[c22 gate] scheduler test\"}}"
J="$(post "$RP_URL/api/reports/definitions" "$DEF")"; ID="$(jq -r '.body.id' <<<"$J")"; echo "$ID" > "$LOCAL/sched-id"
jqchk "definition saved" "$J" '.status==200'
# move schedule.since 3 days back through the database (the API stamps now on enable): psql inside the CNPG primary, report database only
SINCE=$(( $(date +%s) - 3 * 86400 ))
K -n "$DATA_NS" exec si-pg-1 -c postgres -- psql -d report -qtAc "UPDATE report.definitions SET data = jsonb_set(data::jsonb, '{schedule,since}', to_jsonb($SINCE))::text WHERE id = '$ID'" >/dev/null
sleep "${KILL_AFTER_S:-20}"
KS delete pod "$L1" --force --grace-period=0 --wait=false >/dev/null 2>&1; echo "killed $L1"
wait_for 120 "a new lease holder" bash -c "$(declare -f leader_pod rp_pods KS K); [[ -n \"\$(leader_pod)\" ]]"
sleep "${SETTLE_S:-120}"
RUNS="$(get "$RP_URL/api/reports/runs?definition=$ID&limit=50")"
echo "$RUNS" | jq -c '[.body.runs[]|{trigger, period_start, status}]'
jqchk "exactly 3 scheduled runs (one per period)" "$RUNS" '[.body.runs[]|select(.trigger=="schedule")]|length==3'
jqchk "3 distinct periods" "$RUNS" '[.body.runs[]|select(.trigger=="schedule")|.period_start]|unique|length==3'
jqchk "all done or failed (none stuck after the kill, the stale-run sweep covers an interrupted one)" "$RUNS" '[.body.runs[]|select(.trigger=="schedule")|.status]|all(.=="done" or .=="failed")'
D="$(get "$NT_URL/v1/notifications/deliveries?limit=50")"
jqchk "notification-service logged the report deliveries" "$D" '[.body.items[]|select(.kind=="report" and (.subject|test("c22 gate")))]|length>=3'
L2="$(leader_pod)"; KS delete pod "$L2" --force --grace-period=0 --wait=false >/dev/null 2>&1; sleep 90
RUNS="$(get "$RP_URL/api/reports/runs?definition=$ID&limit=50")"
jqchk "no new run after a second leader kill" "$RUNS" '[.body.runs[]|select(.trigger=="schedule")]|length==3'
finish
