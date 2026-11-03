#!/usr/bin/env bash
# Remove everything the cycle 6 tests created (staging only): si6-* clips in uploads/, the live captures the tests took (DELETE /api/capture on the STAGING
# legacy-core, listed in the manifest), service rows and legacy analyses of those files, the legacy scte35 rows that legacy-core's own analyses of them wrote
# (stream_id file:<name>: scope=stream cannot reach them, the API only knows configured inputs; a targeted DELETE on the staging SQLite), scratch pods / policies /
# schema, test pods, throwaway test_* schemas, paused scaling state. KEEP_MEDIA=1 keeps clips and captures. PURGE_EVENTS=1 purges the EVENTS stream
# (it holds nothing but test messages until cycle 8). Safe to run any time.
source "$(dirname "$0")/common.sh"
unpause_all
legacy_pf_start && p_pf_start || { bad "port-forward failed"; finish; exit 1; }
KI get pods -o name | grep -E 'ta6-|ts-analysis-worker-.*-.*' >/dev/null 2>&1; scr_cleanup
KI get pods -o name | grep -E 'ta6-(tools|unit-tests|readcheck|migrate)' | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
for s in $(db_sql "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'test\_%'"); do db_sql "DROP SCHEMA \"$s\" CASCADE" >/dev/null; done
mf=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "cat $MANIFEST 2>/dev/null" 2>/dev/null)
# service rows of the test files (and their outbox leftovers)
db_sql "DELETE FROM analyses WHERE path LIKE '%/si6-%' RETURNING id" > "$TRACK_FILE.rows" 2>/dev/null; n=$(grep -c . "$TRACK_FILE.rows"); rm -f "$TRACK_FILE.rows"; echo "  removed $n service rows of si6-* files"
for p in $(echo "$mf" | awk '{print $2}'); do db_sql "DELETE FROM analyses WHERE path=%s" "$p" >/dev/null 2>&1; done
db_sql "DELETE FROM outbox WHERE payload LIKE '%si6-%'" >/dev/null 2>&1
# legacy analyses of the test files (finished ones; scope=analysis, ids this suite caused)
ids=$(curl -s "$L/api/analyses?limit=5000" | jq -r --arg caps "$(echo "$mf" | awk '{print $2}' | tr '\n' '|')" '.[]|. as $r|select(($r.path|test("/si6-")) or ($caps|contains($r.path+"|")))|.id')
for i in $ids; do curl -s -o /dev/null -X DELETE -H 'Content-Type: application/json' -d "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$i}" "$L/api/database"; done; echo "  removed legacy analyses: $(echo $ids | tr '\n' ' ')"
# legacy scte35 rows written by legacy's analyses of the test files
names=$(echo "$mf" | awk '{print $2}' | xargs -n1 basename 2>/dev/null | sed 's/^/file:/' | tr '\n' ' ')
KI exec -i deploy/legacy-core -c legacy-core -- python - $names <<'PY' 2>&1 | sed 's/^/  /'
import sqlite3, sys
c = sqlite3.connect("/var/lib/streamscope/streamscope.db", timeout=30)
n = c.execute("DELETE FROM scte35 WHERE stream_id LIKE 'file:si6-%'").rowcount
for name in sys.argv[1:]:
    n += c.execute("DELETE FROM scte35 WHERE stream_id=?", (name,)).rowcount
c.commit()
print("legacy scte35 rows of the test files deleted:", n)
PY
if [[ "${KEEP_MEDIA:-0}" != 1 ]]; then
  for p in $(echo "$mf" | awk '{print $2}'); do curl -s -o /dev/null -X DELETE -H 'Content-Type: application/json' -d "{\"path\":\"$p\"}" "$L/api/capture" && echo "  deleted capture $(basename "$p")"; done
  KI exec deploy/legacy-core -c legacy-core -- sh -c "rm -f $MANIFEST; rm -f $CLIPS" && ok "test clips removed"
fi
[[ "${PURGE_EVENTS:-0}" == 1 ]] && { nats_tool purge && ok "EVENTS stream purged (PURGE_EVENTS=1)"; }
left=$(db_sql "SELECT count(*) FROM analyses WHERE path LIKE '%/si6-%'"); [[ "$left" == 0 ]] && ok "no si6-* rows left in the analysis database" || bad "$left test rows left"
echo "  analyses rows in total (public): $(db_sql 'SELECT count(*) FROM analyses'), outbox rows: $(db_sql 'SELECT count(*) FROM outbox')"
n=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "ls $UP | grep -c '^si6-'" 2>/dev/null); [[ "${KEEP_MEDIA:-0}" == 1 || "${n:-0}" == 0 ]] && ok "no si6-* clips left in uploads/" || bad "$n si6-* clips left"
caps=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "ls $CAPS | grep -c 'buffer\|trigger'" 2>/dev/null); [[ "${KEEP_MEDIA:-0}" == 1 || "${caps:-0}" == 0 ]] && ok "no capture files left from the tests" || echo "NOTE: $caps capture files remain (pre-existing or KEEP_MEDIA)"
check "no leftover test pods" test -z "$(KI get pods -o name | grep -E 'ta6-')"
check "no leftover NetworkPolicies" test -z "$(KI get networkpolicy -o name)"
check "scratch schema dropped" test "$(db_sql "SELECT count(*) FROM information_schema.schemata WHERE schema_name='tascratch'")" == 0
check "ScaledJob not paused" test -z "$(KI get scaledjob ts-analysis-worker -o jsonpath='{.metadata.annotations.autoscaling\.keda\.sh/paused}')"
check "routes enabled" test "$(KI get httproute ts-analysis -o jsonpath='{.spec.rules[0].matches[0].path.value}')/$(KI get httproute ts-analysis-db -o jsonpath='{.spec.rules[0].matches[0].path.value}')" == /api/analyze//api/database
check "no worker pod running" test -z "$(live_worker_pods)"
echo "  legacy list now: $(curl -s "$L/api/analyses?limit=5000" | jq -c 'map(.id)|[length, max]')"
finish
