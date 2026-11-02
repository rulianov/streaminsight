#!/usr/bin/env bash
# Every file served through the Gateway is byte-identical (sha256) to src/streamscope/static at the baseline
# commit, and to what legacy-core itself returns (direct port-forward, and production when PROD_URL is set).
source "$(dirname "$0")/common.sh"
check "web-ui deployment available" K -n "$STG_NS" wait --for=condition=Available deploy/web-ui --timeout=120s
legacy_pf_start && ok "port-forward to legacy-core" || bad "port-forward to legacy-core failed"
for i in "${UI_PATHS[@]}"; do
  p="$i"; f="${p#/}"; [[ -z "$f" ]] && f=index.html
  want=$(baseline_sha "$f")
  got=$(url_sha "$GATEWAY_URL$p")
  [[ "$got" == "$want" ]] && ok "gateway $p == baseline $f" || bad "gateway $p sha $got != baseline $want"
  [[ -n "$LEGACY_URL" ]] && { l=$(url_sha "$LEGACY_URL$p"); [[ "$l" == "$want" ]] && ok "legacy-core $p == baseline" || bad "legacy-core $p differs from baseline"; }
  if [[ -n "${PROD_URL:-}" ]]; then
    pr=$(url_sha "$PROD_URL$p"); [[ "$pr" == "$want" ]] && ok "production $p == baseline" || bad "production $p differs from baseline (report, do not guess)"
  fi
  served=$(curl -sI --max-time 15 "$GATEWAY_URL$p" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}')
  [[ "$served" == "web-ui" ]] && ok "$p is served by web-ui" || bad "$p served by '${served:-legacy-core}' (route not active?)"
done
# gzip is transparent: the decoded body of a compressed response is identical too.
gz=$(curl -s --compressed --max-time 15 "$GATEWAY_URL/app.js" | sha)
[[ "$gz" == "$(baseline_sha app.js)" ]] && ok "gzip-decoded app.js == baseline" || bad "gzip-decoded app.js differs"
enc=$(curl -sI -H 'Accept-Encoding: gzip' --max-time 15 "$GATEWAY_URL/app.js" | tr -d '\r' | grep -ic '^content-encoding: gzip')
[[ "$enc" == "1" ]] && ok "app.js is gzip-compressed on request" || bad "app.js not gzip-compressed"
cc=$(curl -sI --max-time 15 "$GATEWAY_URL/" | tr -d '\r' | grep -i '^cache-control:' | cut -d' ' -f2-)
[[ "$cc" == "no-cache" ]] && ok "index.html Cache-Control: no-cache" || bad "index.html Cache-Control is '$cc'"
finish
