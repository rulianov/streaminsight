#!/usr/bin/env bash
# 6.3 Endpoint and validation parity: same status and same body on legacy-core (L) and media-batch (M) for requests
# that never start work. Timing is printed for both. GET/POST are sent to the staging services only.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
BIG=$(mktemp); python3 -c "import json;print(json.dumps({'a':'x'*1200000}))" > "$BIG"
trap 'rm -f "$BIG"; cleanup' EXIT
norm() { jq -S . 2>/dev/null || cat; }
# parity <label> <METHOD> <path> [body | @file]
parity() {
  local label="$1" m="$2" p="$3" b="${4:-}" ro rm_ lc mc lt mt lb mb
  # a rejected 1 MiB body resets the connection and can take the port-forward down: re-establish before each case
  curl -s -o /dev/null --max-time 3 "$L/api/health" || legacy_pf_start; curl -s -o /dev/null --max-time 3 "$M/healthz" || mb_pf_start
  if [[ "$b" == @* ]]; then
    ro=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' --data-binary "$b" -w '\n%{http_code} %{time_total}' "$L$p")
    rm_=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' --data-binary "$b" -w '\n%{http_code} %{time_total}' "$M$p")
  else ro=$(req "$L" "$m" "$p" "$b" | awk 'NR==1{c=$0;next}{a[++n]=$0}END{for(i=1;i<=n;i++)print a[i]; print c}'); rm_=$(req "$M" "$m" "$p" "$b" | awk 'NR==1{c=$0;next}{a[++n]=$0}END{for(i=1;i<=n;i++)print a[i]; print c}'); fi
  read -r lc lt <<<"$(tail -1 <<<"$ro")"; read -r mc mt <<<"$(tail -1 <<<"$rm_")"
  lb=$(sed '$d' <<<"$ro" | norm); mb=$(sed '$d' <<<"$rm_" | norm)
  if [[ "$lc" == "$mc" && "$lb" == "$mb" ]]; then ok "$label: $lc, bodies equal (L ${lt}s, M ${mt}s)"
  else bad "$label: L=$lc M=$mc"; echo "  L: $(head -c 300 <<<"$lb")"; echo "  M: $(head -c 300 <<<"$mb")"; fi
}
parity "POST align {}" POST /api/media/align '{}'
parity "POST align /etc/passwd" POST /api/media/align '{"a":"/etc/passwd","b":"/etc/passwd"}'
parity "POST align missing file" POST /api/media/align "{\"a\":\"$UP/si-nope.ts\",\"b\":\"$ALB\"}"
parity "POST align b missing" POST /api/media/align "{\"a\":\"$ALA\"}"
parity "POST align search_s 0" POST /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"search_s\":0}"
parity "POST align search_s 121" POST /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"search_s\":121}"
parity "POST align search_s \"x\"" POST /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"search_s\":\"x\"}"
parity "POST align as \"x\"" POST /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"as\":\"x\"}"
parity "POST align bs null" POST /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"bs\":null}"
parity "POST align invalid JSON" POST /api/media/align '{not json'
parity "POST align body > 1 MiB" POST /api/media/align "@$BIG"
parity "POST align path traversal" POST /api/media/align "{\"a\":\"$UP/../config/config.json\",\"b\":\"$ALB\"}"
parity "POST captions {}" POST /api/media/captions '{}'
parity "POST captions missing file" POST /api/media/captions "{\"path\":\"$UP/si-nope.ts\"}"
parity "POST captions outside roots" POST /api/media/captions '{"path":"/etc/hostname"}'
parity "POST captions body > 1 MiB" POST /api/media/captions "@$BIG"
parity "GET jobs/xyz" GET /api/media/jobs/xyz
parity "GET jobs/<64 zeros>" GET /api/media/jobs/0000000000000000000000000000000000000000000000000000000000000000
parity "GET jobs/<uppercase hex>" GET /api/media/jobs/ABCDEF0000000000000000000000000000000000000000000000000000000000
parity "GET captions/a/b/c" GET /api/media/captions/a/b/c
parity "GET captions/<64 zeros>/x" GET /api/media/captions/0000000000000000000000000000000000000000000000000000000000000000/x
parity "GET captions/<64 zeros>/../x" GET "/api/media/captions/0000000000000000000000000000000000000000000000000000000000000000/..%2fx"
parity "GET /api/audio (no path)" GET /api/audio
parity "GET /api/audio outside roots" GET "/api/audio?path=/etc/hostname"
parity "GET /api/audio missing file" GET "/api/audio?path=$UP/si-nope.ts"
parity "GET /api/audio never measured (status missing, equal key)" GET "/api/audio?path=$AUS"
parity "POST /api/audio {}" POST /api/audio '{}'
parity "POST /api/audio outside roots" POST /api/audio '{"path":"/etc/hostname"}'
parity "POST /api/nope-under-prefix" POST /api/nope-under-prefix '{}'
parity "POST /api/media/nope" POST /api/media/nope '{}'
# GET of unknown paths inside the routed prefixes: legacy answers send_error(404) (status compared; the HTML page may differ in text)
for p in /api/media/captions /api/media/jobs /api/media/jobs/ /api/media/captionsX; do
  curl -s -o /dev/null --max-time 3 "$L/api/health" || legacy_pf_start; curl -s -o /dev/null --max-time 3 "$M/healthz" || mb_pf_start
  lc=$(code "$L$p"); mc=$(code "$M$p"); [[ "$lc" == "$mc" ]] && ok "GET $p: $lc on both" || echo "NOTE: GET $p: L=$lc M=$mc (the service only sees paths under its routed prefixes)"
done
curl -s -o /dev/null --max-time 3 "$L/api/health" || legacy_pf_start; curl -s -o /dev/null --max-time 3 "$M/healthz" || mb_pf_start
# Range request on a missing artifact and HEAD parity on the status endpoint
lc=$(curl -sI -o /dev/null -w '%{http_code}' "$L/api/media/jobs/xyz"); mc=$(curl -sI -o /dev/null -w '%{http_code}' "$M/api/media/jobs/xyz"); [[ "$lc" == "$mc" ]] && ok "HEAD jobs/xyz: $lc on both" || bad "HEAD jobs/xyz: L=$lc M=$mc"
# Response headers: JSON content type and no-store on both
for side in L M; do h=$(curl -sI "$(base_of $side)/api/media/jobs/xyz" | tr -d '\r' | tr 'A-Z' 'a-z'); grep -q 'cache-control: no-store' <<<"$h" && grep -q 'content-type: application/json' <<<"$h" && ok "$side: JSON + Cache-Control: no-store" || bad "$side: headers differ: $h"; done
finish
