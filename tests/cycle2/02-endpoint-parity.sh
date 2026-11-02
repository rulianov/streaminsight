#!/usr/bin/env bash
# GET parity of the PQ endpoints between legacy-core (monolith, staging copy) and pq-api, plus uid 10001 file access.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
cmp_get() { # path
  local q="$1" a b
  a=$(curl -s --max-time 60 -w '\n%{http_code}' "$L$q"); b=$(curl -s --max-time 60 -w '\n%{http_code}' "$P$q")
  local ac="${a##*$'\n'}" bc="${b##*$'\n'}"
  [[ "$ac" == "$bc" ]] || { bad "GET $q status legacy=$ac pq=$bc"; return; }
  local aj bj
  aj=$(echo "${a%$'\n'*}" | jq -S "$VOL" 2>/dev/null || echo "${a%$'\n'*}" | head -c 200)
  bj=$(echo "${b%$'\n'*}" | jq -S "$VOL" 2>/dev/null || echo "${b%$'\n'*}" | head -c 200)
  [[ "$aj" == "$bj" ]] && ok "GET $q identical (HTTP $ac)" || { bad "GET $q differs (HTTP $ac)"; diff <(echo "$aj") <(echo "$bj") | head -10; }
}
cmp_get /api/pq/files
cmp_get "/api/pq/probe?path=$REF"
cmp_get "/api/pq/probe?path=$OUT1"
cmp_get "/api/pq/probe?path=/etc/passwd"
cmp_get "/api/pq/probe?path=$PQ_DIR/references/nope.mov"
cmp_get /api/pq/probe
cmp_get /api/pq/jobs/123
cmp_get /api/pq/jobs/0000000000-deadbeef
cmp_get /api/pq/jobs/0000000000-deadbeef/csv
cmp_get /api/pq/nope
# Headers.
h=$(curl -sI --max-time 15 "$P/api/pq/files" | tr -d '\r')
echo "$h" | grep -qi '^x-served-by: pq-service' && ok "pq-api sends X-Served-By: pq-service" || bad "no X-Served-By from pq-api"
echo "$h" | grep -qi '^cache-control: no-store' && ok "Cache-Control: no-store" || bad "missing Cache-Control: no-store"
curl -sI --max-time 15 "$L/api/pq/files" | grep -qi '^x-served-by' && bad "legacy answered with X-Served-By" || ok "legacy has no X-Served-By"
# Roots, models and limits are identical (the file list is compared above).
cl=$(curl -s "$L/api/pq/files" | jq -c '[.roots,.models,.max_seconds,.max_outputs]'); cp=$(curl -s "$P/api/pq/files" | jq -c '[.roots,.models,.max_seconds,.max_outputs]')
[[ "$cl" == "$cp" ]] && ok "roots, models and limits identical" || bad "roots/models/limits differ"
# Compact JSON like the monolith (no spaces after separators).
raw=$(curl -s "$P/api/pq/files"); [[ "$raw" != *'": '* && "$raw" != *'", "'* ]] && ok "compact JSON" || bad "JSON is not compact"
# uid 10001 can read every listed file (legacy-core writes as root).
n=$(curl -s "$P/api/pq/files" | jq '.files|length'); echo "listed files: $n"
bad_files=$(curl -s "$P/api/pq/files" | jq -r '.files[].path' | KI exec -i deploy/pq-api -- python -c '
import sys
for p in sys.stdin.read().split("\n"):
    if p:
        try:
            open(p, "rb").read(16)
        except OSError as e:
            print(p, e)')
[[ -z "$bad_files" ]] && ok "uid 10001 reads all $n listed files" || { bad "unreadable files (fallback: runAsUser 0): $bad_files"; }
# The legacy volume is mounted read-only in the pq pods.
KI exec deploy/pq-api -- sh -c 'touch /var/lib/streamscope/.rw-test' >/dev/null 2>&1 && { bad "legacy volume is writable from pq-api"; KI exec deploy/legacy-core -- rm -f /var/lib/streamscope/.rw-test; } || ok "legacy volume is read-only in pq-api"
finish
