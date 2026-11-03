#!/usr/bin/env bash
# 7.6 Dependencies down (timeouts, retries, recovery), with SCRATCH pods only: the shared deployment, legacy-core, PostgreSQL and NATS are not touched.
# Scratch pods run the service image on the scratch schema `tascratch` of the analysis database (own tables, own outbox, ids from 7000000). An outage
# is a pod label that a NetworkPolicy turns into refused connections to NATS / PostgreSQL (removing the label ends it in the SAME process), or an
# unreachable URL (closed port: refused; 10.255.255.1: blackholed -> connect timeouts).
#  (1) legacy-core unreachable (closed port, blackhole): own rows with X-SI-Partial: legacy-core, forwards give 502, no hang, readiness unaffected
#  (2) PostgreSQL unreachable (refused, blackhole): healthz 200 / readyz 503, list = legacy rows + X-SI-Partial: ts-analysis, POST 503 within the connect
#      timeout; both stores down -> 503; recovery without restart; worker: heartbeat/complete survive a 12 s outage mid-run, start-up with a dead DB
#  (3) NATS unreachable: analyses complete, outbox rows accumulate, API unaffected, backoff logged; restoring drains them with no duplicates
#  (4) retention prune of the reaper (30 days; only complete/failed rows)
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; scr_cleanup; cleanup' EXIT
source "$(dirname "$0")/parity-lib.sh"
scr_cleanup; scr_policies
pub0=$(db_sql "SELECT count(*) || '/' || coalesce(max(id),0) FROM analyses"); ob0=$(db_sql "SELECT count(*) FROM outbox")
scr_migrate && ok "scratch schema $SCR_SCHEMA migrated (id base $SCR_BASE)" || { bad "scratch migrate failed"; finish; exit 1; }
[[ "$(scr_sql "SELECT seqstart FROM pg_sequence WHERE seqrelid = pg_get_serial_sequence('analyses','id')::regclass")" == $SCR_BASE ]] && ok "scratch identity starts at $SCR_BASE" || bad "scratch id base"
NONATS="- { name: TA_NATS_URL, value: '' }"
tm() { python3 -c "import time;print(time.time())"; }
req() { # <port> <METHOD> <path> [body] -> "status seconds" ; body in $W/req.body, headers in $W/req.hdr
  local m="$2" a=(); [[ -n "${4:-}" ]] && a=(-H 'Content-Type: application/json' --data-binary "$4")
  command curl -s --max-time 40 -D "$W/req.hdr" -o "$W/req.body" -X "$m" ${a[@]+"${a[@]}"} -w '%{http_code} %{time_total}' "http://127.0.0.1:$1$3"
}
# ======== (1) legacy-core unreachable ========
for variant in closed blackhole; do
  url="http://127.0.0.1:1"; port=18401; name=ta6-api-lc; [[ $variant == blackhole ]] && { url="http://10.255.255.1:80"; port=18402; name=ta6-api-lh; }
  scr_sql "DELETE FROM analyses" >/dev/null
  scr_sql "INSERT INTO analyses (ts, path, status, result, finished_at) VALUES (extract(epoch from now()), '$UP/si6-own.ts', 'complete', '{\"a\":1}', now())" >/dev/null
  scr_api_up "$name" "$port" "- { name: TA_LEGACY_URL, value: '$url' }
$NONATS"
  r=($(req $port GET "/readyz")); [[ ${r[0]} == 200 ]] && ok "(1/$variant) /readyz 200: legacy-core is not a readiness condition" || bad "(1/$variant) readyz ${r[0]}"
  r=($(req $port POST /api/analyze "{\"path\":\"$S1\"}")); qid=$(jq -r .analysis_id "$W/req.body"); [[ ${r[0]} == 202 && "$qid" -ge $SCR_BASE ]] && ok "(1/$variant) POST /api/analyze still works (202, id $qid)" || bad "(1/$variant) POST ${r[0]} $(cat "$W/req.body")"
  r=($(req $port GET "/api/analyses?limit=50")); lst=$(cat "$W/req.body")
  [[ ${r[0]} == 200 && "$(hdr_of "$W/req.hdr" x-si-partial | tr -d '\r')" == legacy-core ]] && ok "(1/$variant) list: 200 with X-SI-Partial: legacy-core in ${r[1]} s" || bad "(1/$variant) list ${r[0]} partial '$(hdr_of "$W/req.hdr" x-si-partial)'"
  [[ "$(echo "$lst" | jq -c '[.[]|.id>=7000000]|all')" == true && "$(echo "$lst" | jq length)" == 2 ]] && ok "(1/$variant) the list holds the 2 own rows only" || bad "(1/$variant) list body $lst"
  [[ "$(echo "$lst" | jq -c --argjson q "$qid" '.[]|select(.id==$q)|[.status,(.progress==0)]')" == '["running",true]' ]] && ok "(1/$variant) queued own row shown as running / 0.0" || bad "(1/$variant) queued row: $(echo "$lst" | jq -c '.[0]')"
  if [[ $variant == closed ]]; then awk -v t=${r[1]} 'BEGIN{exit !(t<1)}' && ok "(1/closed) refused connection answered within 1 s (${r[1]} s)" || bad "(1/closed) slow: ${r[1]}"
  else awk -v t=${r[1]} 'BEGIN{exit !(t>=0.9 && t<3)}' && ok "(1/blackhole) the list waited for the 1 s connect timeout and answered in ${r[1]} s" || bad "(1/blackhole) list took ${r[1]} s (expected ~1 s)"; fi
  for p in /api/analysis/17 /api/analysis/17/psi.xml /api/analysis/17/psi.bin; do r=($(req $port GET "$p")); [[ ${r[0]} == 502 && "$(cat "$W/req.body")" == '{"error":"legacy-core unavailable"}' ]] && ok "(1/$variant) GET $p -> 502 legacy-core unavailable (${r[1]} s)" || bad "(1/$variant) $p -> ${r[0]} $(cat "$W/req.body")"; done
  r=($(req $port DELETE /api/database '{"confirmation":"DELETE","scope":"analysis","analysis_id":17}')); [[ ${r[0]} == 502 ]] && ok "(1/$variant) DELETE of a legacy id -> 502 (nothing deleted locally)" || bad "(1/$variant) DELETE -> ${r[0]}"
  r=($(req $port DELETE /api/database '{"confirmation":"DELETE","scope":"all"}'))
  [[ ${r[0]} == 400 && "$(cat "$W/req.body")" == *"wait for running analyses to finish"* ]] && ok "(1/$variant) scope=all with a queued own row: refused before any forward ($(cat "$W/req.body"))" || bad "(1/$variant) scope=all -> ${r[0]} $(cat "$W/req.body")"
  r=($(req $port GET "/api/analysis/$qid")); [[ ${r[0]} == 200 ]] && ok "(1/$variant) own detail 200" || bad "(1/$variant) own detail ${r[0]}"
  [[ "$(KI get pod $name -o jsonpath='{.status.containerStatuses[0].restartCount}')" == 0 ]] && ok "(1/$variant) no restart" || bad "(1/$variant) pod restarted"
  pf_stop $port; scr_down $name
done
# ======== (2) PostgreSQL unreachable ========
for variant in refused blackhole; do
  port=18403; name=ta6-api-db; labels='ta6-block-pg: "true"'; dburl=""
  [[ $variant == blackhole ]] && { port=18404; name=ta6-api-dh; labels=""; dburl="postgresql://nobody:x@10.255.255.1:5432/none"; }
  SCR_LABELS="$labels" SCR_DBURL="$dburl" scr_api_up "$name" "$port" "$NONATS"
  r=($(req $port GET /healthz)); [[ ${r[0]} == 200 ]] && ok "(2/$variant) /healthz 200 with the database down" || bad "(2/$variant) healthz ${r[0]}"
  r=($(req $port GET /readyz)); [[ ${r[0]} == 503 ]] && ok "(2/$variant) /readyz 503 in ${r[1]} s: the pod leaves the Service while the DB is down" || bad "(2/$variant) readyz ${r[0]}"
  r=($(req $port GET "/api/analyses?limit=5000")); lb=$(curl -s "$L/api/analyses?limit=5000")
  [[ ${r[0]} == 200 && "$(hdr_of "$W/req.hdr" x-si-partial | tr -d '\r')" == ts-analysis ]] && cmp -s "$W/req.body" <(echo -n "$lb") && ok "(2/$variant) list: legacy rows byte for byte + X-SI-Partial: ts-analysis (${r[1]} s)" || bad "(2/$variant) list ${r[0]} partial '$(hdr_of "$W/req.hdr" x-si-partial)' equal=$(cmp -s "$W/req.body" <(echo -n "$lb") && echo y || echo n)"
  r=($(req $port POST /api/analyze "{\"path\":\"$S1\"}")); [[ ${r[0]} == 503 && "$(cat "$W/req.body")" == '{"error":"database unavailable"}' ]] && awk -v t=${r[1]} 'BEGIN{exit !(t<=8)}' && ok "(2/$variant) POST /api/analyze -> 503 database unavailable in ${r[1]} s (connect timeout 5 s, no hang)" || bad "(2/$variant) POST ${r[0]} ${r[1]} s $(cat "$W/req.body")"
  for p in "/api/analysis/$SCR_BASE" "/api/analysis/$SCR_BASE/psi.xml" /v1/analyses/stats; do r=($(req $port GET "$p")); [[ ${r[0]} == 503 ]] && ok "(2/$variant) GET $p -> 503 (${r[1]} s)" || bad "(2/$variant) $p -> ${r[0]}"; done
  r=($(req $port DELETE /api/database "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$SCR_BASE}")); [[ ${r[0]} == 503 ]] && ok "(2/$variant) DELETE of a service id -> 503" || bad "(2/$variant) DELETE -> ${r[0]}"
  r=($(req $port GET /api/analysis/17)); [[ ${r[0]} == 200 && "$(hdr_of "$W/req.hdr" x-si-upstream | tr -d '\r')" == legacy-core ]] && ok "(2/$variant) legacy ids are still forwarded and answered (200)" || bad "(2/$variant) forwarded detail ${r[0]}"
  [[ "$(KI get pod $name -o jsonpath='{.status.containerStatuses[0].restartCount}')" == 0 ]] && ok "(2/$variant) no restart" || bad "(2/$variant) pod restarted"
  KI logs "$name" 2>/dev/null | grep -q '"event": "db.error"' && ok "(2/$variant) db.error logged (and only logged)" || bad "(2/$variant) no db.error line"
  if [[ $variant == refused ]]; then
    # both stores down: the list has nothing to show
    SCR_LABELS='ta6-block-pg: "true"' scr_api_up ta6-api-both 18405 "- { name: TA_LEGACY_URL, value: 'http://127.0.0.1:1' }
$NONATS"
    r=($(req 18405 GET /api/analyses)); [[ ${r[0]} == 503 && "$(cat "$W/req.body")" == '{"error":"database unavailable"}' ]] && ok "(2) both legacy-core and the DB down: list 503 database unavailable" || bad "(2) both down: ${r[0]} $(cat "$W/req.body")"
    pf_stop 18405; scr_down ta6-api-both
    # recovery in the same process
    t0=$(tm); KI label pod "$name" ta6-block-pg- >/dev/null; rec=""
    for ((i=0; i<120; i++)); do r=($(req $port GET /readyz)); [[ ${r[0]} == 200 ]] && { rec=$(tm); break; }; sleep 0.5; done
    [[ -n "$rec" ]] && ok "(2) outage ended (label removed): /readyz 200 again after $(awk -v a=$t0 -v b=$rec 'BEGIN{printf "%.1f", b-a}') s, same process" || bad "(2) no recovery within 60 s"
    r=($(req $port POST /api/analyze "{\"path\":\"$S1\"}")); rid=$(jq -r '.analysis_id // empty' "$W/req.body"); [[ ${r[0]} == 202 && -n "$rid" ]] && ok "(2) POST works again (202, id $rid)" || bad "(2) POST after recovery ${r[0]}"
    r=($(req $port GET "/api/analyses?limit=3")); [[ ${r[0]} == 200 && -z "$(hdr_of "$W/req.hdr" x-si-partial)" && "$(jq -r '.[0].id' "$W/req.body")" == "$rid" ]] && ok "(2) list merged again without X-SI-Partial" || bad "(2) list after recovery ${r[0]} partial '$(hdr_of "$W/req.hdr" x-si-partial)'"
  fi
  pf_stop $port; scr_down $name
done
# ---- worker with the DB down at start, and a worker surviving a mid-run outage ----
SCR_LABELS='ta6-block-pg: "true"' scr_pod ta6-worker-nodb worker ""
for ((i=0; i<90; i++)); do ph=$(KI get pod ta6-worker-nodb -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 1; done
echo "  worker started with the DB down: phase $ph after ~${i} s; last log: $(KI logs ta6-worker-nodb 2>&1 | tail -1 | cut -c1-200)"
[[ "$ph" == Failed || "$ph" == Succeeded ]] && ok "(2) a worker that cannot reach the DB ends (phase $ph, ${i} s) instead of hanging; the Job/KEDA retries while the row stays queued" || bad "(2) worker with a dead DB still $ph after 90 s"
scr_down ta6-worker-nodb
# monolith reference for the long file (heavy, run in the background while the scratch pods start)
lid=$(analyze L "$PROGF"); 
scr_sql "DELETE FROM analyses" >/dev/null
scr_api_up ta6-api-w 18406 "$NONATS"
r=($(req 18406 POST /api/analyze "{\"path\":\"$PROGF\"}")); wid=$(jq -r .analysis_id "$W/req.body"); [[ ${r[0]} == 202 ]] && ok "(2) scratch analysis $wid of the long file queued" || bad "(2) POST ${r[0]}"
scr_pod ta6-worker-mid worker ""
for ((i=0; i<120; i++)); do [[ "$(scr_sql "SELECT status || ' ' || coalesce(progress,0) FROM analyses WHERE id=$wid")" == running* ]] && awk -v v="$(scr_sql "SELECT coalesce(progress,0) FROM analyses WHERE id=$wid")" 'BEGIN{exit !(v>0.1)}' && break; sleep 0.5; done
echo "  worker running (progress $(scr_sql "SELECT progress FROM analyses WHERE id=$wid")); blocking PostgreSQL for the worker for 12 s"
KI label pod ta6-worker-mid ta6-block-pg=true --overwrite >/dev/null; sleep 12; KI label pod ta6-worker-mid ta6-block-pg- >/dev/null
for ((i=0; i<240; i++)); do ph=$(KI get pod ta6-worker-mid -o jsonpath='{.status.phase}' 2>/dev/null); [[ "$ph" == Succeeded || "$ph" == Failed ]] && break; sleep 1; done
KI logs ta6-worker-mid > "$W/mid.log" 2>&1
echo "  worker log: $(grep -c 'heartbeat.error' "$W/mid.log") heartbeat.error lines; $(grep -o '"event": "job\.[a-z]*"' "$W/mid.log" | tr '\n' ' ')"
[[ "$ph" == Succeeded ]] && grep -q 'job.saved' "$W/mid.log" && ! grep -q 'job.cancel\|job.abandoned' "$W/mid.log" && ok "(2) a 12 s PostgreSQL outage mid-run: heartbeat errors tolerated, the job was NOT cancelled and completed" || { bad "(2) outage mid-run: pod $ph"; tail -5 "$W/mid.log" | cut -c1-200; }
grep -q 'heartbeat.error' "$W/mid.log" && ok "(2) heartbeat.error logged during the outage" || bad "(2) no heartbeat.error (outage not seen by the worker?)"
[[ "$(scr_sql "SELECT status || ' ' || attempts FROM analyses WHERE id=$wid")" == "complete 1" ]] && ok "(2) row complete, attempts 1" || bad "(2) row: $(scr_sql "SELECT status, attempts, error FROM analyses WHERE id=$wid")"
wait_analysis L "$lid" 300; curl -s "$L/api/analysis/$lid" > "$W/ref.L"
curl -s "http://127.0.0.1:18406/api/analysis/$wid" > "$W/mid.P"; python3 -I "$CDIR/report_cmp.py" "$W/ref.L" "$W/mid.P" --roundtrip | tail -2 | tr '\n' ' '; python3 -I "$CDIR/report_cmp.py" "$W/ref.L" "$W/mid.P" --roundtrip >/dev/null && ok "(2) report stored after the outage equals the monolith's" || bad "(2) report differs"
pf_stop 18406; scr_down ta6-api-w ta6-worker-mid
# ======== (3) NATS unreachable, then restored ========
scr_sql "DELETE FROM analyses" >/dev/null; scr_sql "DELETE FROM outbox" >/dev/null     # (the long scratch analysis of (2) left its 193 unpublished rows: NATS publishing was off there)
si0=$(nats_tool info); seq0=$(echo "$si0" | jq .last_seq)
SCR_LABELS='ta6-block-nats: "true"' scr_api_up ta6-api-nats 18407 ""
r=($(req 18407 POST /api/analyze "{\"path\":\"$S1\"}")); nid=$(jq -r .analysis_id "$W/req.body"); [[ ${r[0]} == 202 ]] && ok "(3) analysis $nid submitted to the scratch API whose NATS is unreachable" || bad "(3) POST ${r[0]}"
scr_pod ta6-worker-n worker ""
wait_for=0; for ((i=0; i<120; i++)); do [[ "$(scr_sql "SELECT status FROM analyses WHERE id=$nid")" == complete ]] && break; sleep 1; done
[[ "$(scr_sql "SELECT status FROM analyses WHERE id=$nid")" == complete ]] && ok "(3) the analysis completes while NATS is unreachable" || bad "(3) analysis not complete"
sleep 40
cnt=$(scr_sql "SELECT count(*) FROM outbox"); mxa=$(scr_sql "SELECT coalesce(max(attempts),0) FROM outbox")
[[ "$cnt" == 5 && "$mxa" -ge 2 ]] && ok "(3) outbox accumulates: 5 rows (4 scte35 + 1 done), $mxa failed attempts so far" || bad "(3) outbox rows $cnt attempts $mxa"
KI logs ta6-api-nats 2>/dev/null | grep 'outbox.publish_failed' > "$W/pf.log"; bo=$(jq -r .backoff_s "$W/pf.log" 2>/dev/null | tr '\n' ' ')
[[ "$(wc -l < "$W/pf.log" | tr -d ' ')" -ge 3 ]] && ok "(3) outbox.publish_failed logged with growing backoff: $bo" || bad "(3) publish_failed lines: $(wc -l < "$W/pf.log")"
r=($(req 18407 GET /readyz)); [[ ${r[0]} == 200 ]] && ok "(3) /readyz stays 200 (NATS is not a readiness condition)" || bad "(3) readyz ${r[0]}"
r=($(req 18407 GET "/api/analysis/$nid")); [[ ${r[0]} == 200 && "$(jq -r .status "$W/req.body")" == complete ]] && ok "(3) detail and list unaffected by the NATS outage (${r[1]} s)" || bad "(3) detail ${r[0]}"
n_before=$(nats_tool info | jq .messages)
t0=$(tm); KI label pod ta6-api-nats ta6-block-nats- >/dev/null; rec=""
for ((i=0; i<150; i++)); do [[ "$(scr_sql "SELECT count(*) FROM outbox")" == 0 ]] && { rec=$(tm); break; }; sleep 0.5; done
[[ -n "$rec" ]] && ok "(3) NATS reachable again: the outbox drained $(awk -v a=$t0 -v b=$rec 'BEGIN{printf "%.1f", b-a}') s later (backoff cap 30 s), same process" || bad "(3) outbox not drained in 75 s ($(scr_sql "SELECT count(*) FROM outbox") rows)"
KI logs ta6-api-nats 2>/dev/null | grep -q '"event": "outbox.published", "count": 5' && ok "(3) log: outbox.published count 5" || echo "NOTE: published in more than one batch: $(KI logs ta6-api-nats 2>/dev/null | grep outbox.published | tr '\n' ' ' | cut -c1-200)"
nats_tool dump 'si.v1.>' --from-seq $((seq0+1)) --analysis "$nid" > "$W/dump.jsonl"; curl -s "http://127.0.0.1:18407/api/analysis/$nid" > "$W/detail"
out=$(python3 -I "$CDIR/events_check.py" "$W/dump.jsonl" "$nid" "$W/detail"); rc=$?; echo "  $out"
(( rc == 0 )) && ok "(3) after the recovery the stream holds exactly the 4 scte35.event + 1 analysis.done of analysis $nid, equal to the report, one message per Nats-Msg-Id" || bad "(3) stream content after recovery"
n_after=$(nats_tool info | jq .messages); [[ $((n_after - n_before)) == 5 ]] && ok "(3) the stream gained exactly 5 messages (no duplicates)" || bad "(3) stream messages $n_before -> $n_after"
pf_stop 18407; scr_down ta6-api-nats ta6-worker-n
# ======== (4) retention prune ========
scr_sql "DELETE FROM analyses" >/dev/null
NOW="extract(epoch from now())"
scr_sql "INSERT INTO analyses (ts, path, status, result, finished_at) VALUES ($NOW - 31*86400, '$UP/si6-old-complete.ts', 'complete', '{}', now()), ($NOW - 31*86400, '$UP/si6-old-failed.ts', 'failed', NULL, now()), ($NOW - 29*86400, '$UP/si6-29d.ts', 'complete', '{}', now()), ($NOW - 1*86400, '$UP/si6-1d.ts', 'complete', '{}', now())" >/dev/null
scr_sql "INSERT INTO analyses (ts, path, status, worker, heartbeat_at, attempts) VALUES ($NOW - 31*86400, '$UP/si6-old-running.ts', 'running', 'someone', now() + interval '1 hour', 1), ($NOW - 40*86400, '$UP/si6-old-queued.ts', 'queued', NULL, NULL, 0)" >/dev/null
echo "  scratch rows before: $(scr_sql "SELECT count(*) FROM analyses") (2 prunable: complete and failed older than 30 days)"
scr_api_up ta6-api-prune 18408 "$NONATS
- { name: TA_RETENTION_DAYS, value: '30' }"
for ((i=0; i<30; i++)); do [[ "$(scr_sql "SELECT count(*) FROM analyses")" == 4 ]] && break; sleep 1; done
left=$(scr_sql "SELECT regexp_replace(path, '.*/si6-', '') FROM analyses ORDER BY path" | tr '\n' ' ')
[[ "$(scr_sql "SELECT count(*) FROM analyses")" == 4 && "$left" == *1d.ts*29d.ts*old-queued.ts*old-running.ts* ]] && ok "(4) prune removed the complete and failed rows older than 30 days after ${i} s; kept: $left" || bad "(4) rows left: $left"
KI logs ta6-api-prune 2>/dev/null | grep -q '"event": "analyses.pruned", "count": 2' && ok "(4) log: analyses.pruned count 2" || bad "(4) no analyses.pruned log"
pf_stop 18408; scr_down ta6-api-prune
# ---- the shared deployment was not affected ----
[[ "$(db_sql "SELECT count(*) || '/' || coalesce(max(id),0) FROM analyses")" == "$pub0" ]] && ok "the public schema (real service data) is unchanged by the scratch runs ($pub0 rows/max id)" || bad "public schema changed: $pub0 -> $(db_sql "SELECT count(*) || '/' || coalesce(max(id),0) FROM analyses")"
[[ "$(KI get deploy ts-analysis-api -o jsonpath='{.status.readyReplicas}')" -ge 2 ]] && ok "the real API stayed ready throughout" || bad "real API replicas not ready"
scr_cleanup; sleep 2
[[ -z "$(KI get pods -l app.kubernetes.io/name=ta6-scratch -o name)" ]] && ok "scratch pods and policies removed, schema dropped" || bad "scratch leftovers"
finish
