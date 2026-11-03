#!/usr/bin/env bash
# 6.8 Gateway and UI. Routing: the 7 media-inspector paths carry X-Served-By: media-inspector; neighbours keep their owners. Then the exact
# call sequence of the web UI's Media / Inspector tab (app.js: probe info -> index -> frame stepping fwd/back with the deint selector ->
# A/B metrics -> Play: POST /api/media/proxy for both sources -> poll -> /media/proxy/<key>.mp4 with the browser's Range requests) is
# replayed through the Gateway. A real browser pass is not possible here (CHROME_CHECK=1 runs the cycle 1 console script if puppeteer exists).
source "$(dirname "$0")/common.sh"
media_ensure; legacy_pf_start >/dev/null
G="$GATEWAY_URL"; W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
served() { curl -sI --max-time 15 "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
served_post() { curl -s -D - -o /dev/null --max-time 15 -X POST -H 'Content-Type: application/json' -d '{}' "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
a=$(KI get httproute media-inspector -o jsonpath='{.status.parents[0].conditions[?(@.type=="Accepted")].status}' 2>/dev/null); [[ "$a" == True ]] && ok "HTTPRoute media-inspector Accepted" || bad "HTTPRoute Accepted = ${a:-unknown}"
rules=$(KI get httproute media-inspector -o jsonpath='{range .spec.rules[*].matches[*]}{.path.type} {.path.value}{"\n"}{end}' | sort | tr '\n' ';')
exp="Exact /api/media/frame;Exact /api/media/index;Exact /api/media/info;Exact /api/media/metrics;PathPrefix /api/media/proxy;PathPrefix /media/proxy;"
[[ "$rules" == "$exp" ]] && ok "route matches: $rules" || bad "route matches: $rules"
lp=$(KI get httproute legacy-core -o jsonpath='{.spec.rules[0].matches[0].path.type} {.spec.rules[0].matches[0].path.value}'); [[ "$lp" == "PathPrefix /" ]] && ok "legacy-core route untouched" || bad "legacy-core route: $lp"
SE=$(urlenc "$SHORT")
for p in "/api/media/info?path=$SE" "/api/media/index?path=$SE&stream=0" "/api/media/frame?path=$SE&stream=0&n=0&fmt=png" "/api/media/metrics?a=$SE&an=0&b=$SE&bn=1" "/api/media/proxy/$Z40" "/media/proxy/$Z40.mp4"; do
  [[ "$(served "$p")" == media-inspector ]] && ok "GET ${p:0:55} -> X-Served-By: media-inspector" || bad "GET $p served by '$(served "$p")'"
done
[[ "$(served_post /api/media/proxy)" == media-inspector ]] && ok "POST /api/media/proxy -> media-inspector" || bad "POST /api/media/proxy not served by media-inspector"
[[ "$(served '/api/media/proxy')" == media-inspector ]] && ok "GET /api/media/proxy (404 inside the prefix) stays with media-inspector" || bad "GET /api/media/proxy owner changed"
# neighbours
[[ "$(served_post /api/media/align)" == media-batch ]] && ok "POST /api/media/align still media-batch" || bad "align owner changed"
for p in "/api/media/jobs/$Z40$Z40" "/api/media/captions/a/b/c" "/api/audio?path=x"; do [[ "$(served "$p")" == media-batch ]] && ok "$p -> media-batch" || bad "$p owner '$(served "$p")'"; done
[[ "$(served '/api/pq/files')" == pq-service ]] && ok "/api/pq/files still pq-service" || bad "pq owner changed"
for p in /api/files /api/status /api/health "/api/media/proxyX/abc" "/api/media/info/x" "/api/media/frames" "/api/media/indexes" /; do
  s=$(served "$p"); [[ "$s" != media-inspector ]] && ok "$p not served by media-inspector (${s:-legacy-core}: $(code "$G$p"))" || bad "$p served by '$s'"
done
# ---- the Inspector tab sequence ----
PE=$(urlenc "$PROG"); IE=$(urlenc "$INT")
info=$(curl -s "$G/api/media/info?path=$PE"); echo "$info" | jq -e '(.streams|map(select(.type=="video"))|length>0) and (.streams[0]|has("pid") and has("codec") and has("width") and has("fps") and has("field_order"))' >/dev/null && ok "UI: probe -> video streams with pid/codec/width/height/fps/field_order (what the stream selector reads)" || bad "UI: info lacks fields: $(echo "$info" | head -c 200)"
idx=$(curl -s "$G/api/media/index?path=$PE&stream=0"); echo "$idx" | jq -e '.version and .count==500 and (.types|length==500) and (.t|length==500)' >/dev/null && ok "UI: index has version, count, types, t (gops/timeline)" || bad "UI: index fields"
VER=$(echo "$idx" | jq -r .version)
st=0; cached=0; ok_n=0; tot=0
for n in $(seq 0 12) $(seq 11 -1 6) 100 101 102 99 98; do   # forward, backward, a jump, then single steps both ways
  s=$(fetch "$G" "/api/media/frame?path=$PE&stream=0&n=$n&fmt=png&index=$VER&deint=off&parity=auto" "$W/f"); tot=$((tot+1))
  if [[ "$s" == 200 && "$(hdr_of "$W/f.hdr" content-type)" == image/png && "$(head -c 8 "$W/f.body" | xxd -p)" == 89504e470d0a1a0a && -n "$(hdr_of "$W/f.hdr" x-frame-info | jq -r .n)" && "$(hdr_of "$W/f.hdr" x-served-by)" == media-inspector ]]; then ok_n=$((ok_n+1)); hdr_of "$W/f.hdr" x-frame-info | jq -e '.cached' >/dev/null && cached=$((cached+1)); fi
done
(( ok_n == tot )) && ok "UI: frame stepping n=0..12, back to 6, jump to 100 and +-1: $tot PNGs through the gateway (served by media-inspector), $cached cached" || bad "UI: only $ok_n of $tot frames fine"
for dm in "auto&parity=tff" "bwdif&parity=tff" "yadif&parity=bff" "w3fdif&parity=auto"; do
  s=$(fetch "$G" "/api/media/frame?path=$IE&stream=0&n=60&fmt=png&index=$(curl -s "$G/api/media/index?path=$IE&stream=0" | jq -r .version)&deint=$dm" "$W/f"); [[ "$s" == 200 ]] && ok "UI: deinterlace selector deint=${dm//&parity=/ parity=}: 200" || bad "UI: deint $dm -> $s $(head -c 100 "$W/f.body")"
done
s=$(fetch "$G" "/api/media/frame?path=$PE&stream=0&n=60&fmt=jpg&index=$VER&deint=off&parity=auto" "$W/f"); [[ "$s" == 200 && "$(hdr_of "$W/f.hdr" content-type)" == image/jpeg ]] && ok "UI: JPEG frame (fmt=jpg)" || bad "UI: jpg $s"
m=$(curl -s "$G/api/media/metrics?a=$PE&as=0&an=100&b=$IE&bs=0&bn=100&deint=off&parity=auto"); echo "$m" | jq -e '.psnr.average and .ssim.all' >/dev/null && ok "UI: A/B metrics (psnr.average $(echo "$m" | jq .psnr.average), ssim.all $(echo "$m" | jq .ssim.all))" || bad "UI: metrics $m"
# Play: both sources (A = prog, B = int), width 1280 as the select default, deint/parity from the selectors
PW=1280
ra=$(curl -s -X POST -H 'Content-Type: application/json' -d "$(jq -cn --arg p "$PROG" --argjson w $PW '{path:$p,stream:0,deint:"off",parity:"auto",width:$w}')" "$G/api/media/proxy" -D "$W/pa.hdr")
rb=$(curl -s -X POST -H 'Content-Type: application/json' -d "$(jq -cn --arg p "$INT" --argjson w $PW '{path:$p,stream:0,deint:"off",parity:"auto",width:$w}')" "$G/api/media/proxy")
ka=$(echo "$ra" | jq -r .key); kb=$(echo "$rb" | jq -r .key); track P "$ka"; track P "$kb"
head -1 "$W/pa.hdr" | grep -q 202 && ok "UI: POST /api/media/proxy -> 202 $(echo "$ra" | jq -c .)" || bad "UI: POST status: $(head -1 "$W/pa.hdr")"
echo "$ra$rb" | jq -es 'all(.[]; .key and (.status=="running" or .status=="complete"))' >/dev/null && ok "UI: statuses are running/complete (the UI polls only 'running'; never missing/queued)" || bad "UI: POST docs $ra $rb"
seen=""; t0=$(now_s)
for ((i=0; i<240; i++)); do
  da=$(curl -s "$G/api/media/proxy/$ka"); db=$(curl -s "$G/api/media/proxy/$kb"); sa=$(echo "$da" | jq -r .status); sb=$(echo "$db" | jq -r .status); seen="$seen $sa/$sb"
  [[ "$sa" == complete && "$sb" == complete ]] && break; sleep 1
done
echo "  statuses seen (A/B): $(echo $seen | tr ' ' '\n' | uniq | tr '\n' ' ') after $(awk -v a=$t0 -v b=$(now_s) 'BEGIN{printf "%.0f",b-a}') s"
echo "$seen" | grep -qw 'missing/\|/missing' && bad "UI: a poll answered missing (the UI would stop polling)" || ok "UI: polling never saw missing"
[[ "$sa" == complete && "$sb" == complete ]] && ok "UI: both proxies complete via the gateway" || bad "UI: proxies ended $sa/$sb"
echo "$da" | jq -e '.source_first_frame != null and .source_picture_count==500 and .proxy_video_start != null' >/dev/null && ok "UI: complete doc carries source_first_frame/source_picture_count/proxy_video_start (A/B frame mapping)" || bad "UI: complete doc fields $da"
# the <video> element: probe request then seeks (Range)
for r in "0-" "1000000-" "5000000-5100000"; do s=$(fetch "$G" "/media/proxy/$ka.mp4" "$W/v" -H "Range: bytes=$r"); [[ "$s" == 206 && "$(hdr_of "$W/v.hdr" content-type)" == video/mp4 && "$(hdr_of "$W/v.hdr" x-served-by)" == media-inspector ]] && ok "UI: <video> Range bytes=$r -> 206 video/mp4 (Content-Range $(hdr_of "$W/v.hdr" content-range))" || bad "UI: Range $r -> $s"; done
curl -s "$G/media/proxy/$ka.mp4" -o "$W/a.mp4" && ffprobe -v error -show_entries stream=codec_type,codec_name -of csv=p=0 "$W/a.mp4" | tr '\n' ' ' | grep -q 'video' && ok "UI: the MP4 served through the gateway is playable (ffprobe: $(ffprobe -v error -show_entries format=duration -of csv=p=0 "$W/a.mp4") s)" || bad "UI: MP4 not valid"
# The static UI still loads and calls these endpoints
page=$(curl -s --max-time 15 "$G/"); js=$(curl -s --max-time 30 "$G/app.js")
for u in "/api/media/info" "/api/media/index" "/api/media/frame" "/api/media/metrics" "/api/media/proxy" "/media/proxy/"; do grep -q "$u" <<<"$js" && ok "app.js still uses $u" || bad "app.js does not mention $u"; done
if [[ "${CHROME_CHECK:-0}" == 1 ]] && command -v node >/dev/null && node -e "require('puppeteer')" 2>/dev/null; then
  node "$ROOT/tests/cycle1/console-errors.js" "$G" "$(grep -Eo 'data-view="[^"]+"' <<<"$page" | sed -E 's/data-view="//; s/"$//' | sort -u | tr '\n' ' ')" && ok "no console errors on any tab" || bad "console errors in a tab"
else echo "MANUAL: open $G, Inspector: pick a file for A and B, step frames (arrows), change the deinterlace mode, A/B metrics, press Play (proxy progress, then the video) and seek."; fi
finish
