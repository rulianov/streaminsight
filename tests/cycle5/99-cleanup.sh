#!/usr/bin/env bash
# Remove everything the cycle 5 tests created (staging only): si5-* files in captures/ uploads/ pq/ (python in the legacy-core pod, only names containing si5-), the
# live captures taken by the tests (manifest), analyses of those files (legacy: scope=analysis on ids this suite created; ts-analysis rows by path), catalog rows
# and tus sessions, scratch pods and the scratch schema, test pods. KEEP_MEDIA=1 keeps the files. Safe to run any time.
source "$(dirname "$0")/common.sh"
scr_cleanup
for p in ct5-unit-tests ct5-scr; do KI get pods -o name 2>/dev/null | grep "$p" | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1; done
KI exec "$TOOLS" -- touch /tmp/rps.stop >/dev/null 2>&1
# analyses of the test files: legacy (ids 1..999999) and ts-analysis rows by path
ids=$(KI exec deploy/ts-analysis-api -- python -c "
import os, psycopg
with psycopg.connect(os.environ['TA_DB_URL'], autocommit=True) as c:
    r = c.execute(\"DELETE FROM analyses WHERE path LIKE '%/si5-%' OR path LIKE '%/hallmark-%-rec-90s.ts' OR path LIKE '%/hallmark-%-buffer.ts' OR path LIKE '%/uploads/capture.ts' RETURNING id\").fetchall()
    print(len(r))" 2>/dev/null); echo "  removed ts-analysis rows of test files: ${ids:-?}"
lids=$(LX python -c "
import urllib.request, json
rows = json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/analyses?limit=5000'))
print(' '.join(str(r['id']) for r in rows if '/si5-' in r['path'] or r['path'].endswith('/uploads/capture.ts') or ('hallmark-' in r['path'] and ('-rec-90s' in r['path'] or '-buffer' in r['path']))))" 2>/dev/null)
for i in $lids; do LX python -c "
import urllib.request, json, sys
rq = urllib.request.Request('http://127.0.0.1:8080/api/database', data=json.dumps({'confirmation': 'DELETE', 'scope': 'analysis', 'analysis_id': int(sys.argv[1])}).encode(), method='DELETE', headers={'Content-Type': 'application/json'})
urllib.request.urlopen(rq).read()" "$i" >/dev/null 2>&1; done; echo "  removed legacy analyses: $lids"
if [[ "${KEEP_MEDIA:-0}" != 1 ]]; then
  cat "$CDIR/cleanup_media.py" | KI exec -i deploy/legacy-core -c legacy-core -- python - "$CAPS" "$UP" /var/lib/streamscope/pq "$MANIFEST" | sed 's/^/  /'
fi
# catalog rows and sessions of the tests
n=$(cat_sql "WITH a AS (DELETE FROM capture_meta WHERE path LIKE '%/si5-%' OR path LIKE '%/hallmark-%-rec-90s.ts' OR path LIKE '%/hallmark-%-buffer.ts' OR path LIKE '%/SPORTS1-VVC-%-buffer.ts' OR path LIKE '%/uploads/capture.ts' RETURNING 1), b AS (DELETE FROM uploads WHERE filename LIKE 'si5-%' RETURNING 1) SELECT (SELECT count(*) FROM a), (SELECT count(*) FROM b)"); echo "  removed catalog rows / upload sessions: $n"
# the legacy SQLite capture_meta rows of removed files are harmless (legacy filters by existing files)
KI get pods -o name | grep -E 'ct5-' | xargs -r kubectl --kubeconfig="$KUBECONFIG" -n "$ING_NS" delete --ignore-not-found --wait=false >/dev/null 2>&1
left=$(LX sh -c "ls $CAPS $UP | grep -c si5-" 2>/dev/null | tr -d ' '); [[ "${KEEP_MEDIA:-0}" == 1 || "${left:-0}" == 0 ]] && ok "no si5-* files left in captures/ and uploads/" || bad "$left si5-* files left"
st=$(cat_pods | head -1); n=$(KI exec "$st" -c media-catalog-api -- sh -c 'ls -A /var/lib/streamscope/.staging | wc -l' | tr -d ' '); [[ "$n" == 0 ]] && ok ".staging is empty" || bad ".staging has $n entries"
finish
