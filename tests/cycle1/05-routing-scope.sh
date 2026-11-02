#!/usr/bin/env bash
# The web-ui route is path-scoped: /api/* (and everything else) still reaches legacy-core, /healthz is not public.
source "$(dirname "$0")/common.sh"
served() { curl -sI --max-time 15 "$GATEWAY_URL$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
for r in web-ui legacy-core; do
  ns=$STG_NS; [[ $r == legacy-core ]] && ns=$ING_NS
  a=$(K -n "$ns" get httproute "$r" -o jsonpath='{.status.parents[0].conditions[?(@.type=="Accepted")].status}' 2>/dev/null)
  [[ "$a" == "True" ]] && ok "HTTPRoute $r Accepted" || bad "HTTPRoute $r Accepted = ${a:-unknown}"
done
lp=$(K -n "$ING_NS" get httproute legacy-core -o jsonpath='{.spec.rules[0].matches[0].path.type} {.spec.rules[0].matches[0].path.value}')
[[ "$lp" == "PathPrefix /" ]] && ok "legacy-core route intact (PathPrefix /)" || bad "legacy-core route changed: $lp"
types=$(K -n "$STG_NS" get httproute web-ui -o jsonpath='{range .spec.rules[*].matches[*]}{.path.type}{"\n"}{end}' | sort -u)
[[ "$types" == "Exact" ]] && ok "web-ui route uses Exact matches only" || bad "web-ui route path types: $types"
# /api/* reaches legacy-core.
for a in /api/health /api/status /api/interfaces; do
  c=$(code_of "$GATEWAY_URL$a"); s=$(served "$a")
  [[ "$c" == "200" && -z "$s" ]] && ok "GET $a -> 200 from legacy-core" || bad "GET $a -> $c (served-by '${s}')"
done
j=$(curl -s --max-time 15 "$GATEWAY_URL/api/health")
echo "$j" | python3 -c 'import sys,json; json.load(sys.stdin)' 2>/dev/null && ok "/api/health returns JSON" || bad "/api/health is not JSON"
# POST on an API path is not captured by the web-ui (nginx would answer 405). Uses a nonexistent path (legacy: 404) so no real notification/webhook is triggered.
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 -X POST -H 'Content-Type: application/json' -d '{}' "$GATEWAY_URL/api/_routing_probe")
[[ "$c" != "405" ]] && ok "POST /api/_routing_probe reaches legacy-core ($c)" || bad "POST /api/... answered 405 by web-ui"
# Paths outside the static list stay with legacy-core, including /healthz and the media proxy.
for p in /healthz /nope.html /media/proxy/x.mp4 /static/app.js /favicon.ico; do
  s=$(served "$p"); c=$(code_of "$GATEWAY_URL$p")
  [[ -z "$s" ]] && ok "$p not served by web-ui (HTTP $c, from legacy-core)" || bad "$p served by web-ui (HTTP $c)"
done
c=$(code_of "$GATEWAY_URL/healthz"); [[ "$c" != "200" ]] && ok "/healthz is not exposed through the Gateway ($c)" || bad "/healthz answers 200 through the Gateway"
# The static paths do go to web-ui.
for p in "${UI_PATHS[@]}"; do [[ "$(served "$p")" == "web-ui" ]] && ok "$p served by web-ui" || bad "$p not served by web-ui"; done
finish
