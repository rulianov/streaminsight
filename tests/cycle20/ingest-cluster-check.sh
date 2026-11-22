#!/usr/bin/env bash
# Cycle 20 W5/W9 smoke checks against a running media-ingest (cluster, through the Gateway) or the monolith (lab or local).
# Read-mostly: creates one disabled test source and deletes it again; never enables an upload server.
#   BASE=http://<gateway-or-host> tests/cycle20/ingest-cluster-check.sh
set -euo pipefail
BASE="${BASE:?set BASE, e.g. http://192.0.2.105}"
pass=0; fail=0
ok() { echo "PASS $1"; pass=$((pass+1)); }
ko() { echo "FAIL $1: $2"; fail=$((fail+1)); }
req() { curl -sS -o /tmp/si-ingest-body.$$ -w '%{http_code}' -X "$1" -H 'Content-Type: application/json' ${3:+--data "$3"} "$BASE$2"; }
body() { cat /tmp/si-ingest-body.$$; }
trap 'rm -f /tmp/si-ingest-body.$$' EXIT

[ "$(req GET /api/ingest/capabilities)" = 200 ] && body | grep -q '"targets"' && ok capabilities || ko capabilities "$(body)"
[ "$(req GET /api/upload-servers)" = 200 ] && body | grep -q '"servers"' && ok upload-servers || ko upload-servers "$(body)"
[ "$(req GET /api/inbox)" = 200 ] && ok inbox || ko inbox "$(body)"

code="$(req POST /api/ingest/sources '{"name":"si-check loopback","type":"sftp","host":"127.0.0.1","enabled":false}')"
if [ "$code" = 201 ]; then
  t="$(req POST /api/ingest/sources/si-check-loopback/enable)"
  t="$(req POST /api/ingest/sources/si-check-loopback/test)"
  body | grep -q 'not allowed' && ok "ssrf loopback refused" || ko "ssrf loopback" "$(body)"
  req DELETE /api/ingest/sources/si-check-loopback >/dev/null
else
  ko "create loopback source" "$code $(body)"
fi

code="$(req POST /api/ingest/sources '{"name":"si-check secret","type":"ftps","host":"10.255.255.1","password":"si-check-Pa55","enabled":false}')"
if [ "$code" = 201 ] && ! body | grep -q 'si-check-Pa55' && body | grep -q '"password_set":true'; then ok "secret write-only"; else ko "secret write-only" "$code"; fi
[ "$(req GET /api/ingest/sources)" = 200 ] && ! body | grep -q 'si-check-Pa55' && ok "secret not listed" || ko "secret not listed" "leak"
req DELETE /api/ingest/sources/si-check-secret >/dev/null || true

[ "$(req GET /api/ingest/sources/does-not-exist)" = 404 ] && ok "404 unknown source" || ko "404 unknown source" "$(body)"
[ "$(req PUT /api/upload-servers/nfs '{"enabled":true,"allowed_networks":[]}')" = 400 ] && body | grep -Eq 'NFS needs at least one allowed network|not permitted|helper is not installed' \
  && ok "nfs needs networks" || ko "nfs needs networks" "$(body)"
echo "passed $pass, failed $fail"
[ "$fail" = 0 ]
