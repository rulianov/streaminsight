#!/usr/bin/env bash
# 6.9 Route rollback: route.enabled=false sends the 7 matches back to legacy-core (no X-Served-By), legacy lists the same files, an upload through the gateway lands in the
# same uploads/ (on si-media), and after re-enabling the catalog lists it with its metadata imported. A trap re-enables the route on any exit.
source "$(dirname "$0")/common.sh"
tools_start || exit 1; media_ensure || exit 1
tag=$(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].image}'); tag=${tag##*:}
H() { HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/media-catalog" --reset-then-reuse-values --set image.tag="$tag" "$@"; }
ROUTE_OFF=0
restore_route() { if [[ "$ROUTE_OFF" == 1 ]]; then echo "restoring route.enabled=true"; H --set route.enabled=true --wait --timeout 180s >/dev/null 2>&1 && ROUTE_OFF=0; fi; }
trap restore_route EXIT; trap 'exit 130' INT TERM
served() { curl -sI --max-time 15 -X "${2:-GET}" "$GATEWAY_URL$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
MATCHES=("GET /api/files" "GET /api/capture/download?path=x" "POST /api/capture/meta" "POST /api/upload" "DELETE /api/capture" "GET /v1/files" "GET /v1/uploads/x")
for m in "${MATCHES[@]}"; do [[ "$(served "${m#* }" "${m%% *}")" == media-catalog ]] && ok "route on: $m -> media-catalog" || bad "route on: $m not served by media-catalog"; done
before=$(curl -s --max-time 60 "$GATEWAY_URL/api/files" | jq -c '[.files[]|select(.name|startswith("si5-"))|.name]|sort')
ROUTE_OFF=1; H --set route.enabled=false --wait --timeout 180s >/dev/null && ok "helm upgrade route.enabled=false" || bad "upgrade failed"
sleep 10
for m in "${MATCHES[@]}"; do [[ -z "$(served "${m#* }" "${m%% *}")" ]] && ok "route off: $m served by legacy-core (no X-Served-By)" || bad "route off: $m still served by media-catalog"; done
off=$(curl -s --max-time 60 "$GATEWAY_URL/api/files" | jq -c '[.files[]|select(.name|startswith("si5-"))|.name]|sort')
python3 - "$before" "$off" <<'PY' && ok "route off: legacy-core lists the same si5-* files as the catalog did (dangling symlink aside)" || bad "lists differ"
import json, sys
a, b = set(json.loads(sys.argv[1])), set(json.loads(sys.argv[2]))
d = a ^ b
print("  difference:", sorted(d)); sys.exit(0 if all("out.ts" in x for x in d) else 1)
PY
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 -X POST -H 'X-Filename: si5-rollback.ts' -H 'X-Capture-Title: rolled back' --data-binary "$(head -c 3760 /dev/zero | tr '\0' 'x')" "$GATEWAY_URL/api/upload"); [[ "$code" == 201 ]] && ok "route off: an upload through the gateway is accepted by legacy-core (201)" || bad "route off upload: $code"
LX sh -c "test -s $UP/si5-rollback.ts" && ok "route off: the upload landed in uploads/ on si-media" || bad "upload missing"
track_file "$UP/si5-rollback.ts"
H --set route.enabled=true --wait --timeout 180s >/dev/null && ROUTE_OFF=0; sleep 12
[[ "$(served /api/files)" == media-catalog ]] && ok "route back on" || bad "route did not come back"
m=$(Tb lib_probe.py "$PSVC" "$UP/si5-rollback.ts"); [[ "$m" == "rolled back" ]] && ok "after re-enabling, the catalog lists the file uploaded to legacy-core with its imported metadata" || bad "title '$m'"
for m in "${MATCHES[@]}"; do [[ "$(served "${m#* }" "${m%% *}")" == media-catalog ]] || bad "after re-enable: $m"; done
finish
