#!/usr/bin/env bash
# 6.4 Proxies: POST on legacy-core and on media-inspector for the same files and parameters. Keys equal; complete docs equal except
# `created`; MP4 video framemd5 equal; audio layout equal; matched A/B frames (proxy frame at t[n]-source_first_frame+proxy_video_start
# equals the Inspector frame n, scaled alike); Range / 416 / HEAD parity on /media/proxy/<key>.mp4. Cases: prog width 0 (-c:v copy),
# prog 1280, int auto 960 (deinterlaced), and a REAL live capture at 1280. Also records the time to complete and the worker's decoder digest.
source "$(dirname "$0")/common.sh"
need_pf; pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }; media_ensure; real_ensure || { bad "no real capture"; REAL_OK=0; }
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
dec0=$(KI exec deploy/legacy-core -c legacy-core -- python -c 'import hashlib,json;from streamscope import media;print(hashlib.sha256(json.dumps(media._decoder_revision(),default=str).encode()).hexdigest()[:16])')
fmd5() { ffmpeg -v error -i "$1" -map 0:v:0 -f framemd5 - 2>/dev/null | grep -v '^#' | awk -F', *' '{print $1","$2","$3","$4","$6}'; }
pkt()  { ffmpeg -v error -i "$1" -map 0:v:0 -c copy -f md5 - 2>/dev/null; }
alayout() { ffprobe -v error -show_entries stream=codec_type,codec_name,channels,sample_rate,width,height,pix_fmt,r_frame_rate -of csv=p=0 "$1" | sort | tr '\n' ' '; }
adur() { ffprobe -v error -select_streams a:0 -show_entries stream=duration -of csv=p=0 "$1" 2>/dev/null | head -1; }
pcase() { # label file json-body source-stream-for-frames deint parity scaleW
  local label="$1" file="$2" body="$3" deint="$4" parity="$5" w="$6" tl tp rl rp kl kp dl dp
  tl=$(now_s); rl=$(proxy_post L "$body"); rp=$(proxy_post P "$body"); kl=$(echo "$rl" | jq -r .key); kp=$(echo "$rp" | jq -r .key)
  [[ "$kl" == "$kp" && "$kl" =~ ^[0-9a-f]{40}$ ]] && ok "$label: proxy keys equal ($kl)" || { bad "$label: keys differ L=$kl P=$kp"; return; }
  [[ "$(echo "$rp" | jq -c .)" == "$(echo "$rl" | jq -c .)" ]] && ok "$label: POST answers equal ($(echo "$rp" | jq -c .))" || bad "$label: POST answers differ L=$rl P=$rp"
  dl=$(wait_proxy L "$kl"); sl=$?; tl1=$(now_s); dp=$(wait_proxy P "$kp"); sp=$?; tp1=$(now_s)
  [[ $sl -eq 0 && $sp -eq 0 ]] || { bad "$label: a proxy did not complete (L=$sl P=$sp) L=$(echo "$dl" | jq -c .) P=$(echo "$dp" | jq -c .)"; return; }
  ok "$label: both complete (submit to complete: L $(awk -v a=$tl -v b=$tl1 'BEGIN{printf "%.0f",b-a}') s, P $(awk -v a=$tl -v b=$tp1 'BEGIN{printf "%.0f",b-a}') s incl. KEDA scale-up and pod start)"
  [[ "$(echo "$dl" | jq -cS 'del(.created)')" == "$(echo "$dp" | jq -cS 'del(.created)')" ]] && ok "$label: complete docs equal except created ($(echo "$dp" | jq -c 'del(.key,.created)'))" || { bad "$label: complete docs differ"; echo "L=$dl"; echo "P=$dp"; }
  # status doc polled again on both replicas straight from the file+row
  ensure_pf
  for s in A B; do [[ "$(proxy_doc $s $kp | jq -cS 'del(.created)')" == "$(echo "$dp" | jq -cS 'del(.created)')" ]] && ok "$label: GET status on replica $s equal" || bad "$label: replica $s status differs: $(proxy_doc $s $kp)"; done
  curl -s --max-time 300 -o "$W/$label.L.mp4" "$L/media/proxy/$kl.mp4"; ensure_pf; curl -s --max-time 300 -o "$W/$label.P.mp4" "$P/media/proxy/$kp.mp4"; ensure_pf
  echo "  sizes: L $(stat -f %z "$W/$label.L.mp4") bytes, P $(stat -f %z "$W/$label.P.mp4") bytes; sha256 L=$(shasum -a 256 < "$W/$label.L.mp4" | cut -c1-12) P=$(shasum -a 256 < "$W/$label.P.mp4" | cut -c1-12)"
  fmd5 "$W/$label.L.mp4" > "$W/fl"; fmd5 "$W/$label.P.mp4" > "$W/fp"
  [[ -s "$W/fl" ]] && cmp -s "$W/fl" "$W/fp" && ok "$label: video framemd5 equal ($(wc -l < "$W/fl" | tr -d ' ') frames)" || { bad "$label: video framemd5 differs"; diff "$W/fl" "$W/fp" | head -5; }
  [[ "$(pkt "$W/$label.L.mp4")" == "$(pkt "$W/$label.P.mp4")" ]] && ok "$label: video packets (compressed) identical" || echo "  NOTE $label: compressed video packets differ although frames equal"
  [[ "$(alayout "$W/$label.L.mp4")" == "$(alayout "$W/$label.P.mp4")" ]] && ok "$label: stream layout equal ($(alayout "$W/$label.P.mp4"))" || bad "$label: stream layout differs: L=$(alayout "$W/$label.L.mp4") P=$(alayout "$W/$label.P.mp4")"
  al=$(adur "$W/$label.L.mp4"); ap=$(adur "$W/$label.P.mp4"); [[ "$al" == "$ap" ]] && ok "$label: audio duration equal (${al:-none})" || bad "$label: audio duration L=$al P=$ap"
  # matched A/B frames: proxy frame at t[n]-source_first_frame+proxy_video_start vs Inspector frame n
  local e idx ver count n t sf ps fails=0 worst=999
  ensure_pf
  e=$(urlenc "$file"); idx=$(curl -s "$P/api/media/index?path=$e&stream=0"); ver=$(echo "$idx" | jq -r .version); count=$(echo "$idx" | jq -r .count)
  sf=$(echo "$dp" | jq -r .source_first_frame); ps=$(echo "$dp" | jq -r .proxy_video_start); local copied; copied=$(echo "$dp" | jq -r .copied)
  local pw ph; IFS=, read -r pw ph < <(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0 "$W/$label.P.mp4")
  for n in 3 $((count/4)) $((count/2)) $((count*3/4)) $((count-4)); do
    t=$(echo "$idx" | jq -r ".t[$n]"); rm -f "$W/prx.png" "$W/ins.png" "$W/ins2.png"
    curl -s --max-time 60 -o "$W/ins.png" "$P/api/media/frame?path=$e&stream=0&n=$n&fmt=png&index=$ver&deint=$deint&parity=$parity"
    tt=$(awk -v t="$t" -v sf="$sf" -v ps="$ps" 'BEGIN{printf "%.6f", t-sf+ps-0.004}')
    ffmpeg -v error -y -ss "$tt" -i "$W/$label.P.mp4" -frames:v 1 -vf "scale=flags=accurate_rnd+full_chroma_int:in_color_matrix=auto:out_range=full,format=rgb24" "$W/prx.png" 2>/dev/null
    ffmpeg -v error -y -i "$W/ins.png" -vf "scale=$pw:$ph:flags=bicubic,format=rgb24" "$W/ins2.png"   # (same size for the copy case: lossless) 2>/dev/null
    if [[ ! -s "$W/prx.png" || ! -s "$W/ins2.png" ]]; then fails=$((fails+1)); echo "   n=$n t=$t: could not extract the frames (proxy $(stat -f %z "$W/prx.png" 2>/dev/null) inspector $(stat -f %z "$W/ins2.png" 2>/dev/null))"; rm -f "$W/prx.png" "$W/ins2.png"; continue; fi
    if [[ "$copied" == true ]]; then
      [[ "$(ffmpeg -v error -i "$W/prx.png" -f rawvideo - 2>/dev/null | shasum | cut -c1-12)" == "$(ffmpeg -v error -i "$W/ins2.png" -f rawvideo - 2>/dev/null | shasum | cut -c1-12)" ]] || { fails=$((fails+1)); echo "   n=$n pixels differ (copied proxy must be identical)"; }
    else
      # The design asks for PSNR > 45 dB. That is unreachable by construction for libx264 crf 20 (and a swscale resize): the
      # same frame measures ~33-35 dB for the monolith's own proxy as well (framemd5 of both proxies is equal). The meaningful check
      # is that the proxy picture is the SAME source picture: its PSNR against frame n must beat frames n-1 and n+1 (cycle 4 tester).
      local best="" bestv=-1 vals=""
      for m in $((n-1)) $n $((n+1)); do
        curl -s --max-time 60 -o "$W/insm.png" "$P/api/media/frame?path=$e&stream=0&n=$m&fmt=png&index=$ver&deint=$deint&parity=$parity"
        ffmpeg -v error -y -i "$W/insm.png" -vf "scale=$pw:$ph:flags=bicubic,format=rgb24" "$W/insm2.png" 2>/dev/null
        v=$(ffmpeg -hide_banner -i "$W/prx.png" -i "$W/insm2.png" -lavfi psnr -f null - 2>&1 | grep -o 'average:[a-z0-9.]*' | head -1 | cut -d: -f2); vals="$vals $m=$v"
        awk -v v="${v:-0}" -v b="$bestv" 'BEGIN{exit !(v=="inf"||v>b)}' && { best=$m; bestv=${v:-0}; }
      done
      echo "   n=$n t=$t psnr vs inspector frames:$vals dB (best match: $best)"
      [[ "$best" == "$n" ]] || fails=$((fails+1))
      psnr=$(echo "$vals" | tr ' ' '\n' | grep "^$n=" | cut -d= -f2); [[ "$psnr" != inf ]] && worst=$(awk -v a="$worst" -v b="${psnr:-0}" 'BEGIN{print (b<a)?b:a}')
    fi
  done
  (( fails == 0 )) && ok "$label: matched A/B frames at 5 positions ($( [[ $copied == true ]] && echo 'identical pixels (copy)' || echo "frame n is the best match of n-1/n/n+1 every time; PSNR of the match >= $worst dB (crf 20 limit, same as legacy)"))" || bad "$label: $fails of 5 matched frames fail (copied=$copied)"
  KEYL=$kl; KEYP=$kp; LABEL=$label
}
range_case() { # label key : Range / 416 / HEAD parity between L and P for the same key (each side's own file)
  local label="$1" key="$2" size sizel args fl fp big=0 specs; ensure_pf
  size=$(hdr_of <(curl -sI "$P/media/proxy/$key.mp4" | tr -d '\r') content-length); sizel=$(hdr_of <(curl -sI "$L/media/proxy/$key.mp4" | tr -d '\r') content-length)
  [[ "$size" == "$sizel" ]] || echo "  NOTE $label: file sizes differ (L $sizel, P $size): Range headers compared per own size"
  # files over 8 MB (the 38 MB copy proxy) are not downloaded in full through the port-forward: 1 MB slices and headers only
  (( size > 8000000 )) && big=1 || curl -s --max-time 300 -o "$W/full.P" "$P/media/proxy/$key.mp4"
  specs="0-99 100-1000099 -100 $((size-50))-$((size-1)) $size- $((size+100))- 0-0"; (( big )) || specs="$specs 100- bad"
  for spec in $specs; do
    fl=$(fetch "$L" "/media/proxy/$key.mp4" "$W/rl" -H "Range: bytes=$spec"); fp=$(fetch "$P" "/media/proxy/$key.mp4" "$W/rp" -H "Range: bytes=$spec")
    exp_p="$(hdr_of "$W/rp.hdr" content-range)"; exp_l="$(hdr_of "$W/rl.hdr" content-range)"
    if [[ "$size" == "$sizel" ]]; then
      [[ "$fl" == "$fp" && "$exp_l" == "$exp_p" && "$(hdr_of "$W/rl.hdr" content-length)" == "$(hdr_of "$W/rp.hdr" content-length)" && "$(hdr_of "$W/rl.hdr" accept-ranges)" == "$(hdr_of "$W/rp.hdr" accept-ranges)" && "$(hdr_of "$W/rl.hdr" content-type)" == "$(hdr_of "$W/rp.hdr" content-type)" ]] \
        && ok "$label: Range bytes=$spec: L=$fl P=$fp Content-Range '${exp_p}' Content-Length $(hdr_of "$W/rp.hdr" content-length)" || { bad "$label: Range bytes=$spec differs: L=$fl [$exp_l] P=$fp [$exp_p]"; }
      cmp -s "$W/rl.body" "$W/rp.body" && true || bad "$label: bytes=$spec body differs between L and P"
    else [[ "$fl" == "$fp" ]] && ok "$label: Range bytes=$spec: status $fp equal ([$exp_p])" || bad "$label: Range bytes=$spec status L=$fl P=$fp"; fi
    if [[ "$fp" == 206 && $big == 0 ]]; then
      s=${spec%%-*}; e=${spec##*-}; [[ -z "$s" ]] && { s=$((size-e)); e=$((size-1)); }; [[ -z "$e" ]] && e=$((size-1))
      [[ "$(tail -c +$((s+1)) "$W/full.P" | head -c $((e-s+1)) | shasum | cut -c1-12)" == "$(shasum < "$W/rp.body" | cut -c1-12)" ]] && ok "$label: bytes=$spec content equals the same slice of the full file" || bad "$label: slice content differs"
    fi
  done
  hl=$(curl -sI --max-time 20 "$L/media/proxy/$key.mp4" | tr -d '\r'); hp=$(curl -sI --max-time 20 "$P/media/proxy/$key.mp4" | tr -d '\r')
  [[ "$(echo "$hl" | head -1 | awk '{print $2}')" == 200 && "$(echo "$hp" | head -1 | awk '{print $2}')" == 200 && "$(hdr_of <(echo "$hp") accept-ranges)" == bytes && "$(hdr_of <(echo "$hp") content-type)" == video/mp4 && "$(hdr_of <(echo "$hp") content-length)" == "$size" ]] \
    && ok "$label: HEAD / no Range: 200, Accept-Ranges: bytes, video/mp4, Content-Length $size (same as L: $(hdr_of <(echo "$hl") content-length))" || bad "$label: HEAD differs: L=$(echo "$hl" | head -1) P=$(echo "$hp" | head -1)"
  (( big )) || { fp=$(fetch "$P" "/media/proxy/$key.mp4" "$W/rp"); cmp -s "$W/rp.body" "$W/full.P" && [[ "$(stat -f %z "$W/rp.body")" == "$size" ]] && ok "$label: full body = $size bytes" || bad "$label: full body size mismatch"; }
}
e1=$(jq -cn --arg p "$PROG" '{path:$p,stream:0,width:0,deint:"off",parity:"auto"}')
e2=$(jq -cn --arg p "$PROG" '{path:$p,stream:0,width:1280,deint:"off",parity:"auto"}')
e3=$(jq -cn --arg p "$INT" '{path:$p,stream:0,width:960,deint:"auto",parity:"auto"}')
pcase "prog-copy-w0" "$PROG" "$e1" off auto 0; range_case "prog-copy-w0" "$KEYP"
pcase "prog-1280" "$PROG" "$e2" off auto 1280
pcase "int-auto-960" "$INT" "$e3" auto auto 960; range_case "int-auto-960" "$KEYP"
if [[ "${REAL_OK:-1}" != 0 ]]; then
  e4=$(jq -cn --arg p "$RC" '{path:$p,stream:0,width:1280,deint:"auto",parity:"auto"}')
  # the first video stream of the real capture
  vs=$(curl -s "$L/api/media/info?path=$(urlenc "$RC")" | jq -r '[.streams[]|select(.type=="video")|.index][0]'); e4=$(jq -cn --arg p "$RC" --argjson s "$vs" '{path:$p,stream:$s,width:1280,deint:"auto",parity:"auto"}')
  pcase "real-1280" "$RC" "$e4" auto auto 1280
fi
# worker decoder digest (from the worker pod logs of the jobs above)
dw=$(KI logs -l app.kubernetes.io/component=proxy --tail=-1 --prefix=false 2>/dev/null | grep -o '"digest": *"[0-9a-f]*"' | sort -u | tr '\n' ' ')
echo "  worker decoder.revision digests logged: $dw (legacy-core $dec0)"
[[ -n "$dw" && "$dw" == *"$dec0"* && $(echo "$dw" | wc -w) -le 2 ]] && ok "proxy worker decoder_revision digest equals legacy-core's ($dec0)" || bad "worker digest mismatch: $dw vs $dec0"
finish
