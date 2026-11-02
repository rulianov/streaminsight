#!/usr/bin/env bash
# legacy-core serves the UI through the gateway (Traefik + HTTPRoute) and /api/health answers.
source "$(dirname "$0")/common.sh"
check "legacy-core deployment available" K -n "$ING_NS" wait --for=condition=Available deploy/legacy-core --timeout=120s
gw=$(K -n "$STG_NS" get gateway streaminsight -o jsonpath='{.status.conditions[?(@.type=="Programmed")].status}' 2>/dev/null)
[[ "$gw" == "True" ]] && ok "Gateway Programmed" || bad "Gateway Programmed = ${gw:-unknown}"
rt=$(K -n "$ING_NS" get httproute legacy-core -o jsonpath='{.status.parents[0].conditions[?(@.type=="Accepted")].status}' 2>/dev/null)
[[ "$rt" == "True" ]] && ok "HTTPRoute Accepted" || bad "HTTPRoute Accepted = ${rt:-unknown}"
code=$(curl -s -o /tmp/si-ui.$$ -w '%{http_code}' --max-time 15 "$GATEWAY_URL/")
[[ "$code" == "200" ]] && grep -qi '<html' /tmp/si-ui.$$ && ok "GET / returns the UI (200)" || bad "GET / returned $code"
rm -f /tmp/si-ui.$$
hc=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$GATEWAY_URL/api/health")
[[ "$hc" == "200" ]] && ok "GET /api/health (200)" || bad "GET /api/health returned $hc"
finish
