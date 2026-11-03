#!/usr/bin/env bash
# 6.4 Results parity: the same request to legacy-core (L) and media-batch (M), polled to completion.
#  align: result exactly equal; captions: result equal except artifacts[].bytes of decoder logs and captions.zip, artifacts
#  byte-identical via GET /api/media/captions/{key}/{file} (zip: member names + CRC), Range 206; audio: result equal
#  except `generated`. The job keys differ by design (media version 2, cache_dir); the audio keys must be equal.
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
# ---- alignment (synthetic pair; reversed pair; non-default search_s) -----------------------------------------------------
source "$(dirname "$0")/parity-lib.sh"
align_case "align A->B" "{\"a\":\"$ALA\",\"b\":\"$ALB\"}"
align_case "align B->A" "{\"a\":\"$ALB\",\"b\":\"$ALA\"}"
align_case "align with as/bs/search_s" "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"as\":0,\"bs\":0,\"search_s\":10}"
# Failed jobs: a stream index that is not video -> status failed with the same error text on both
fr=$(submit L /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"as\":1}"); fk=$(echo "$fr" | jq -r .key); gr=$(submit M /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"as\":1}"); gk=$(echo "$gr" | jq -r .key)
wait_job L "$fk" > "$W/f.L.json"; wait_job M "$gk" > "$W/f.M.json"
[[ "$(jq -S 'del(.key,.progress)' "$W/f.L.json")" == "$(jq -S 'del(.key,.progress)' "$W/f.M.json")" && "$(jq -r .status "$W/f.M.json")" == failed ]] && ok "failed align: same doc and error ($(jq -r .error "$W/f.M.json"))" || bad "failed align differs: $(jq -c . "$W/f.L.json") vs $(jq -c . "$W/f.M.json")"
# a failed job is re-run by an identical request on M (failed rows are replaced), as legacy does
r=$(submit M /api/media/align "{\"a\":\"$ALA\",\"b\":\"$ALB\",\"as\":1}"); [[ "$(echo "$r" | jq -r .status)" =~ ^(queued|running)$ ]] && ok "re-request of a failed align queues it again" || bad "failed align not re-queued: $r"
wait_job M "$gk" >/dev/null
# Cache hit: the identical request again returns the complete doc at once (202), on both
for s in L M; do r=$(curl -s -w ' %{http_code}' -X POST -H 'Content-Type: application/json' -d "{\"a\":\"$ALA\",\"b\":\"$ALB\"}" "$(base_of $s)/api/media/align"); [[ "$r" == *'"status":"complete"'*' 202' ]] && ok "$s: repeat align -> 202 complete (cache hit)" || bad "$s: repeat align: $(head -c 200 <<<"$r")"; done
# ---- captions ---------------------------------------------------------------------------------------------------------------
caption_case cc "$CC"
# captions on a file without captions (the align clip: video + audio, no caption data)
caption_case nocc "$ALA"
# ---- audio ------------------------------------------------------------------------------------------------------------------
audio_case short "$AUS"
audio_case "video+audio" "$ALA"
finish
