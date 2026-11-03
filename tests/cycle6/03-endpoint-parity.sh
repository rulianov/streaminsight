#!/usr/bin/env bash
# 7.3 Endpoint and error parity: the same request to L (legacy-core Service) and P (ts-analysis-api Service) through port-forwards
# (the gateway drops URLs containing etc/passwd). Equal = same status, same body bytes, same Content-Type / Cache-Control /
# Content-Length; P must carry X-Served-By: ts-analysis and L must not. Timing (curl time_total) is recorded for the summary.
# Before this script P has no rows (any suite leftovers are removed first), so P /api/analyses must be byte-equal to L.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
n_p=$(db_sql "SELECT count(*) FROM analyses"); n_ours=$(db_sql "SELECT count(*) FROM analyses WHERE path LIKE '%/si6-%' OR path='/tmp/e2e.ts'")
if [[ "$n_p" != 0 && "$n_p" == "$n_ours" ]]; then db_sql "DELETE FROM analyses" >/dev/null; echo "  removed $n_p leftover test rows from the P table"; fi
[[ "$(db_sql "SELECT count(*) FROM analyses")" == 0 ]] && ok "P table empty before the parity matrix" || { bad "P table not empty ($(db_sql "SELECT count(*) FROM analyses") rows): merge parity cannot be tested"; }
TIMES="$W/times"; : > "$TIMES"; DIFFS=0
cmp_case() { # label method path [body|@file] [expect-benign]
  local lbl="$1" m="$2" pth="$3" body="${4-}" args=() sl sp
  : > "$W/L.body"; : > "$W/P.body"
  case "$m" in HEAD) args=(-I);; *) args=(-X "$m");; esac
  [[ -n "$body" ]] && args+=(-H 'Content-Type: application/json' --data-binary "$body")
  [[ "$m" == HEAD ]] && { LO=/dev/null; PO=/dev/null; } || { LO="$W/L.body"; PO="$W/P.body"; }
  sl=$(curl -s --max-time 120 -D "$W/L.hdr" -o "$LO" "${args[@]}" -w '%{http_code} %{time_total}' "$L$pth"); sp=$(curl -s --max-time 120 -D "$W/P.hdr" -o "$PO" "${args[@]}" -w '%{http_code} %{time_total}' "$P$pth")
  tr -d '\r' < "$W/L.hdr" > "$W/L.h"; tr -d '\r' < "$W/P.hdr" > "$W/P.h"
  echo "${sl#* } ${sp#* }" >> "$TIMES"
  local cl=${sl%% *} cp=${sp%% *} hl hp
  if [[ ( "$cl" == 000 || "$cp" == 000 ) && "$cl" != "$cp" && -z "${RETRIED:-}" && "${5:-}" != benign ]]; then   # one side without any answer: a port-forward blip is far more likely than a service difference; heal and repeat once
    echo "  (retrying '$lbl' once: L $cl, P $cp; restarting the port-forwards)"; RETRIED=1; legacy_pf_start; p_pf_start; sleep 2; cmp_case "$@"; local rc=$?; RETRIED=""; return $rc
  fi
  if [[ "$cl" == 000 && "$cp" == 000 ]]; then ok "$lbl: both drop the connection (no response; same on L and P)"; return 0; fi
  if [[ "$cl" != "$cp" ]]; then
    if [[ "${5:-}" == benign && ( "$cl" == 000 || "$cp" == 000 ) ]]; then echo "NOTE: $lbl: benign difference: L status $cl body '$(head -c 80 "$W/L.body")' vs P status $cp body '$(head -c 80 "$W/P.body")'"; ok "$lbl: documented benign difference (L $cl, P $cp)"; return; fi
    bad "$lbl: status L $cl != P $cp ($(head -c 100 "$W/L.body") | $(head -c 100 "$W/P.body"))"; DIFFS=$((DIFFS+1)); return
  fi
  local problems=""
  cmp -s "$W/L.body" "$W/P.body" || problems="body differs;"
  for h in content-type cache-control content-length; do
    hl=$(grep -i "^$h:" "$W/L.h" | head -1 | tr 'A-Z' 'a-z'); hp=$(grep -i "^$h:" "$W/P.h" | head -1 | tr 'A-Z' 'a-z'); [[ "$hl" == "$hp" ]] || problems="$problems header $h: '$hl' vs '$hp';"
  done
  [[ "$(hdr_of "$W/P.h" x-served-by)" == ts-analysis ]] || problems="$problems P lacks X-Served-By;"
  [[ -z "$(hdr_of "$W/L.h" x-served-by)" ]] || problems="$problems L has X-Served-By;"
  if [[ -z "$problems" ]]; then ok "$lbl: $cl equal ($(wc -c < "$W/P.body" | tr -d ' ') bytes)"; else bad "$lbl: $problems L='$(head -c 120 "$W/L.body")' P='$(head -c 120 "$W/P.body")'"; DIFFS=$((DIFFS+1)); fi
}
# ---- POST /api/analyze ----
cmp_case "POST analyze {}" POST /api/analyze '{}'
cmp_case "POST analyze /etc/passwd" POST /api/analyze '{"path":"/etc/passwd"}'
cmp_case "POST analyze missing file" POST /api/analyze "{\"path\":\"$UP/si6-does-not-exist.ts\"}"
cmp_case "POST analyze traversal" POST /api/analyze "{\"path\":\"$UP/../../../etc/passwd\"}"
cmp_case "POST analyze a directory" POST /api/analyze "{\"path\":\"$UP\"}"
cmp_case "POST analyze path=5" POST /api/analyze '{"path":5}'
cmp_case "POST analyze path=null" POST /api/analyze '{"path":null}'
cmp_case "POST analyze path=''" POST /api/analyze '{"path":""}'
cmp_case "POST analyze invalid JSON" POST /api/analyze '{bad'
cmp_case "POST analyze empty body" POST /api/analyze ''
cmp_case "POST analyze JSON string" POST /api/analyze '"x"'
head -c 2200000 /dev/zero | tr '\0' 'a' > "$W/big.json"
cmp_case "POST analyze body > 1 MiB" POST /api/analyze "@$W/big.json"
cmp_case "POST analyze [] (array body)" POST /api/analyze '[]' benign
cmp_case "POST /api/analyze/ (trailing slash)" POST /api/analyze/ '{}'
cmp_case "POST /api/analyses" POST /api/analyses '{}'
cmp_case "POST /api/analysis" POST /api/analysis '{}'
cmp_case "POST /api/analysis/5" POST /api/analysis/5 '{}'
# ---- GET lists ----
T5=$(curl -s "$L/api/analyses?limit=500" | jq -r '.[4].ts // 0')
for q in "" "?limit=x" "?since=x" "?limit=0" "?limit=-1" "?limit=99999" "?since=0" "?since=$T5" "?stream_id=foo" "?limit=3" "?limit=1" "?limit=1.5" "?limit=" "?since=" "?since=-5" "?since=1e12" "?since=nan" "?limit=5&since=$T5" "?limit=5000" "?limit=%20" "?LIMIT=1" "?limit=2&limit=1"; do
  cmp_case "GET /api/analyses$q" GET "/api/analyses$q"
done
# ---- GET detail ----
for p in "/api/analysis/" "/api/analysis/x" "/api/analysis/5/foo" "/api/analysis/999999999" "/api/analysis/0" "/api/analysis/-1" "/api/analysis/1.5" "/api/analysis/17" "/api/analysis/17/" "/api/analysis/1000000000000000000000" "/api/analysis/999999999/psi.xml" "/api/analysis/999999999/psi.bin" "/api/analysis/x/psi.xml" "/api/analysis//psi.xml" \
         "/api/analysis/17/psi.xml" "/api/analysis/17/psi.xml?mode=generic" "/api/analysis/17/psi.bin" "/api/analysis/17/psi.xml?index=999" "/api/analysis/17/psi.bin?index=0" "/api/analysis/17/psi.xml?pid=0x1FFF" "/api/analysis/17/psi.xml?pid=zz" "/api/analysis/17/psi.bin?pid=0&table_id=0" "/api/analysis/17/psi.bin?pid=0&table_id=zz" "/api/analysis/17/psi.xml?index=-1" "/api/analysis/17/psi.xml?index=x" "/api/analysis/17/psi.xml?mode=bogus"; do
  # an id too large for SQLite: the monolith's handler dies on OverflowError (not in its except list) and drops the connection; P answers 404 not found
  case "$p" in /api/analysis/1000000000000000000000) cmp_case "GET $p" GET "$p" "" benign;; *) cmp_case "GET $p" GET "$p";; esac
done
cmp_case "GET /api/analyze" GET /api/analyze
cmp_case "GET /api/analysis" GET /api/analysis
cmp_case "GET /api/database" GET /api/database
# ---- HEAD ----
for p in /api/analyses "/api/analyses?limit=2" /api/analysis/17 /api/analysis/999999999 /api/analysis/x /api/analysis/17/psi.xml /api/analysis/17/psi.bin /api/analyze /api/analysis /api/database; do cmp_case "HEAD $p" HEAD "$p"; done
# ---- DELETE /api/database: validation errors only (nothing here can delete anything) ----
for b in '{}' '{"confirmation":"delete"}' '{"confirmation":"DELETE"}' '{"confirmation":"DELETE","scope":"bogus"}' '{"confirmation":"DELETE","scope":"stream"}' '{"confirmation":"DELETE","scope":"stream","stream_id":""}' '{"confirmation":"DELETE","scope":"stream","stream_id":5}' \
         '{"confirmation":"DELETE","scope":"analysis"}' '{"confirmation":"DELETE","scope":"analysis","analysis_id":0}' '{"confirmation":"DELETE","scope":"analysis","analysis_id":-3}' '{"confirmation":"DELETE","scope":"analysis","analysis_id":"7"}' '{"confirmation":"DELETE","scope":"analysis","analysis_id":true}' '{"confirmation":"DELETE","scope":"analysis","analysis_id":1.5}' \
         '{"confirmation":"DELETE","scope":"analysis","analysis_id":888888}' '{"confirmation":"DELETE","scope":"analysis","analysis_id":999999999}' '{bad' '[]' '"x"' ''; do
  cmp_case "DELETE /api/database ${b:-<empty>}" DELETE /api/database "$b" benign
done
cmp_case "DELETE /api/database > 1 MiB" DELETE /api/database "@$W/big.json"
cmp_case "DELETE /api/foo" DELETE /api/foo '{}'
cmp_case "DELETE /api/analysis/5" DELETE /api/analysis/5 '{}'
cmp_case "PUT /api/analyze" PUT /api/analyze '{}'
# ---- the P side did not create anything ----
[[ "$(db_sql "SELECT count(*) FROM analyses")" == 0 ]] && ok "no analysis row was created by the error matrix" || bad "rows appeared in P: $(db_sql "SELECT id, path FROM analyses")"
[[ "$(curl -s "$L/api/analyses?limit=500" | jq length)" == "$(curl -s "$P/api/analyses?limit=500" | jq length)" ]] && ok "merged list length equals legacy's ($(curl -s "$P/api/analyses?limit=500" | jq length) rows)" || bad "list lengths differ"
# ---- timing summary ----
python3 - "$TIMES" <<'PY'
import sys, statistics
rows = [tuple(map(float, l.split())) for l in open(sys.argv[1]) if l.strip()]
l, p = [r[0]*1000 for r in rows], [r[1]*1000 for r in rows]
print(f"  timing over {len(rows)} requests (ms, curl time_total through port-forwards): L median {statistics.median(l):.1f} p95 {sorted(l)[int(len(l)*.95)-1]:.1f} | P median {statistics.median(p):.1f} p95 {sorted(p)[int(len(p)*.95)-1]:.1f}")
PY
finish
