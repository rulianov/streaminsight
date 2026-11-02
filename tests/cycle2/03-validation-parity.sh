#!/usr/bin/env bash
# POST validation parity (same status and error text) and the 40-job queue cap. Worker scaling is paused during the
# cap test so no comparison runs; every job is deleted afterwards.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
mk() { printf '{"reference":{"path":"%s"},"outputs":%s%s}' "$REF" "$1" "${2:-}"; }
o1="[{\"path\":\"$OUT1\"}]"
o13=$(python3 -c "import json; print(json.dumps([{'path':'$OUT1'}]*13))")
cases=(
  '{}'
  "{\"reference\":{\"path\":\"$REF\"}}"
  "$(mk '[]')"
  "$(mk "$o13")"
  "$(mk "$o1" ',"model":"x"')"
  "$(mk "$o1" ',"max_duration_s":4')"
  "$(mk "$o1" ',"max_duration_s":3601')"
  "$(mk "$o1" ',"manual_offset_s":"a"')"
  "$(mk "$o1" ',"extended":1')"
  "$(mk '[{"path":"'$OUT1'","scan":"x"}]')"
  "$(mk '[{"path":"'$OUT1'","stream":99}]')"
  "$(mk '[{"path":"/etc/passwd"}]')"
  "$(mk '["nope"]')"
  '{"reference":"nope","outputs":[]}'
  '{not json'
)
TMPF=$(mktemp); trap 'rm -f "$TMPF"; cleanup' EXIT
i=0
for body in "${cases[@]}"; do
  i=$((i+1))
  # Only invalid bodies are sent, to both services, so nothing is ever queued (guard: abort if a job appears).
  printf '%s' "$body" > "$TMPF"
  a=$(curl -s --max-time 60 -w '\n%{http_code}' -X POST -H 'Content-Type: application/json' --data-binary @"$TMPF" "$L/api/pq/jobs")
  b=$(curl -s --max-time 60 -w '\n%{http_code}' -X POST -H 'Content-Type: application/json' --data-binary @"$TMPF" "$P/api/pq/jobs")
  [[ "${a##*$'\n'}" == "202" ]] && { for id in $(echo "${a%$'\n'*}" | jq -r '.[].id'); do track_l "$id"; done; }
  [[ "${b##*$'\n'}" == "202" ]] && { for id in $(echo "${b%$'\n'*}" | jq -r '.[].id'); do track_p "$id"; done; }
  if [[ "$a" == "$b" ]]; then ok "case $i identical: HTTP ${a##*$'\n'} $(echo "${a%$'\n'*}" | head -c 90)"
  else bad "case $i differs: legacy=[$(echo "$a" | tr '\n' ' ' | head -c 160)] pq=[$(echo "$b" | tr '\n' ' ' | head -c 160)]"; fi
done
# Oversized body (> 1 MiB): only the headers are sent (Content-Length), so nothing large is transferred.
oversize() { python3 - "$1" "$2" <<'PY'
import http.client, sys
c = http.client.HTTPConnection(sys.argv[1], int(sys.argv[2]), timeout=20)
c.putrequest("POST", "/api/pq/jobs"); c.putheader("Content-Length", str((1 << 20) + 1)); c.endheaders()
r = c.getresponse(); print(r.status, r.read().decode())
PY
}
a=$(oversize 127.0.0.1 "$LPORT"); b=$(oversize 127.0.0.1 "$PPORT")
[[ "$a" == "$b" && "$a" == '400 {"error":"request body too large"}' ]] && ok "body > 1 MiB: 400 request body too large on both" || bad "oversize legacy=[$a] pq=[$b]"
# Unknown POST / DELETE paths.
for m in POST DELETE; do
  a=$(curl -s -o /dev/null -w '%{http_code}' -X $m "$L/api/pq/nope" -d '{}'); b=$(curl -s -o /dev/null -w '%{http_code}' -X $m "$P/api/pq/nope" -d '{}')
  [[ "$a" == "$b" ]] && ok "$m /api/pq/nope -> $a on both" || bad "$m /api/pq/nope legacy=$a pq=$b"
done
# --- queue cap on pq-api only -------------------------------------------------------------------------------------
n=$(curl -s "$P/api/pq/jobs" | jq '[.[]|select(.status=="queued" or .status=="running")]|length')
if [[ "$n" != "0" ]]; then bad "queue not empty ($n active jobs): skipping the cap test"; finish; exit 1; fi
pause_workers && ok "pq-worker paused for the cap test"
twelve=$(python3 -c "import json; print(json.dumps([{'path':'$OUT1'}]*12))")
for k in 1 2 3; do
  r=$(submit "$P" "$(mk "$twelve" ',"max_duration_s":5')"); [[ "$(echo "$r" | jq 'length')" == "12" ]] && ok "batch $k: 12 jobs queued" || bad "batch $k failed: $r"
done
r=$(submit "$P" "$(mk "$(python3 -c "import json; print(json.dumps([{'path':'$OUT1'}]*4))")" ',"max_duration_s":5')")
[[ "$(echo "$r" | jq 'length')" == "4" ]] && ok "40 active jobs reached" || bad "could not reach 40: $r"
r=$(curl -s -w '\n%{http_code}' -X POST -d "$(mk "$o1")" "$P/api/pq/jobs")
[[ "$r" == $'{"error":"too many comparisons are waiting; wait for some to finish"}\n400' ]] && ok "41st job rejected with the legacy message (400)" || bad "41st job not rejected correctly: $r"
check "no worker Job ran while paused" test "$(active_jobs)" = "0"
cleanup_jobs
n=$(curl -s "$P/api/pq/jobs" | jq 'length'); [[ "$n" == "0" ]] && ok "all cap-test jobs deleted" || bad "$n jobs left"
unpause_workers
finish
