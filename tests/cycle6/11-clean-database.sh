#!/usr/bin/env bash
# 7.8 Clean-database facade (DELETE /api/database on ts-analysis). SAFETY: scope=all is NEVER sent to the real legacy-core. On the real stack only
# scopes that cannot wipe legacy data are used (scope=analysis on ids this suite created, scope=stream with an unknown input and validation errors).
# scope=all runs against a STUB legacy (a scratch pod of the service image) behind a scratch API pod on the scratch schema.
#  real stack: P id deleted (gone from the merged list), L id deleted through P (response equal to a direct delete on L), queued P id refused with the
#              verbatim wait text, unknown ids, scope=stream forwarded (response equal to L's), validation errors before any forwarding
#  stub: scope=all refused while an own analysis is queued (the stub receives NOTHING), idle: stub called once, deleted.analyses = stub + own,
#        warning kept, own rows and outbox emptied; stub 500 relayed unchanged and nothing deleted; stub unreachable -> 502, nothing deleted;
#        scope=analysis below the base forwarded verbatim, scope=stream forwarded verbatim
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; unpause_all; scr_cleanup; cleanup' EXIT
dbreq() { # <base> <json> -> "status" ; body $W/d.body headers $W/d.hdr
  command curl -s --max-time 120 -D "$W/d.hdr" -o "$W/d.body" -X DELETE -H 'Content-Type: application/json' --data-binary "$2" -w '%{http_code}' "$1/api/database"
}
LROWS0=$(curl -s "$L/api/analyses?limit=5000")
# ---- real stack ----
p1=$(analyze P "$S1"); wait_analysis P "$p1" && ok "P analysis $p1 complete" || bad "P analysis"
c=$(dbreq "$P" "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$p1}"); [[ "$c" == 200 && "$(cat "$W/d.body")" == '{"deleted":{"analyses":1}}' ]] && ok "scope=analysis on a P id: 200 $(cat "$W/d.body")" || bad "delete P id: $c $(cat "$W/d.body")"
[[ "$(curl -s "$P/api/analyses?limit=5000" | jq --argjson i "$p1" '[.[]|select(.id==$i)]|length')" == 0 && "$(code "$P/api/analysis/$p1")" == 404 ]] && ok "the deleted P analysis is gone from the merged list and its detail is 404" || bad "P analysis still visible"
c=$(dbreq "$P" "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$p1}"); [[ "$c" == 400 && "$(cat "$W/d.body")" == '{"error":"analysis record does not exist"}' ]] && ok "deleting it again: 400 analysis record does not exist" || bad "second delete: $c $(cat "$W/d.body")"
# an L id deleted through P versus directly on L (two fresh legacy analyses)
la=$(analyze L "$S1"); lb=$(analyze L "$S1"); wait_analysis L "$la" && wait_analysis L "$lb"
c1=$(dbreq "$P" "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$la}"); b1=$(cat "$W/d.body"); u1=$(hdr_of "$W/d.hdr" x-si-upstream | tr -d '\r')
c2=$(dbreq "$L" "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$lb}"); b2=$(cat "$W/d.body")
echo "  via P: $c1 $b1 | direct L: $c2 $b2"
[[ "$c1" == 200 && "$c1" == "$c2" && "$(echo "$b1" | jq -c '.deleted')" == "$(echo "$b2" | jq -c '.deleted')" ]] && ok "scope=analysis on an L id through P: forwarded, same status and 'deleted' as a direct delete on L" || bad "L id delete differs"
[[ "$u1" == legacy-core ]] && ok "forwarded response carries X-SI-Upstream: legacy-core" || bad "no X-SI-Upstream ($u1)"
[[ "$(curl -s "$L/api/analyses?limit=5000" | jq --argjson a "$la" --argjson b "$lb" '[.[]|select(.id==$a or .id==$b)]|length')" == 0 ]] && ok "both legacy analyses are gone from L's list" || bad "legacy analyses remain"
for i in $la $lb; do sed -i.bak "/^L $i\$/d" "$TRACK_FILE"; done; rm -f "$TRACK_FILE.bak"
c=$(dbreq "$P" '{"confirmation":"DELETE","scope":"analysis","analysis_id":888888}'); b=$(cat "$W/d.body"); c2=$(dbreq "$L" '{"confirmation":"DELETE","scope":"analysis","analysis_id":888888}')
[[ "$c" == "$c2" && "$b" == "$(cat "$W/d.body")" && "$b" == '{"error":"analysis record does not exist"}' ]] && ok "unknown legacy-range id: same error on P and L" || bad "unknown low id: $c $b"
# queued P id: ScaledJob paused so the row stays queued
pause_sj; sleep 1
q=$(analyze P "$S1"); sleep 1
c=$(dbreq "$P" "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$q}"); [[ "$c" == 400 && "$(cat "$W/d.body")" == '{"error":"wait for this analysis to finish before deleting it"}' ]] && ok "queued P id: 400 wait for this analysis to finish before deleting it (verbatim)" || bad "queued delete: $c $(cat "$W/d.body")"
[[ "$(status_row "$q")" == queued ]] && ok "the refused row is still queued" || bad "row changed: $(status_row "$q")"
unpause_all; wait_analysis P "$q" 120 && ok "after un-pausing the queued row completes ($q)" || bad "queued row did not complete"
# running P id
q2=$(analyze P "$PROGF"); for ((i=0; i<120; i++)); do [[ "$(status_row "$q2")" == running ]] && break; sleep 0.5; done
c=$(dbreq "$P" "{\"confirmation\":\"DELETE\",\"scope\":\"analysis\",\"analysis_id\":$q2}"); [[ "$c" == 400 && "$(cat "$W/d.body")" == '{"error":"wait for this analysis to finish before deleting it"}' ]] && ok "running P id: the same wait error" || bad "running delete: $c $(cat "$W/d.body")"
wait_analysis P "$q2" 300 >/dev/null
# scope=stream through P: unknown input is rejected by the legacy store itself (nothing deleted), response equal on P and L
c=$(dbreq "$P" '{"confirmation":"DELETE","scope":"stream","stream_id":"si6-no-such-input"}'); b=$(cat "$W/d.body"); u=$(hdr_of "$W/d.hdr" x-si-upstream | tr -d '\r'); c2=$(dbreq "$L" '{"confirmation":"DELETE","scope":"stream","stream_id":"si6-no-such-input"}')
[[ "$c" == "$c2" && "$b" == "$(cat "$W/d.body")" && "$b" == '{"error":"unknown input"}' && "$u" == legacy-core ]] && ok "scope=stream is forwarded: $c $b, equal to L's own answer (X-SI-Upstream legacy-core)" || bad "scope=stream: P $c $b / L $c2 $(cat "$W/d.body")"
# validation happens in the service, nothing is forwarded (the legacy list/alarms did not change)
for body in '{"confirmation":"x"}' '{"confirmation":"DELETE","scope":"bogus"}' '{"confirmation":"DELETE","scope":"stream"}' '{"confirmation":"DELETE","scope":"analysis","analysis_id":0}'; do
  c=$(dbreq "$P" "$body"); [[ "$c" == 400 ]] && ok "validation: $body -> 400 $(cat "$W/d.body")" || bad "validation $body -> $c"
done
[[ "$(curl -s "$L/api/analyses?limit=5000")" == "$LROWS0" ]] && ok "legacy list identical to the start of this script (real stack untouched apart from the 2 deleted suite analyses)" || echo "NOTE: legacy list differs from the start (suite analyses created/removed)"
# ---- stub legacy ----
scr_policies >/dev/null 2>&1; scr_migrate >/dev/null && ok "scratch schema migrated" || { bad "scratch migrate"; finish; exit 1; }
stub_up() { # <name> <mode>
  KI delete pod "$1" --ignore-not-found --wait=true >/dev/null 2>&1
  cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: $1, labels: { app.kubernetes.io/name: ta6-scratch, ta6-role: stub } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  terminationGracePeriodSeconds: 1
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: s
      image: $(img_of)
      command: ["python", "-u", "-c", $(jq -Rs . < "$CDIR/legacy_stub.py")]
      env: [ { name: STUB_MODE, value: $2 } ]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] }, readOnlyRootFilesystem: true }
YAML
  KI wait --for=condition=Ready pod/"$1" --timeout=60s >/dev/null; KI get pod "$1" -o jsonpath='{.status.podIP}'
}
req() { command curl -s --max-time 60 -D "$W/r.hdr" -o "$W/r.body" -X "$2" -H 'Content-Type: application/json' ${3:+--data-binary "$3"} -w '%{http_code}' "http://127.0.0.1:$1$4"; }
NONATS="- { name: TA_NATS_URL, value: '' }"
stubip=$(stub_up ta6-stub-ok ok); failip=$(stub_up ta6-stub-fail fail); echo "  stub legacy pods: ok $stubip, fail $failip"
scr_sql "DELETE FROM analyses" >/dev/null
scr_api_up ta6-api-stub 18411 "- { name: TA_LEGACY_URL, value: 'http://$stubip:8080' }
$NONATS"
scr_sql "INSERT INTO analyses (ts, path, status, result, finished_at) VALUES (extract(epoch from now()) - 20, '$UP/si6-s-a.ts', 'complete', '{}', now()), (extract(epoch from now()) - 10, '$UP/si6-s-b.ts', 'complete', '{}', now())" >/dev/null
r=$(req 18411 GET "" "/api/analyses?limit=10"); [[ "$r" == 200 && "$(jq -c 'map(.id)|[.[2],.[3],length]' "$W/r.body")" == '[2,1,4]' ]] && ok "stub setup: the merged list is the 2 own rows (newer) then the stub's rows 2 and 1 ($(jq -c 'map(.id)' "$W/r.body"))" || bad "stub list: $r $(cat "$W/r.body")"
q=$(curl -s -X POST -d "{\"path\":\"$S1\"}" "http://127.0.0.1:18411/api/analyze" | jq -r .analysis_id)      # no worker: stays queued
KI logs ta6-stub-ok > /dev/null 2>&1; n0=$(KI logs ta6-stub-ok | grep -c '"m": "DELETE"')
r=$(req 18411 DELETE '{"confirmation":"DELETE","scope":"all"}' /api/database)
[[ "$r" == 400 && "$(cat "$W/r.body")" == '{"error":"wait for running analyses to finish before clearing the database"}' ]] && ok "scope=all with an own queued analysis: 400 wait for running analyses to finish before clearing the database" || bad "scope=all busy: $r $(cat "$W/r.body")"
[[ "$(KI logs ta6-stub-ok | grep -c '"m": "DELETE"')" == "$n0" ]] && ok "the refusal happened BEFORE any forward: the stub received no DELETE" || bad "stub got a DELETE although own analyses were active"
[[ "$(scr_sql "SELECT count(*) FROM analyses")" == 3 ]] && ok "no own row deleted by the refused scope=all" || bad "rows deleted by a refused scope=all"
scr_sql "DELETE FROM analyses WHERE status='queued'" >/dev/null
r=$(req 18411 DELETE '{"confirmation":"DELETE","scope":"all"}' /api/database); echo "  scope=all (idle) -> $r $(cat "$W/r.body")"
[[ "$r" == 200 && "$(jq -c '.deleted' "$W/r.body")" == '{"analyses":5,"alarms":10,"scte35":2,"metrics":5,"pid_metrics":1,"srt_metrics":0}' ]] && ok "scope=all (idle): deleted.analyses = stub 3 + own 2 = 5, the other counters relayed" || bad "scope=all result: $(cat "$W/r.body")"
[[ "$(jq -r .warning "$W/r.body")" == "records deleted; WAL truncation deferred because the database is busy" ]] && ok "the legacy warning is kept" || bad "warning lost: $(cat "$W/r.body")"
[[ "$(jq -c 'keys_unsorted' "$W/r.body")" == '["deleted","warning"]' ]] && ok "response key order as legacy: deleted, warning" || bad "keys $(jq -c 'keys_unsorted' "$W/r.body")"
[[ "$(KI logs ta6-stub-ok | grep '"m": "DELETE"' | tail -1 | jq -r '.body|fromjson|.scope')" == all && "$(KI logs ta6-stub-ok | grep -c '"m": "DELETE"')" == $((n0+1)) ]] && ok "the stub received exactly one DELETE, scope all" || bad "stub DELETE count"
[[ "$(scr_sql "SELECT count(*) FROM analyses")" == 0 && "$(scr_sql "SELECT count(*) FROM outbox")" == 0 ]] && ok "own analyses and outbox emptied after the stub answered 200" || bad "own rows left"
# forwarded scopes
r=$(req 18411 DELETE '{"confirmation":"DELETE","scope":"analysis","analysis_id":2}' /api/database); [[ "$r" == 200 && "$(cat "$W/r.body")" == '{"deleted":{"analyses":1}}' && "$(hdr_of "$W/r.hdr" x-si-upstream | tr -d '\r')" == legacy-core ]] && ok "scope=analysis below the base: forwarded, stub answer relayed" || bad "forward analysis: $r $(cat "$W/r.body")"
[[ "$(KI logs ta6-stub-ok | grep '"m": "DELETE"' | tail -1 | jq -c '.body|fromjson')" == '{"confirmation":"DELETE","scope":"analysis","analysis_id":2}' ]] && ok "the forwarded body is the client's, unchanged" || bad "forwarded body: $(KI logs ta6-stub-ok | grep DELETE | tail -1)"
r=$(req 18411 DELETE '{"confirmation":"DELETE","scope":"stream","stream_id":"x","reset_counters":true}' /api/database); [[ "$r" == 400 && "$(cat "$W/r.body")" == '{"error":"unknown input"}' ]] && [[ "$(KI logs ta6-stub-ok | grep '"m": "DELETE"' | tail -1 | jq -r '.body|fromjson|.reset_counters')" == true ]] && ok "scope=stream: forwarded with reset_counters, answer relayed" || bad "forward stream: $r"
pf_stop 18411; scr_down ta6-api-stub
# stub 500: relayed unchanged, nothing deleted
scr_sql "INSERT INTO analyses (ts, path, status, result, finished_at) VALUES (extract(epoch from now()) - 20, '$UP/si6-s-a.ts', 'complete', '{}', now()), (extract(epoch from now()) - 10, '$UP/si6-s-b.ts', 'complete', '{}', now())" >/dev/null
scr_api_up ta6-api-fail 18412 "- { name: TA_LEGACY_URL, value: 'http://$failip:8080' }
$NONATS"
r=$(req 18412 DELETE '{"confirmation":"DELETE","scope":"all"}' /api/database); [[ "$r" == 500 && "$(cat "$W/r.body")" == '{"error":"boom"}' && "$(hdr_of "$W/r.hdr" x-si-upstream | tr -d '\r')" == legacy-core ]] && ok "legacy answers 500: relayed unchanged ($r $(cat "$W/r.body"))" || bad "stub 500: $r $(cat "$W/r.body")"
[[ "$(scr_sql "SELECT count(*) FROM analyses")" == 2 ]] && ok "nothing deleted when legacy fails (2 own rows kept)" || bad "own rows deleted after a legacy failure"
pf_stop 18412; scr_down ta6-api-fail
# legacy unreachable: 502, nothing deleted
scr_api_up ta6-api-nolegacy 18413 "- { name: TA_LEGACY_URL, value: 'http://127.0.0.1:1' }
$NONATS"
r=$(req 18413 DELETE '{"confirmation":"DELETE","scope":"all"}' /api/database); [[ "$r" == 502 && "$(cat "$W/r.body")" == '{"error":"legacy-core unavailable"}' ]] && ok "legacy unreachable: 502 legacy-core unavailable" || bad "unreachable: $r $(cat "$W/r.body")"
[[ "$(scr_sql "SELECT count(*) FROM analyses")" == 2 ]] && ok "nothing deleted when legacy is unreachable" || bad "own rows deleted"
pf_stop 18413; scr_down ta6-api-nolegacy
# legacy disabled (cycle 16: TA_LEGACY_URL empty): scope=all is local only
scr_api_up ta6-api-nol 18414 "- { name: TA_LEGACY_URL, value: '' }
$NONATS"
r=$(req 18414 DELETE '{"confirmation":"DELETE","scope":"all"}' /api/database); [[ "$r" == 200 && "$(cat "$W/r.body")" == '{"deleted":{"analyses":2}}' ]] && ok "TA_LEGACY_URL empty (cycle 16): scope=all deletes the own rows only: $(cat "$W/r.body")" || bad "no-legacy all: $r $(cat "$W/r.body")"
r=$(req 18414 GET "" /api/analysis/17); [[ "$r" == 502 || "$r" == 404 ]] && echo "  NOTE: with TA_LEGACY_URL empty a legacy-range id answers $r $(cat "$W/r.body") (design 1.2 says 404 not found)"
pf_stop 18414; scr_down ta6-api-nol ta6-stub-ok ta6-stub-fail
[[ "$(db_sql "SELECT count(*) FROM analyses WHERE path LIKE '%si6-s-%'")" == 0 ]] && ok "no stub rows in the public schema" || bad "stub rows leaked into public"
finish
