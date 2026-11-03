#!/usr/bin/env bash
# Remove everything the cycle 3 tests created: test clips (si-*) in uploads/, real capture buffers taken by the tests (through
# DELETE /api/capture on the staging legacy-core), job rows and cache files of both services, test pods and schemas, paused
# scaling state. Safe to run any time (staging only). KEEP_MEDIA=1 keeps clips and captures.
source "$(dirname "$0")/common.sh"
unpause_all
legacy_pf_start && mb_pf_start || { bad "port-forward failed"; finish; exit 1; }
KI delete pod -l app.kubernetes.io/name=mb-unit-tests --ignore-not-found --wait=false >/dev/null 2>&1
KI get pods -o name | grep -E 'mb-(rss|readcheck|unit-tests)-' | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
# Job rows and result files of the test paths (every job whose params mention an si-* clip or a test capture)
db_sql "DELETE FROM jobs WHERE params::text LIKE '%/si-%' OR params::text LIKE '%-buffer.ts%' RETURNING key" > "$TRACK_FILE.rows" 2>/dev/null
while read -r k; do [[ -n "$k" ]] && track M "$k"; done < "$TRACK_FILE.rows"; rm -f "$TRACK_FILE.rows"
# schemas left by unit tests
for s in $(db_sql "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'test\_%'"); do db_sql "DROP SCHEMA \"$s\" CASCADE" >/dev/null; done
cleanup_jobs
if [[ "${KEEP_MEDIA:-0}" != 1 ]]; then
  # captures taken by real_ensure
  for p in $(KI exec deploy/legacy-core -c legacy-core -- sh -c "cat $LCACHE/.si-test-captures 2>/dev/null" 2>/dev/null); do
    curl -s -o /dev/null -X DELETE -H 'Content-Type: application/json' -d "{\"path\":\"$p\"}" "$L/api/capture" && echo "deleted capture $(basename "$p")"
  done
  KI exec deploy/legacy-core -c legacy-core -- sh -c "rm -f $LCACHE/.si-test-captures; rm -f $CLIPS" && ok "test clips removed"
  # cache entries the tests created (newer than the marker) on both sides, then the marker
  KI exec deploy/legacy-core -c legacy-core -- sh -c "cd $LCACHE && for d in media-jobs alignment index audio; do find \$d -mindepth 1 -newer $MARK_NAME 2>/dev/null | xargs -r rm -rf; done; rm -f $MARK_NAME"
  KI exec deploy/media-batch-api -- sh -c "cd $MCACHE && for d in media-jobs alignment index audio; do find \$d -mindepth 1 -newer $MARK_NAME 2>/dev/null | xargs -r rm -rf; done; rm -f $MARK_NAME"
fi
left=$(db_sql "SELECT count(*) FROM jobs WHERE params::text LIKE '%/si-%' OR params::text LIKE '%-buffer.ts%'"); [[ "$left" == 0 ]] && ok "no test job rows left in mediabatch" || bad "$left test job rows left"
total=$(db_sql "SELECT count(*) FROM jobs"); echo "  jobs rows in mediabatch: $total"
n=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "ls $UP | grep -c '^si-'" 2>/dev/null); [[ "${KEEP_MEDIA:-0}" == 1 || "${n:-0}" == 0 ]] && ok "no si-* clips left in uploads/" || bad "$n si-* clips left"
caps=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "ls /var/lib/streamscope/captures | grep -c buffer" 2>/dev/null); [[ "${KEEP_MEDIA:-0}" == 1 || "${caps:-0}" == 0 ]] && ok "no capture buffers left" || bad "$caps capture buffers left"
for d in media-jobs alignment index audio; do
  a=$(KI exec deploy/media-batch-api -- sh -c "find $MCACHE/$d -mindepth 1 2>/dev/null | wc -l"); b=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "find $LCACHE/$d -mindepth 1 2>/dev/null | wc -l")
  echo "  cache/$d entries: media-batch=$a legacy-core=$b"
done
lp=$(live_worker_pods); [[ -z "$lp" ]] && ok "no live worker pods" || bad "live worker pods: $lp"
check "ScaledJobs not paused" test -z "$(KI get scaledjob media-batch-worker media-batch-audio -o jsonpath='{.items[*].metadata.annotations.autoscaling\.keda\.sh/paused}')"
finish
