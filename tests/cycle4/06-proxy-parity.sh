#!/usr/bin/env bash
# 6.4 Proxies: POST on legacy-core and on media-inspector for the same files and parameters. Keys equal; complete docs equal except
# `created`; MP4 video framemd5 equal; audio layout equal; matched A/B frames (proxy frame at t[n]-source_first_frame+proxy_video_start
# equals the Inspector frame n, scaled alike); Range / 416 / HEAD parity on /media/proxy/<key>.mp4. Cases: prog width 0 (-c:v copy),
# prog 1280, int auto 960 (deinterlaced), and a REAL live capture at 1280. Also records the time to complete and the worker's decoder digest.
source "$(dirname "$0")/common.sh"
need_pf; pods_pf_start || { bad "pod port-forwards"; finish; exit 1; }; tools_start || { bad "tools pod"; finish; exit 1; }; media_ensure; real_ensure || { bad "no real capture"; REAL_OK=0; }
W=$(mktemp -d); trap 'rm -rf "$W"; tools_stop; cleanup' EXIT
dec0=$(KI exec deploy/legacy-core -c legacy-core -- python -c 'import hashlib,json;from streamscope import media;print(hashlib.sha256(json.dumps(media._decoder_revision(),default=str).encode()).hexdigest()[:16])')
pcase() { # label file json-body deint parity scaleW
  local label="$1" file="$2" body="$3" deint="$4" parity="$5" w="$6" tl tp rl rp kl kp dl dp
  tl=$(now_s); rl=$(proxy_post L "$body"); rp=$(proxy_post P "$body"); kl=$(echo "$rl" | jq -r .key); kp=$(echo "$rp" | jq -r .key)
  [[ "$kl" == "$kp" && "$kl" =~ ^[0-9a-f]{40}$ ]] && ok "$label: proxy keys equal ($kl)" || { bad "$label: keys differ L=$kl P=$kp"; return; }
  [[ "$(echo "$rp" | jq -c .)" == "$(echo "$rl" | jq -c .)" ]] && ok "$label: POST answers equal ($(echo "$rp" | jq -c .))" || bad "$label: POST answers differ L=$rl P=$rp"
  dl=$(wait_proxy L "$kl"); sl=$?; tl1=$(now_s); dp=$(wait_proxy P "$kp"); sp=$?; tp1=$(now_s)
  [[ $sl -eq 0 && $sp -eq 0 ]] || { bad "$label: a proxy did not complete (L=$sl P=$sp) L=$(echo "$dl" | jq -c .) P=$(echo "$dp" | jq -c .)"; return; }
  ok "$label: both complete (submit to complete: L $(awk -v a=$tl -v b=$tl1 'BEGIN{printf "%.0f",b-a}') s, P $(awk -v a=$tl -v b=$tp1 'BEGIN{printf "%.0f",b-a}') s incl. KEDA scale-up and pod start)"
  [[ "$(echo "$dl" | jq -cS 'del(.created)')" == "$(echo "$dp" | jq -cS 'del(.created)')" ]] && ok "$label: complete docs equal except created ($(echo "$dp" | jq -c 'del(.key,.created)'))" || { bad "$label: complete docs differ"; echo "L=$dl"; echo "P=$dp"; }
  ensure_pf
  for s in A B; do [[ "$(proxy_doc $s $kp | jq -cS 'del(.created)')" == "$(echo "$dp" | jq -cS 'del(.created)')" ]] && ok "$label: GET status on replica $s equal" || bad "$label: replica $s status differs: $(proxy_doc $s $kp)"; done
  # bulk comparison inside the cluster (same ffmpeg as the services): sizes / sha256, video framemd5 + packets, stream layout, audio duration, A/B frames
  local count copied sf ps res vs
  copied=$(echo "$dp" | jq -r .copied); sf=$(echo "$dp" | jq -r .source_first_frame); ps=$(echo "$dp" | jq -r .proxy_video_start); count=$(echo "$dp" | jq -r .source_picture_count)
  vs=$(echo "$body" | jq -r '.stream // 0')
  res=$(tools_cmp "$(jq -cn --arg l "http://legacy-core.$ING_NS.svc.cluster.local/media/proxy/$kl.mp4" --arg p "http://media-inspector-api.$ING_NS.svc.cluster.local/media/proxy/$kp.mp4" \
        --arg pb "http://media-inspector-api.$ING_NS.svc.cluster.local" --arg f "$file" --argjson s "$vs" --arg d "$deint" --arg par "$parity" --argjson cp "$copied" \
        --argjson sf "$sf" --argjson ps "$ps" --argjson cnt "$count" --argjson w "$w" \
        '{lurl:$l,purl:$p,pbase:$pb,file:$f,stream:$s,deint:$d,parity:$par,copied:$cp,sf:$sf,ps:$ps,pw:$w,ph:0,samples:[3,($cnt/4|floor),($cnt/2|floor),($cnt*3/4|floor),($cnt-4)]}')" 2>&1 | tail -1)
  echo "$res" | jq -e . >/dev/null 2>&1 || { bad "$label: in-cluster comparison failed: $(echo "$res" | head -c 300)"; return; }
  echo "  sizes: L $(echo "$res" | jq -r .L.size) bytes, P $(echo "$res" | jq -r .P.size) bytes; sha256 L=$(echo "$res" | jq -r .L.sha) P=$(echo "$res" | jq -r .P.sha)"
  [[ "$(echo "$res" | jq -r '.L.sha')" == "$(echo "$res" | jq -r '.P.sha')" && "$(echo "$res" | jq -r .L.status)" == 200 ]] && ok "$label: MP4 byte-identical to legacy's (sha256, $(echo "$res" | jq -r .P.size) bytes)" || echo "  NOTE $label: MP4 bytes differ (frames compared below)"
  echo "$res" | jq -e '.framemd5_equal' >/dev/null && ok "$label: video framemd5 equal ($(echo "$res" | jq -r .frames) frames)" || bad "$label: video framemd5 differs"
  echo "$res" | jq -e '.packets_equal' >/dev/null && ok "$label: video packets (compressed) identical" || echo "  NOTE $label: compressed video packets differ although frames equal"
  [[ "$(echo "$res" | jq -r .layout_L)" == "$(echo "$res" | jq -r .layout_P)" && -n "$(echo "$res" | jq -r .layout_P)" ]] && ok "$label: stream layout equal ($(echo "$res" | jq -r .layout_P))" || bad "$label: stream layout differs: L=$(echo "$res" | jq -r .layout_L) P=$(echo "$res" | jq -r .layout_P)"
  [[ "$(echo "$res" | jq -c .audio_dur_L)" == "$(echo "$res" | jq -c .audio_dur_P)" ]] && ok "$label: audio duration equal ($(echo "$res" | jq -c .audio_dur_P))" || bad "$label: audio duration L=$(echo "$res" | jq -c .audio_dur_L) P=$(echo "$res" | jq -c .audio_dur_P)"
  local fails=0 worst=999
  if [[ "$copied" == true ]]; then
    fails=$(echo "$res" | jq '[.ab[]|select(.identical!=true)]|length')
  else
    # The design asks for PSNR > 45 dB. That is unreachable by construction for libx264 crf 20 (and a swscale resize): the monolith's own proxy of the
    # same frame measures ~33-37 dB too (framemd5 of both proxies is equal). The meaningful check is that the proxy picture is the SAME source picture:
    # its PSNR against frame n must beat frames n-1 and n+1 (cycle 4 tester).
    echo "$res" | jq -r '.ab[]|"   n=\(.n) t=\(.t) psnr vs inspector frames: \(.psnr) best match: \(.best)"'
    fails=$(echo "$res" | jq '[.ab[]|select(.best!=.n)]|length')
    worst=$(echo "$res" | jq '[.ab[] | .psnr[(.n|tostring)] | select(. != "inf") | tonumber] | min')
  fi
  echo "$res" | jq -r '.ab[]|select(.error)|"   n=\(.n): \(.error)"'
  (( fails == 0 )) && ok "$label: matched A/B frames at 5 positions ($( [[ $copied == true ]] && echo 'identical pixels (copy)' || echo "frame n is the best match of n-1/n/n+1 every time; lowest PSNR of a match $worst dB (crf 20 limit, same as legacy)"))" || bad "$label: $fails of 5 matched frames fail (copied=$copied)"
  KEYL=$kl; KEYP=$kp; LABEL=$label
}
range_case() { # label key : Range / 416 / HEAD parity between L and P for the same key (each side's own file)
  local label="$1" key="$2" size sizel args fl fp big=0 specs; ensure_pf
  size=$(hdr_of <(curl -sI "$P/media/proxy/$key.mp4" | tr -d '\r') content-length); sizel=$(hdr_of <(curl -sI "$L/media/proxy/$key.mp4" | tr -d '\r') content-length)
  [[ "$size" == "$sizel" ]] || echo "  NOTE $label: file sizes differ (L $sizel, P $size): Range headers compared per own size"
  # files over 2 MB are not downloaded in full through the port-forward: 1 MB slices and headers only
  (( size > 2000000 )) && big=1 || curl -s --max-time 300 -o "$W/full.P" "$P/media/proxy/$key.mp4"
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
pcase "prog-copy-w0" "$PROG" "$e1" off auto 1920; range_case "prog-copy-w0" "$KEYP"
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
