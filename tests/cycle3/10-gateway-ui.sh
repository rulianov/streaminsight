#!/usr/bin/env bash
# 6.8 Gateway and UI. Routing: the five media-batch paths carry X-Served-By: media-batch; neighbours keep their owners
# (/api/media/info and /api/media/captionsX -> legacy-core, /api/pq/files -> pq-service). Then the exact request sequences of the
# web UI's Captions tab (mediaJob + export links), Audio tab (GET, POST force, poll) and alignment are replayed through the
# Gateway. A real browser pass is not possible from this environment (no node/Chrome): CHROME_CHECK=1 runs the cycle 1
# console-error script when puppeteer exists; otherwise the manual steps are printed.
source "$(dirname "$0")/common.sh"
media_ensure
G="$GATEWAY_URL"; W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
served() { curl -sI --max-time 15 "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
served_post() { curl -s -D - -o /dev/null --max-time 15 -X POST -H 'Content-Type: application/json' -d '{}' "$G$1" | tr -d '\r' | grep -i '^x-served-by:' | awk '{print $2}'; }
a=$(KI get httproute media-batch -o jsonpath='{.status.parents[0].conditions[?(@.type=="Accepted")].status}' 2>/dev/null)
[[ "$a" == True ]] && ok "HTTPRoute media-batch Accepted" || bad "HTTPRoute media-batch Accepted = ${a:-unknown}"
rules=$(KI get httproute media-batch -o jsonpath='{range .spec.rules[*].matches[*]}{.path.type} {.path.value}{"\n"}{end}' | sort | tr '\n' ';')
[[ "$rules" == "Exact /api/audio;Exact /api/media/align;PathPrefix /api/media/captions;PathPrefix /api/media/jobs;" ]] && ok "route matches: $rules" || bad "route matches: $rules"
lp=$(KI get httproute legacy-core -o jsonpath='{.spec.rules[0].matches[0].path.type} {.spec.rules[0].matches[0].path.value}'); [[ "$lp" == "PathPrefix /" ]] && ok "legacy-core route untouched" || bad "legacy-core route: $lp"
z64=0000000000000000000000000000000000000000000000000000000000000000
[[ "$(served_post /api/media/align)" == media-batch ]] && ok "POST /api/media/align -> X-Served-By: media-batch" || bad "POST /api/media/align not served by media-batch"
[[ "$(served_post /api/media/captions)" == media-batch ]] && ok "POST /api/media/captions -> media-batch" || bad "POST /api/media/captions not served by media-batch"
[[ "$(served_post /api/audio)" == media-batch ]] && ok "POST /api/audio -> media-batch" || bad "POST /api/audio not served by media-batch"
for p in "/api/media/jobs/$z64" "/api/media/captions/$z64/x" "/api/audio?path=$AUS"; do
  [[ "$(served "$p")" == media-batch ]] && ok "GET ${p:0:60} -> media-batch" || bad "GET $p not served by media-batch (header '$(served "$p")')"
done
[[ "$(served '/api/pq/files')" == pq-service ]] && ok "/api/pq/files still served by pq-service" || bad "/api/pq/files owner changed"
for p in /api/media/info /api/media/captionsX /api/status /api/health /api/files /; do
  s=$(served "$p"); [[ "$s" != media-batch ]] && ok "$p not served by media-batch ($(code "$G$p")${s:+, served by $s})" || bad "$p served by media-batch"
done
# ---- Captions tab: mediaJob('captions', {path}) then render + export links ------------------------------------------------
submit_g() { local out k; out=$(curl -s --max-time 60 -X POST -H 'Content-Type: application/json' -d "$2" "$G$1"); k=$(echo "$out" | jq -r '.key // empty'); [[ -n "$k" ]] && track M "$k"; echo "$out"; }
r=$(submit_g /api/media/captions "{\"path\":\"$CC\"}")
k=$(echo "$r" | jq -r .key); [[ -n "$k" && "$k" != null ]] && ok "Captions tab: POST via Gateway -> job $k" || { bad "captions POST via Gateway failed: $r"; finish; exit 1; }
seen=""; for ((i=0; i<120; i++)); do d=$(curl -s "$G/api/media/jobs/$k"); s=$(echo "$d" | jq -r .status); seen="$seen $s"; [[ "$s" == complete || "$s" == failed ]] && break; sleep 1; done
[[ "$s" == complete ]] && ok "Captions tab: polling /api/media/jobs/<key> via Gateway reached complete (statuses seen:$(echo $seen | tr ' ' '\n' | uniq | tr '\n' ' '))" || bad "captions job ended as $s"
echo "$d" | jq -e '.result.backends.ccextractor and (.result.warnings|type=="array") and (.result.tracks|length>0) and (.result.artifacts|length>0) and (.result.tracks[0].cues|length>0)' >/dev/null && ok "Captions tab: result has backends, warnings, tracks with cues, artifacts (what renderCaptionResult reads)" || bad "result lacks fields the UI reads"
f=captions.zip; enc=$(python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$f")
curl -s -D "$W/h" -o "$W/captions.zip" "$G/api/media/captions/$k/$enc"; head -1 "$W/h" | grep -q 200 && python3 -I -c "import zipfile,sys;z=zipfile.ZipFile(sys.argv[1]);assert z.testzip() is None;print(len(z.namelist()),'members')" "$W/captions.zip" > "$W/zip.txt" && ok "Captions tab: captions.zip downloads via Gateway and is a valid zip ($(cat "$W/zip.txt"))" || bad "captions.zip download failed"
grep -qi '^content-disposition: attachment' "$W/h" && ok "download carries Content-Disposition: attachment" || bad "no attachment header"
grep -qi '^x-served-by: media-batch' "$W/h" && ok "export download served by media-batch" || bad "export served by another service"
# ---- Audio tab: GET (missing) -> POST force -> poll running/complete -> POST force again ("Try again"/Re-measure) -------------
fresh() { KI exec deploy/legacy-core -c legacy-core -- touch "$@"; }; fresh "$AUS"
enc=$(python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$AUS")
[[ "$(curl -s "$G/api/audio?path=$enc" | jq -r .status)" == missing ]] && ok "Audio tab: GET before measuring -> status missing (shows 'Measure audio levels')" || bad "audio GET before: $(curl -s "$G/api/audio?path=$enc")"
st=$(curl -s -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$AUS\",\"force\":true}" "$G/api/audio"); ak=$(echo "$st" | jq -r .key); track M "$ak"
[[ "$(echo "$st" | jq -r .status)" == running ]] && ok "Audio tab: POST force -> running (progress $(echo "$st" | jq -r .progress))" || bad "audio POST: $st"
statuses=""; for ((i=0; i<120; i++)); do st=$(curl -s "$G/api/audio?path=$enc"); s=$(echo "$st" | jq -r .status); statuses="$statuses $s"; [[ "$s" == complete || "$s" == failed ]] && break; sleep 1.5; done
[[ "$s" == complete ]] && ok "Audio tab: polling reached complete (statuses:$(echo $statuses | tr ' ' '\n' | uniq | tr '\n' ' '))" || bad "audio ended as $s"
echo "$statuses" | grep -qw queued && bad "audio doc exposed status 'queued' (the UI would show 'not started')" || ok "Audio tab: status never 'queued' (running/complete only)"
echo "$st" | jq -e '(.result.streams|length>0) and (.result.thresholds.silence_dbfs != null)' >/dev/null && ok "Audio tab: result has streams and thresholds (what renderAudio reads)" || bad "audio result lacks UI fields"
st=$(curl -s -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$AUS\",\"force\":true}" "$G/api/audio"); [[ "$(echo "$st" | jq -r .status)" == running ]] && ok "Audio tab: Re-measure / Try again (force) -> running again" || bad "force re-run: $st"
for ((i=0; i<120; i++)); do s=$(curl -s "$G/api/audio?path=$enc" | jq -r .status); [[ "$s" == complete ]] && break; sleep 1.5; done; [[ "$s" == complete ]] && ok "Audio tab: re-measure completed" || bad "re-measure ended as $s"
# ---- Alignment (Inspector): mediaJob('align', {a, b, ...}) ----------------------------------------------------------------
r=$(submit_g /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"as\":0,\"bs\":0,\"search_s\":$(python3 -c "import random;print(round(random.uniform(10,19),3))")}"); k=$(echo "$r" | jq -r .key)
for ((i=0; i<120; i++)); do d=$(curl -s "$G/api/media/jobs/$k"); s=$(echo "$d" | jq -r .status); [[ "$s" == complete || "$s" == failed ]] && break; sleep 1; done
echo "$d" | jq -e '.status=="complete" and .result.reliable==true and (.result.offset_frames|type=="number")' >/dev/null && ok "Alignment via Gateway: offset $(echo "$d" | jq -r .result.offset_frames) frames, reliable" || bad "alignment via Gateway: $d"
# The static UI still loads and has the Inspector with captions and audio
page=$(curl -s --max-time 15 "$G/"); js=$(curl -s --max-time 30 "$G/app.js")
grep -q 'id="caption-analyze"\|caption-analyze' <<<"$page$js" && grep -q "api/audio" <<<"$js" && ok "UI static assets load (app.js has the Captions and Audio calls)" || bad "UI assets unexpected"
if [[ "${CHROME_CHECK:-0}" == 1 ]] && command -v node >/dev/null && node -e "require('puppeteer')" 2>/dev/null; then
  node "$ROOT/tests/cycle1/console-errors.js" "$G" "$(grep -Eo 'data-view="[^"]+"' <<<"$page" | sed -E 's/data-view="//; s/"$//' | sort -u | tr '\n' ' ')" && ok "no console errors on any tab" || bad "console errors in a tab"
else echo "MANUAL: open $G, Inspector: pick two files for alignment (offset shown), Captions tab (tracks, captions.zip download), Audio tab (progress, levels, Try again)."; fi
finish
