#!/usr/bin/env bash
# 6.9 Rollback. (1) Route rollback: route.enabled=false returns the 7 paths to legacy-core (no X-Served-By; a frame request and a proxy
# build complete against legacy through the Gateway); re-enabled afterwards (a trap re-enables it if the script dies while off).
# (2) A rolling update (pod-template annotation) and `helm rollback` under a RPS loop (default 5 rps of warm /api/media/frame plus 5 rps of
# Range requests on a complete /media/proxy/<key>.mp4) through the Gateway: no non-2xx and no dropped request. Mutates the release (restored).
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
RPS="${RPS:-5}"; G="$GATEWAY_URL"; W=$(mktemp -d)
served() { curl -sI --max-time 15 "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
img=$(mi_image); repo="${MI_IMAGE_REPO:-${img%:*}}"; tag="${MI_IMAGE_TAG:-${img##*:}}"
H() { HELM upgrade "$HELM_RELEASE" "$ROOT/deploy/media-inspector" --reset-then-reuse-values --set image.repository="$repo" --set image.tag="$tag" "$@"; }
ROUTE_OFF=0
restore_route() {
  if [[ "$ROUTE_OFF" == 1 ]]; then echo "restoring route.enabled=true"; H --set route.enabled=true --wait --timeout 180s >/dev/null 2>&1 && ROUTE_OFF=0; fi
  rm -rf "$W"; cleanup
}
trap restore_route EXIT; trap 'exit 130' INT TERM
SE=$(urlenc "$SHORT"); S1=${STEP_FILES%% *}; E1=$(urlenc "$S1")
VER=$(curl -s "$P/api/media/index?path=$E1&stream=0" | jq -r .version)
FQ="/api/media/frame?path=$E1&stream=0&n=3&fmt=png&index=$VER&deint=off&parity=auto"
# a complete proxy (for the Range loop) and a warm frame
r=$(proxy_post P "$(jq -cn --arg p "$SHORT" '{path:$p,stream:0,width:1280,deint:"off",parity:"auto"}')"); K0=$(echo "$r" | jq -r .key)
wait_proxy P "$K0" 120 >/dev/null && ok "a complete proxy exists for the Range loop ($K0)" || { bad "no complete proxy"; finish; exit 1; }
curl -s -o /dev/null "$G$FQ"; [[ "$(curl -s -o /dev/null -w '%{http_code}' "$G$FQ")" == 200 ]] && ok "warm frame request via the gateway" || bad "frame request"
# ---- (1) route ----
[[ "$(served "$FQ")" == media-inspector ]] && ok "route on: media-inspector serves /api/media/frame" || bad "route not serving before the test"
ROUTE_OFF=1; H --set route.enabled=false --wait --timeout 180s >/dev/null && ok "helm upgrade route.enabled=false" || bad "upgrade failed"
sleep 8
for p in "$FQ" "/api/media/info?path=$SE" "/api/media/index?path=$SE&stream=0" "/api/media/metrics?a=$SE&an=0&b=$SE&bn=1" "/api/media/proxy/$Z40" "/media/proxy/$Z40.mp4" "/api/media/proxy"; do
  [[ -z "$(served "$p")" ]] && ok "route off: ${p:0:50} served by legacy-core (no X-Served-By)" || bad "route off: $p still served by media-inspector"
done
code_off=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$G/api/media/proxy"); [[ "$code_off" == 400 ]] && ok "route off: POST /api/media/proxy answers 400 from legacy" || bad "route off: POST proxy -> $code_off"
# a frame and a proxy build run against legacy through the gateway (what the UI would do)
KI exec deploy/legacy-core -c legacy-core -- touch "$SHORT" "$PROGB"
IV=$(curl -s "$G/api/media/index?path=$E1&stream=0" | jq -r .version); s=$(curl -s -o "$W/f.png" -w '%{http_code}' "$G/api/media/frame?path=$E1&stream=0&n=5&fmt=png&index=$IV&deint=off&parity=auto")
[[ "$s" == 200 && "$(head -c 8 "$W/f.png" | xxd -p)" == 89504e470d0a1a0a ]] && ok "route off: a frame is decoded by legacy-core through the gateway" || bad "route off: frame $s"
st=$(curl -s -X POST -H 'Content-Type: application/json' -d "$(jq -cn --arg p "$PROGB" '{path:$p,stream:0,width:1280,deint:"off",parity:"auto"}')" "$G/api/media/proxy"); lk=$(echo "$st" | jq -r .key); track L "$lk"
for ((i=0; i<180; i++)); do s=$(curl -s "$G/api/media/proxy/$lk" | jq -r .status); [[ "$s" == complete || "$s" == failed ]] && break; sleep 1; done
[[ "$s" == complete ]] && ok "route off: a proxy build completes against legacy-core through the gateway ($lk)" || bad "route off: proxy ended as $s"
[[ "$(curl -s -o /dev/null -w '%{http_code}' -H 'Range: bytes=0-99' "$G/media/proxy/$lk.mp4")" == 206 ]] && ok "route off: legacy serves the proxy with Range (206)" || bad "route off: legacy Range"
H --set route.enabled=true --wait --timeout 180s >/dev/null && ROUTE_OFF=0; sleep 8
[[ "$(served "$FQ")" == media-inspector ]] && ok "route back on" || bad "route did not come back"
# ---- (2) rolling update + helm rollback under load ----
LOAD_LOG=$(mktemp)
loop() { # one request type per background loop
  local gap; gap=$(awk -v r="$RPS" 'BEGIN{printf "%.3f", 1/r}')
  while :; do ( curl -s -o /dev/null -w "$1 %{http_code}\n" --max-time 10 "${@:2}" >> "$LOAD_LOG" ) & sleep "$gap"; done
}
( loop frame "$G$FQ" ) & LP1=$!
( loop range -H 'Range: bytes=0-99' "$G/media/proxy/$K0.mp4" ) & LP2=$!
LOAD_PID="$LP1 $LP2"
prev=$(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(json.load(sys.stdin)[-1]["revision"])')
H --set-string podAnnotations.rollout="rb-$(date +%s)" --wait --timeout 300s >/dev/null && ok "upgrade to revision $((prev+1)) (rolling update under load)" || bad "upgrade failed"
sleep 3; t0=$(date +%s)
HELM rollback "$HELM_RELEASE" "$prev" --wait --timeout 300s >/dev/null && ok "helm rollback to revision $prev" || bad "helm rollback failed"
echo "rollback took $(( $(date +%s) - t0 )) s"
sleep 5; kill $LP1 $LP2 2>/dev/null; wait $LP1 $LP2 2>/dev/null; LOAD_PID=""; sleep 11
read -r total bad_n < <(awk '{t++} $2 !~ /^2/ {b++} END{printf "%d %d\n", t, b+0}' "$LOAD_LOG")
echo "requests: $total, non-2xx: $bad_n; $(sort "$LOAD_LOG" | uniq -c | tr '\n' ' ')"
(( total > 0 && bad_n == 0 )) && ok "no non-2xx and no dropped request during the rolling update and the rollback ($total requests, $RPS rps frame + $RPS rps Range)" || bad "$bad_n of $total requests failed"
rm -f "$LOAD_LOG"; LOAD_LOG=""
[[ "$(served "$FQ")" == media-inspector ]] && ok "media-inspector serving after the rollback" || bad "media-inspector not serving after the rollback"
KI rollout status deploy/media-inspector-api --timeout=120s >/dev/null && ok "media-inspector-api rollout complete" || bad "media-inspector-api not ready"
n=$(KI get scaledjob -o name | grep -c media-inspector); [[ "$n" == 1 ]] && ok "ScaledJob present after the rollback" || bad "ScaledJobs: $n"
img2=$(mi_image); [[ "$img2" == "$img" ]] && ok "same image after the rollback ($tag)" || bad "image changed: $img2"
echo "  helm history: $(HELM history "$HELM_RELEASE" -o json | python3 -c 'import sys,json; print(", ".join("%s:%s"%(r["revision"],r["status"]) for r in json.load(sys.stdin)[-4:]))')"
finish
