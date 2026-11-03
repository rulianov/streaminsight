#!/usr/bin/env bash
# 6.4 Results parity (legacy-core vs media-inspector on the same files): /api/media/index JSON exactly equal; /api/media/info equal
# before and after the index exists (gop field); /api/media/frame PNG and JPEG byte-identical (PNG pixel-identical as fallback
# verdict) incl. X-Frame-Info (except `cached`); /api/media/metrics equal JSON.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
JQN='del(.cached)'
same_json() { jq -S . "$1" > "$W/a.j" 2>/dev/null; jq -S . "$2" > "$W/b.j" 2>/dev/null; cmp -s "$W/a.j" "$W/b.j"; }
# ---- info BEFORE the index exists (fresh mtimes), index, info AFTER ----
for f in "$INT" "$DISC" "$HDR"; do
  e=$(urlenc "$f"); n=$(basename "$f")
  fetch "$L" "/api/media/info?path=$e" "$W/il" >/dev/null; fetch "$P" "/api/media/info?path=$e" "$W/ip" >/dev/null
  same_json "$W/il.body" "$W/ip.body" && ok "info $n before index: equal (gop: L=$(jq -c '[.streams[]|select(.gop!=null)]|length' "$W/il.body") P=$(jq -c '[.streams[]|select(.gop!=null)]|length' "$W/ip.body"))" || { bad "info $n before index differs"; diff "$W/a.j" "$W/b.j" | head -10; }
  vs=$(jq -r '[.streams[]|select(.type=="video")|.index][0]' "$W/il.body")
  t0=$(now_s); fetch "$L" "/api/media/index?path=$e&stream=$vs" "$W/xl" >/dev/null; t1=$(now_s); fetch "$P" "/api/media/index?path=$e&stream=$vs" "$W/xp" >/dev/null; t2=$(now_s)
  [[ "$(sha256sum < "$W/xl.body")" == "$(sha256sum < "$W/xp.body")" && -s "$W/xl.body" ]] && ok "index $n stream $vs: JSON byte-equal ($(jq -r .count "$W/xp.body") frames; build L $(awk -v a=$t0 -v b=$t1 'BEGIN{printf "%.2f",b-a}') s, P $(awk -v a=$t1 -v b=$t2 'BEGIN{printf "%.2f",b-a}') s)" || { bad "index $n differs"; same_json "$W/xl.body" "$W/xp.body" && echo "   (equal after key sorting: key order differs)"; }
  fetch "$L" "/api/media/info?path=$e" "$W/il" >/dev/null; fetch "$P" "/api/media/info?path=$e" "$W/ip" >/dev/null
  same_json "$W/il.body" "$W/ip.body" && ok "info $n after index: equal (gop L=$(jq -c '[.streams[]|select(.gop!=null)]|length' "$W/il.body") P=$(jq -c '[.streams[]|select(.gop!=null)]|length' "$W/ip.body"))" || { bad "info $n after index differs"; diff "$W/a.j" "$W/b.j" | head -10; }
done
for f in "$PROG" "$SHORT" "${STEP_FILES%% *}"; do e=$(urlenc "$f")
  fetch "$L" "/api/media/index?path=$e&stream=0" "$W/xl" >/dev/null; fetch "$P" "/api/media/index?path=$e&stream=0" "$W/xp" >/dev/null
  [[ "$(sha256sum < "$W/xl.body")" == "$(sha256sum < "$W/xp.body")" && -s "$W/xl.body" ]] && ok "index $(basename "$f"): JSON byte-equal" || bad "index $(basename "$f") differs"
done
# frame parity helper
pixsum() { ffmpeg -v error -i "$1" -f rawvideo -pix_fmt rgb24 - 2>/dev/null | shasum -a 256 | cut -c1-16; }
NF=0; NBAD=0
frame_case() { # file n fmt deint parity
  local f="$1" n="$2" fmt="$3" d="$4" par="$5" e q sl sp ext=png; e=$(urlenc "$f"); [[ $fmt == jpg ]] && ext=jpg
  q="/api/media/frame?path=$e&stream=0&n=$n&fmt=$fmt&index=$VER&deint=$d&parity=$par"
  sl=$(fetch "$L" "$q" "$W/fl"); sp=$(fetch "$P" "$q" "$W/fp"); NF=$((NF+1))
  if [[ "$sl" != 200 || "$sp" != 200 ]]; then bad "frame $(basename "$f") n=$n $fmt $d/$par: L=$sl P=$sp $(head -c 120 "$W/fp.body")"; NBAD=$((NBAD+1)); return; fi
  local why=""
  cmp -s "$W/fl.body" "$W/fp.body" || why="bytes differ"
  [[ -n "$why" && $fmt == png ]] && { cp "$W/fl.body" "$W/fl.png"; cp "$W/fp.body" "$W/fp.png"; [[ "$(pixsum "$W/fl.png")" == "$(pixsum "$W/fp.png")" ]] && why="bytes differ, PIXELS identical"; }
  [[ "$(hdr_of "$W/fl.hdr" x-frame-info | jq -cS "$JQN")" == "$(hdr_of "$W/fp.hdr" x-frame-info | jq -cS "$JQN")" ]] || why="$why; X-Frame-Info differs: L=$(hdr_of "$W/fl.hdr" x-frame-info) P=$(hdr_of "$W/fp.hdr" x-frame-info)"
  [[ "$(hdr_of "$W/fl.hdr" content-type)|$(hdr_of "$W/fl.hdr" cache-control)" == "$(hdr_of "$W/fp.hdr" content-type)|$(hdr_of "$W/fp.hdr" cache-control)" ]] || why="$why; Content-Type/Cache-Control differ"
  if [[ -n "$why" ]]; then bad "frame $(basename "$f") n=$n $fmt $d/$par: $why"; NNB=1; NBAD=$((NBAD+1)); fi
}
frames_for() { # file deint-list(space sep "mode:parity")
  local f="$1" e idx; e=$(urlenc "$f"); idx=$(curl -s "$P/api/media/index?path=$e&stream=0"); VER=$(echo "$idx" | jq -r .version)
  local count key mid; count=$(echo "$idx" | jq -r .count)
  key=$(echo "$idx" | jq -r '[.types|to_entries[]|select(.value=="I" or .value=="IDR" or .value=="I(closed)")|.key]|map(select(.>2))|.[0] // empty')
  [[ -z "$key" || "$key" == null ]] && key=$((count/4))   # a single-IDR GOP (hevc sample): any mid frame
  mid=$((count/2)); local ns="0 1 $((key-1)) $key $mid $((count-1))"
  for dp in $2; do for fmt in png jpg; do for n in $ns; do frame_case "$f" "$n" "$fmt" "${dp%%:*}" "${dp##*:}"; done; done; done
  echo "  $(basename "$f"): count=$count key=$key, n in {$ns}, modes {$2}"
}
b0=$NBAD; frames_for "$PROG" "off:auto"; frames_for "$INT" "off:auto auto:auto bwdif:tff yadif:bff"; frames_for "$DISC" "off:auto"; frames_for "$HDR" "off:auto"
(( NBAD == b0 )) && ok "frame parity: $NF frame requests (png+jpg x 6 n x deint modes) byte-identical incl. X-Frame-Info and headers" || bad "frame parity: $NBAD of $NF differ"
# cached flag consistency: a repeat is a cache hit on both
e=$(urlenc "$PROG"); q="/api/media/frame?path=$e&stream=0&n=0&fmt=png&index=$(curl -s "$P/api/media/index?path=$e&stream=0" | jq -r .version)&deint=off&parity=auto"
fetch "$P" "$q" "$W/c" >/dev/null; hdr_of "$W/c.hdr" x-frame-info | jq -e '.cached==true' >/dev/null && ok "repeat request: X-Frame-Info cached=true ($(hdr_of "$W/c.hdr" x-frame-info | head -c 120))" || bad "repeat request not cached"
# metrics
V=$(urlenc "$PROG"); I=$(urlenc "$INT"); S1=$(urlenc "${STEP_FILES%% *}")
for spec in "a=$V&as=0&an=100&b=$I&bs=0&bn=100" "a=$V&as=0&an=100&b=$V&bs=0&bn=103" "a=$I&as=0&an=50&b=$I&bs=0&bn=60&deint=bwdif&parity=tff"; do
  sl=$(fetch "$L" "/api/media/metrics?$spec" "$W/ml"); sp=$(fetch "$P" "/api/media/metrics?$spec" "$W/mp")
  [[ "$sl" == 200 && "$sp" == 200 ]] && same_json "$W/ml.body" "$W/mp.body" && ok "metrics equal: $(jq -c . "$W/mp.body" | head -c 150)" || { bad "metrics differ L=$sl P=$sp"; head -c 200 "$W/ml.body"; echo; head -c 200 "$W/mp.body"; echo; }
done
# a P-side single-line view of which pod served what (affinity is on: forwarded responses carry the owner's X-SI-Pod)
echo "  X-SI-Pod of the last request: $(hdr_of "$W/c.hdr" x-si-pod)"
finish
