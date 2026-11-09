#!/usr/bin/env bash
# G17 routes (STAGING, with approval): `ROUTES_APPROVED=yes` = the user's go-ahead (Q14). Routes ON: X-Served-By: health-service for the four paths; the /api/database takeover order of
# design 12 step 6 (enable the db route FIRST, then ts-analysis dbRoute off: no window without an owner); OFF again. Needs GATEWAY_URL (the staging gateway, NOT production).
# DELETE /api/database is never sent here: ownership is read from the HTTPRoute objects and from an OPTIONS-free probe (a wrong-confirmation DELETE answers 400 from whichever owner holds it,
# identified by X-Served-By; it deletes nothing).
source "$(dirname "$0")/common.sh"
[[ "${ROUTES_APPROVED:-}" == "yes" ]] || { echo "refusing: set ROUTES_APPROVED=yes (the user's go-ahead for the route switch)"; exit 3; }
: "${GATEWAY_URL:?set GATEWAY_URL to the staging gateway (http://...)}"; : "${HS_IMAGE:?set HS_IMAGE}"; REPO="${HS_IMAGE%:*}"; TAG="${HS_IMAGE##*:}"
echo "== G17"
served() { curl -s -o /dev/null -D - -X "${2:-GET}" ${3:+-H 'Content-Type: application/json' -d "$3"} "$GATEWAY_URL$1" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-served-by" {print $2}'; }
upgrade() { helm upgrade "$MAIN" "$ROOT/deploy/health-service" -n "$ING" --reuse-values --set image.repository="$REPO" --set image.tag="$TAG" "$@" --wait --timeout 5m >/dev/null; }
before="$(served /api/status)"; echo "before: /api/status served by '${before:-legacy-core (no header)}'"
upgrade --set route.enabled=true && ok "route health-service enabled"
sleep 5
for p in /api/health /api/status /api/interfaces /v1/health; do
  [[ "$(served $p)" == "health-service" ]] && ok "$p served by health-service" || bad "$p is not served by health-service"
done
echo "== /api/database takeover: db route first (it loses the equal-specificity tie to the older ts-analysis-db), then ts-analysis dbRoute off"
BADCONF='{"confirmation":"no","scope":"all"}'                                 # a wrong confirmation: 400 from whoever owns the path, nothing deleted
o0="$(served /api/database DELETE "$BADCONF")"; echo "owner before: ${o0:-unknown}"
upgrade --set route.enabled=true --set dbRoute.enabled=true && ok "db route enabled"
sleep 5; o1="$(served /api/database DELETE "$BADCONF")"
[[ "$o1" == "$o0" ]] && ok "enabling the db route changed nothing (ts-analysis-db is older and wins the tie)" || bad "owner changed too early: $o0 -> $o1"
helm upgrade ts-analysis "$ROOT/deploy/ts-analysis" -n "$ING" --reuse-values --set dbRoute.enabled=false --wait --timeout 5m >/dev/null && ok "ts-analysis dbRoute off"
sleep 5; o2="$(served /api/database DELETE "$BADCONF")"
[[ "$o2" == "health-service" ]] && ok "/api/database is now owned by health-service (no window without an owner)" || bad "owner after the takeover: '$o2'"
echo "== OFF again"
helm upgrade ts-analysis "$ROOT/deploy/ts-analysis" -n "$ING" --reuse-values --set dbRoute.enabled=true --wait --timeout 5m >/dev/null && ok "ts-analysis-db re-enabled"
upgrade --set route.enabled=false --set dbRoute.enabled=false && ok "health-service routes off"
sleep 5; [[ "$(served /api/status)" == "$before" ]] && ok "/api/status is back on its previous owner" || bad "/api/status owner differs from before"
finish
