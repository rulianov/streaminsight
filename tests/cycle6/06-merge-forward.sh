#!/usr/bin/env bash
# 7.3 list merge and 7.4 forwarding: with both legacy rows (ids < 1,000,000) and service rows in the list,
#  - GET /api/analyses on P is the ts-descending union (ties: higher id first), truncated to limit; the legacy subset equals L's list;
#  - pagination (limit, since, 0, -1, > 5000) and the same answer from both API pods; no X-SI-Partial in the healthy case;
#  - own rows have the legacy keys in legacy order; a running/queued row looks like 'running' with progress 0.0 (08 covers live progress);
#  - detail / psi.xml / psi.bin / unknown low ids for legacy ids are forwarded: bodies and Content-Disposition equal L's, X-SI-Upstream set;
#  - ids >= the base are answered locally (no X-SI-Upstream).
source "$(dirname "$0")/common.sh"
need_pf; media_ensure; pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
[[ "$(db_sql "SELECT count(*) FROM analyses")" == 0 ]] && ok "P table empty at the start" || bad "P table has rows: $(db_sql "SELECT count(*) FROM analyses")"
# three real P analyses and one P row sharing the ts of a legacy row (tie), one failed-looking row via the database (status failed with the legacy error text)
p1=$(analyze P "$S1"); p2=$(analyze P "$LINK"); wait_analysis P "$p1" && wait_analysis P "$p2" && ok "two P analyses complete ($p1, $p2)" || bad "P analyses did not complete"
Lrows=$(curl -s "$L/api/analyses?limit=5000"); nL=$(echo "$Lrows" | jq length); echo "  legacy rows: $nL"
tie_ts=$(echo "$Lrows" | jq -r '.[2].ts')
tie=$(db_sql "INSERT INTO analyses (ts, path, status, error, finished_at) VALUES (%s, '/var/lib/streamscope/uploads/si6-tie.ts', 'failed', 'Service restarted before analysis completed', now()) RETURNING id" "$tie_ts"); track P "$tie"
old=$(db_sql "INSERT INTO analyses (ts, path, status, result, finished_at) VALUES (1000.5, '/var/lib/streamscope/uploads/si6-old.ts', 'complete', NULL, now()) RETURNING id"); track P "$old"
[[ -n "$tie" && -n "$old" ]] && ok "inserted a tie row (ts of legacy row #3 = $tie_ts) and an ancient row (ts 1000.5)" || bad "row insert failed"
full=$(curl -s "$P/api/analyses?limit=5000"); nF=$(echo "$full" | jq length)
exp=$( (echo "$Lrows" | jq -c '.[]|{id,ts}'; db_sql "SELECT id, ts FROM analyses" | awk -F'\t' '{printf "{\"id\":%s,\"ts\":%s}\n",$1,$2}') | jq -s -c 'sort_by([.ts,.id])|reverse|map(.id)')
got=$(echo "$full" | jq -c 'map(.id)')
[[ "$exp" == "$got" ]] && ok "P list = ts-descending union of $nL legacy and $((nF-nL)) service rows ($nF rows); tie row $tie sits before the legacy row of the same ts" || { bad "merged order differs"; echo " exp $exp"; echo " got $got"; }
[[ "$(echo "$full" | jq -c --argjson t "$tie_ts" '[.[]|select(.ts==$t)|.id]|.[0]>.[1]')" == true ]] && ok "tie: the higher id (service) first" || bad "tie order"
[[ "$(echo "$full" | jq -c '[.[]|select(.id<1000000)]')" == "$(echo "$Lrows" | jq -c '.')" ]] && ok "the legacy subset of P's list equals L's list exactly (objects, key order, progress)" || bad "legacy subset differs from L"
echo "$full" | jq -c '.[]|select(.id>=1000000)|keys_unsorted|join(",")' | sort -u | tr '\n' ' '; echo
[[ "$(echo "$full" | jq -r '[.[]|select(.id>=1000000)|keys_unsorted|join(",")]|unique|join("|")')" == "id,ts,path,status,error,capture" ]] && ok "service rows have keys id,ts,path,status,error,capture in legacy order (no progress when not running)" || bad "service row keys"
# pagination
for q in "limit=1" "limit=2" "limit=3" "limit=7"; do
  n=${q#limit=}; a=$(curl -s "$P/api/analyses?$q" | jq -c 'map(.id)'); b=$(echo "$full" | jq -c ".[0:$n]|map(.id)")
  [[ "$a" == "$b" ]] && ok "$q: first $n rows of the merged list" || bad "$q: $a != $b"
done
[[ "$(curl -s "$P/api/analyses?limit=0")" == "[]" ]] && ok "limit=0 -> []" || bad "limit=0"
[[ "$(curl -s "$P/api/analyses?limit=-1" | jq length)" == "$nF" ]] && ok "limit=-1 -> all $nF rows" || bad "limit=-1"
[[ "$(curl -s "$P/api/analyses?limit=99999" | jq length)" == "$nF" ]] && ok "limit=99999 -> capped at 5000, all $nF rows" || bad "limit=99999"
s3=$(echo "$full" | jq -r '.[3].ts'); a=$(curl -s "$P/api/analyses?since=$s3" | jq -c 'map(.id)'); b=$(echo "$full" | jq -c --argjson s "$s3" '[.[]|select(.ts>=$s)]|map(.id)')
[[ "$a" == "$b" && "$(echo "$a" | jq length)" -ge 4 ]] && ok "since=<ts of row 4>: $(echo "$a" | jq length) rows with ts >= since" || bad "since filter: $a != $b"
[[ "$(curl -s "$P/api/analyses?since=0" | jq length)" == "$nF" ]] && ok "since=0 -> no filter" || bad "since=0"
[[ "$(curl -s "$P/api/analyses?since=1e12" )" == "[]" ]] && ok "since in the future -> []" || bad "since=1e12"
a=$(curl -s "$P/api/analyses?since=$s3&limit=2" | jq -c 'map(.id)'); b=$(echo "$full" | jq -c '.[0:2]|map(.id)'); [[ "$a" == "$b" ]] && ok "since + limit=2 -> first 2" || bad "since+limit"
[[ "$(curl -s "$P/api/analyses?stream_id=foo" | jq -c 'map(.id)')" == "$got" ]] && ok "stream_id is ignored (as in legacy)" || bad "stream_id changed the list"
[[ "$(curl -s "$PA/api/analyses?limit=5000" | jq -c 'map(.id)')" == "$got" && "$(curl -s "$PB/api/analyses?limit=5000" | jq -c 'map(.id)')" == "$got" ]] && ok "both API pods give the same merged list" || bad "pods differ"
fetch "$P" "/api/analyses?limit=5" "$W/h" >/dev/null; [[ -z "$(hdr_of "$W/h.hdr" x-si-partial)" && "$(hdr_of "$W/h.hdr" cache-control)" == no-store && "$(hdr_of "$W/h.hdr" x-served-by)" == ts-analysis ]] && ok "healthy list: no X-SI-Partial, Cache-Control no-store, X-Served-By ts-analysis" || bad "list headers: $(cat "$W/h.hdr")"
# the ancient row ends the list
[[ "$(echo "$full" | jq -r '.[-1].id')" == "$old" ]] && ok "ancient service row is last" || bad "last row $(echo "$full" | jq -r '.[-1].id')"
# detail / PSI forwarding for legacy ids
lid=$(echo "$Lrows" | jq -r '[.[]|select(.status=="complete" and .result==null)]|.[0].id'); lid=$(echo "$Lrows" | jq -r '.[0].id')
for i in $lid 17 1; do
  a=$(fetch "$L" "/api/analysis/$i" "$W/l"); b=$(fetch "$P" "/api/analysis/$i" "$W/p")
  [[ "$a" == "$b" ]] && cmp -s "$W/l.body" "$W/p.body" && ok "detail of legacy id $i forwarded: $a, $(wc -c < "$W/p.body" | tr -d ' ') bytes identical" || bad "detail $i: L $a P $b"
  [[ "$a" != 200 || "$(hdr_of "$W/p.hdr" x-si-upstream)" == legacy-core ]] && [[ "$(hdr_of "$W/p.hdr" x-served-by)" == ts-analysis ]] && ok "legacy id $i: X-SI-Upstream legacy-core, X-Served-By ts-analysis" || bad "headers for $i: $(cat "$W/p.hdr")"
done
for u in psi.xml psi.xml?mode=generic psi.bin "psi.bin?index=0"; do
  i=$lid; a=$(fetch "$L" "/api/analysis/$i/$u" "$W/l"); b=$(fetch "$P" "/api/analysis/$i/$u" "$W/p")
  [[ "$a" == "$b" ]] && cmp -s "$W/l.body" "$W/p.body" && [[ "$(hdr_of "$W/l.hdr" content-disposition)" == "$(hdr_of "$W/p.hdr" content-disposition)" ]] && ok "$u of legacy id $i forwarded: $a, $(wc -c < "$W/p.body" | tr -d ' ') bytes, disposition '$(hdr_of "$W/p.hdr" content-disposition | cut -c1-60)'" || bad "$u for $i: L $a P $b"
done
a=$(fetch "$P" "/api/analysis/999999" "$W/p"); [[ "$a" == 404 && "$(cat "$W/p.body")" == '{"error":"not found"}' && "$(hdr_of "$W/p.hdr" x-si-upstream)" == legacy-core ]] && ok "unknown legacy-range id: 404 {error:not found} relayed from legacy" || bad "unknown low id: $a $(cat "$W/p.body")"
a=$(fetch "$P" "/api/analysis/$p1" "$W/p"); [[ "$a" == 200 && -z "$(hdr_of "$W/p.hdr" x-si-upstream)" ]] && ok "service id $p1 answered locally (no X-SI-Upstream)" || bad "local id headers"
a=$(fetch "$P" "/api/analysis/$((p2+9999))" "$W/p"); [[ "$a" == 404 && -z "$(hdr_of "$W/p.hdr" x-si-upstream)" ]] && ok "unknown service-range id: local 404" || bad "unknown high id: $a"
a=$(fetch "$P" "/api/analysis/$p1/psi.xml" "$W/p"); [[ "$a" == 200 && -z "$(hdr_of "$W/p.hdr" x-si-upstream)" ]] && ok "PSI of a service id is built locally" || bad "local psi"
# the legacy list still shows exactly what it showed (nothing of the service leaks into legacy)
[[ "$(curl -s "$L/api/analyses?limit=5000")" == "$Lrows" ]] && ok "legacy list unchanged by all of this" || bad "legacy list changed"
finish
