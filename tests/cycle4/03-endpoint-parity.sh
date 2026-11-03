#!/usr/bin/env bash
# 6.3 Endpoint and error parity: same status, same body (and Content-Type / Cache-Control) on legacy-core and media-inspector.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
cmpget() { # label path-with-query
  local sl sp
  sl=$(fetch "$L" "$2" "$W/l"); sp=$(fetch "$P" "$2" "$W/p")
  if [[ "$sl" == "$sp" ]] && cmp -s "$W/l.body" "$W/p.body" && [[ "$(hdr_of "$W/l.hdr" content-type)" == "$(hdr_of "$W/p.hdr" content-type)" ]] \
     && [[ "$(hdr_of "$W/l.hdr" cache-control)" == "$(hdr_of "$W/p.hdr" cache-control)" ]]; then
    ok "$1: $sl $(head -c 90 "$W/p.body" | tr '\n' ' ')"
  else bad "$1: L=$sl P=$sp"; echo "   L: $(head -c 200 "$W/l.body")"; echo "   P: $(head -c 200 "$W/p.body")"; echo "   ct L=$(hdr_of "$W/l.hdr" content-type) P=$(hdr_of "$W/p.hdr" content-type) cc L=$(hdr_of "$W/l.hdr" cache-control) P=$(hdr_of "$W/p.hdr" cache-control)"; fi
}
cmppost() { # label path json
  local rl rp
  rl=$(post "$L" "$2" "$3"); rp=$(post "$P" "$2" "$3")
  if [[ "$rl" == "$rp" ]]; then ok "$1: $(echo "$rl" | head -1) $(echo "$rl" | sed -n 2p | head -c 90)"
  else bad "$1"; echo "   L: $(echo "$rl" | tr '\n' ' ' | head -c 220)"; echo "   P: $(echo "$rp" | tr '\n' ' ' | head -c 220)"; fi
}
V=$(urlenc "$PROG"); A=$(urlenc "$SHORT")
for ep in info index; do
  cmpget "$ep without path" "/api/media/$ep"
  cmpget "$ep path outside roots (/etc/hosts)" "/api/media/$ep?path=$(urlenc /etc/hosts)"
  cmpget "$ep traversal" "/api/media/$ep?path=$(urlenc "$UP/../../../etc/hosts")"
  cmpget "$ep nonexistent" "/api/media/$ep?path=$(urlenc $UP/si4-nope.ts)"
done
cmpget "index stream=x" "/api/media/index?path=$V&stream=x"
cmpget "index stream=1 (audio)" "/api/media/index?path=$V&stream=1"
cmpget "index stream=9" "/api/media/index?path=$V&stream=9"
cmpget "index stream=-1" "/api/media/index?path=$V&stream=-1"
cmpget "frame without path" "/api/media/frame"
cmpget "frame without n" "/api/media/frame?path=$V&stream=0"
cmpget "frame n=-1" "/api/media/frame?path=$V&stream=0&n=-1"
cmpget "frame n=count (500)" "/api/media/frame?path=$V&stream=0&n=500"
cmpget "frame n=abc" "/api/media/frame?path=$V&stream=0&n=abc"
cmpget "frame index=999" "/api/media/frame?path=$V&stream=0&n=0&index=999"
cmpget "frame deint=foo" "/api/media/frame?path=$V&stream=0&n=0&deint=foo"
cmpget "frame parity=foo" "/api/media/frame?path=$V&stream=0&n=0&parity=foo"
cmpget "frame audio stream" "/api/media/frame?path=$V&stream=1&n=0"
cmpget "metrics without params" "/api/media/metrics"
cmpget "metrics without an" "/api/media/metrics?a=$V&as=0&b=$V&bs=0&bn=0"
cmpget "metrics a outside roots" "/api/media/metrics?a=$(urlenc /etc/hosts)&an=0&b=$V&bn=0"
cmppost "proxy {}" /api/media/proxy '{}'
cmppost "proxy width 720" /api/media/proxy "{\"path\":\"$SHORT\",\"width\":720}"
cmppost "proxy width x" /api/media/proxy "{\"path\":\"$SHORT\",\"width\":\"x\"}"
cmppost "proxy width null (TypeError)" /api/media/proxy "{\"path\":\"$SHORT\",\"width\":null}"
cmppost "proxy deint foo" /api/media/proxy "{\"path\":\"$SHORT\",\"deint\":\"foo\"}"
cmppost "proxy parity foo" /api/media/proxy "{\"path\":\"$SHORT\",\"parity\":\"foo\"}"
cmppost "proxy stream x" /api/media/proxy "{\"path\":\"$SHORT\",\"stream\":\"x\"}"
cmppost "proxy outside roots" /api/media/proxy '{"path":"/etc/hosts"}'
cmppost "proxy nonexistent" /api/media/proxy "{\"path\":\"$UP/si4-nope.ts\"}"
cmppost "proxy invalid JSON" /api/media/proxy 'not json'
# JSON array body: legacy's handler thread dies on AttributeError (the client sees a reset, status 000); the service answers 400.
# Deliberate, benign deviation (service catches AttributeError): accepted when L drops the connection and P answers 400.
rl=$(post "$L" /api/media/proxy '[1]'); rp=$(post "$P" /api/media/proxy '[1]')
[[ "$rl" == "$rp" || ( "$(echo "$rl" | head -1)" == 000 && "$(echo "$rp" | head -1)" == 400 ) ]] && ok "proxy JSON array: L=$(echo "$rl" | head -1) P=$(echo "$rp" | head -1) (legacy drops the connection, service answers 400)" || bad "proxy JSON array: L=$rl P=$rp"
cmpget "GET proxy/xyz (invalid key)" "/api/media/proxy/xyz"
cmpget "GET proxy/<40 zeros> (missing)" "/api/media/proxy/$Z40"
cmpget "GET proxy/<40 upper-case hex>" "/api/media/proxy/$(echo $Z40 | tr 0 A)"
cmpget "GET /media/proxy/<40 zeros>.mp4 (not ready)" "/media/proxy/$Z40.mp4"
cmpget "GET /media/proxy/xyz.mp4 (invalid key)" "/media/proxy/xyz.mp4"
cmpget "GET /media/proxy/abc (404 status only)" "/media/proxy/abc"
cmpget "GET /api/media/proxy (404 status only)" "/api/media/proxy"
cmpget "GET /api/media/proxy/ (empty key)" "/api/media/proxy/"
cmppost "POST /api/media/info (404 JSON)" /api/media/info '{}'
cmppost "POST /api/media/frame (404 JSON)" /api/media/frame '{}'
cmppost "POST /api/media/proxy/$Z40 (404 JSON)" "/api/media/proxy/$Z40" '{}'
# body > 1 MiB
head -c 1100000 /dev/zero | tr '\0' 'a' > "$W/big"; printf '{"path":"%s","pad":"' "$SHORT" > "$W/big.json"; cat "$W/big" >> "$W/big.json"; printf '"}' >> "$W/big.json"
for ex in "" "-H Expect:"; do   # curl adds `Expect: 100-continue` for bodies > 1 MiB; also without it
  rl=$(curl -s --max-time 30 $ex -X POST -H 'Content-Type: application/json' --data-binary @"$W/big.json" -w '\n%{http_code}' "$L/api/media/proxy"); rp=$(curl -s --max-time 30 $ex -X POST -H 'Content-Type: application/json' --data-binary @"$W/big.json" -w '\n%{http_code}' "$P/api/media/proxy")
  [[ "$rl" == "$rp" && "$rl" == *"request body too large"* ]] && ok "body > 1 MiB (${ex:-with Expect: 100-continue}): $(echo "$rl" | tr '\n' ' ' | head -c 100)" || { bad "body > 1 MiB (${ex:-Expect}) differs"; echo "L=$rl"; echo "P=$rp"; }
  p_pf_start; legacy_pf_start
done
# success shapes at least agree on the error-free status codes
cmpget "info on the short clip: status" "/api/media/info?path=$A" 
# HEAD equals GET
sl=$(curl -sI -o /dev/null -w '%{http_code}' --max-time 20 "$L/api/media/info?path=$A"); sp=$(curl -sI -o /dev/null -w '%{http_code}' --max-time 20 "$P/api/media/info?path=$A"); [[ "$sl" == "$sp" ]] && ok "HEAD /api/media/info: $sl on both" || bad "HEAD info L=$sl P=$sp"
# Extra headers the service adds
fetch "$P" "/api/media/info?path=$A" "$W/x" >/dev/null; [[ "$(hdr_of "$W/x.hdr" x-served-by)" == media-inspector && -n "$(hdr_of "$W/x.hdr" x-si-pod)" ]] && ok "X-Served-By: media-inspector, X-SI-Pod: $(hdr_of "$W/x.hdr" x-si-pod)" || bad "missing X-Served-By / X-SI-Pod"
finish
