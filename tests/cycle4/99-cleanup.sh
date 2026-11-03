#!/usr/bin/env bash
# Remove everything the cycle 4 tests created: si4-* clips in uploads/, live buffer captures the tests took (DELETE /api/capture on the
# STAGING legacy-core), proxy rows and files (NFS share), cache entries newer than the marker on both sides (index, hdr, proxy, frames)
# and cache directories the tests created in legacy-core, per-pod frame caches, test pods, finished proxy Jobs, paused scaling state.
# KEEP_MEDIA=1 keeps clips and captures. Safe to run any time (staging only).
source "$(dirname "$0")/common.sh"
unpause_all
legacy_pf_start && p_pf_start || { bad "port-forward failed"; finish; exit 1; }
KI get pods -o name | grep -E 'mi4-(tools|unit-tests|workercheck|nodb)' | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
# rows of the test paths -> their files
db_sql "DELETE FROM proxy_jobs WHERE params::text LIKE '%/si4-%' OR params::text LIKE '%-buffer.ts%' RETURNING key" > "$TRACK_FILE.rows" 2>/dev/null
while read -r k; do [[ -n "$k" ]] && track P "$k"; done < "$TRACK_FILE.rows"; rm -f "$TRACK_FILE.rows"
for s in $(db_sql "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'test\_%'"); do db_sql "DROP SCHEMA \"$s\" CASCADE" >/dev/null; done
cleanup_proxies
KI get jobs -l app.kubernetes.io/component=proxy -o name | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
if [[ "${KEEP_MEDIA:-0}" != 1 ]]; then
  for p in $(KI exec deploy/legacy-core -c legacy-core -- sh -c "cat $MANIFEST 2>/dev/null" 2>/dev/null); do
    curl -s -o /dev/null -X DELETE -H 'Content-Type: application/json' -d "{\"path\":\"$p\"}" "$L/api/capture" && echo "deleted capture $(basename "$p")"
  done
  KI exec deploy/legacy-core -c legacy-core -- sh -c "rm -f $MANIFEST; rm -f $CLIPS" && ok "test clips removed"
  # cache entries the tests created (newer than the marker) on both sides; directories that did not exist before are removed when empty
  KI exec deploy/legacy-core -c legacy-core -- sh -c "cd $LCACHE 2>/dev/null && { for d in index hdr proxy frames; do find \$d -mindepth 1 -newer $MARK_NAME 2>/dev/null | xargs -r rm -rf; done
    for d in index hdr proxy frames; do grep -qx \$d .si4-preexisting 2>/dev/null || rmdir \$d 2>/dev/null; done; rm -f $MARK_NAME .si4-preexisting; }"
  KI exec deploy/media-inspector-api -- sh -c "test -e $MCACHE/$MARK_NAME || echo 'NOTE: no test marker in the media-inspector cache (media_ensure not run): index/hdr/proxy entries are not removed by age'; cd $MCACHE && for d in index hdr proxy; do find \$d -mindepth 1 -newer $MARK_NAME 2>/dev/null | xargs -r rm -rf; done; rm -f $MARK_NAME"
  for p in $(api_pods); do KI exec "pod/$p" -- sh -c "find $MCACHE/frames -mindepth 1 -maxdepth 1 | xargs -r rm -rf" >/dev/null 2>&1; done
fi
left=$(db_sql "SELECT count(*) FROM proxy_jobs WHERE params::text LIKE '%/si4-%' OR params::text LIKE '%-buffer.ts%'"); [[ "$left" == 0 ]] && ok "no test proxy rows left in mediainspector" || bad "$left test proxy rows left"
echo "  proxy_jobs rows in total: $(db_sql 'SELECT count(*) FROM proxy_jobs')"
n=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "ls $UP | grep -c '^si4-'" 2>/dev/null); [[ "${KEEP_MEDIA:-0}" == 1 || "${n:-0}" == 0 ]] && ok "no si4-* clips left in uploads/" || bad "$n si4-* clips left"
caps=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "ls /var/lib/streamscope/captures | grep -c buffer" 2>/dev/null); [[ "${KEEP_MEDIA:-0}" == 1 || "${caps:-0}" == 0 ]] && ok "no capture buffers left" || bad "$caps capture buffers left"
for d in index hdr proxy; do a=$(KI exec deploy/media-inspector-api -- sh -c "find $MCACHE/$d -mindepth 1 2>/dev/null | wc -l" | tr -d ' '); echo "  media-inspector cache/$d entries: $a"; [[ "$a" == 0 || "${KEEP_MEDIA:-0}" == 1 ]] || bad "cache/$d not empty ($a entries)"; done
b=$(KI exec deploy/legacy-core -c legacy-core -- sh -c "ls -A $LCACHE" | tr '\n' ' '); echo "  legacy cache now: $b"
for d in proxy frames hdr; do KI exec deploy/legacy-core -c legacy-core -- sh -c "test -e $LCACHE/$d" 2>/dev/null && bad "legacy cache/$d still exists (created by the tests)"; done
for p in $(api_pods); do u=$(KI exec "pod/$p" -- sh -c "find $MCACHE/frames -mindepth 1 | wc -l" | tr -d ' '); [[ "$u" == 0 ]] && ok "$p: frame cache emptied" || bad "$p: $u frame cache entries"; done
check "no live proxy worker pods" test -z "$(proxy_pods_live)"
check "no leftover test pods" test -z "$(KI get pods -o name | grep -E 'mi4-')"
check "ScaledJob not paused" test -z "$(KI get scaledjob media-inspector-proxy -o jsonpath='{.metadata.annotations.autoscaling\.keda\.sh/paused}')"
check "affinity enabled (release restored)" test "$(KI get deploy media-inspector-api -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="MI_AFFINITY")].value}')" != false
check "route enabled" test "$(KI get httproute media-inspector -o jsonpath='{.spec.rules[0].matches[0].path.value}')" == /api/media/info
finish
