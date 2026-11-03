#!/usr/bin/env bash
# Shared by 04 (synthetic) and 05 (real captures): parity cases. Needs W (scratch dir) and common.sh.
align_case() { # label body
  local lr mr lk mk t0 tl tm
  t0=$(now_s); lr=$(submit L /api/media/align "$2"); lk=$(echo "$lr" | jq -r .key); mr=$(submit M /api/media/align "$2"); mk=$(echo "$lr$mr" | jq -rs '.[1].key')
  [[ "$(echo "$mr" | jq -r .status)" =~ ^(queued|running)$ && "$(echo "$mr" | jq -r .task)" == align ]] && ok "$1: M POST answered with a queued doc" || bad "$1: M POST answered $mr"
  wait_job L "$lk" > "$W/al.L.json"; l=$?; tl=$(now_s); wait_job M "$mk" > "$W/al.M.json"; m=$?; tm=$(now_s)
  [[ $l -eq 0 && $m -eq 0 ]] || { bad "$1: a job did not complete (L=$l M=$m): $(jq -c '{s:.status,e:.error}' "$W/al.L.json") $(jq -c '{s:.status,e:.error}' "$W/al.M.json")"; return; }
  if [[ "$(jq -S .result "$W/al.L.json")" == "$(jq -S .result "$W/al.M.json")" ]]; then
    ok "$1: result exactly equal (offset_frames $(jq .result.offset_frames "$W/al.M.json"), reliable $(jq .result.reliable "$W/al.M.json"), similarity $(jq .result.similarity "$W/al.M.json")) [submit to complete: L $(awk -v a="$t0" -v b="$tl" 'BEGIN{printf "%.0f", b-a}') s, M $(awk -v a="$t0" -v b="$tm" 'BEGIN{printf "%.0f", b-a}') s incl. KEDA scale-up and pod start]"
  else bad "$1: results differ"; diff <(jq -S .result "$W/al.L.json") <(jq -S .result "$W/al.M.json") | head -20; fi
  [[ "$(jq -S 'del(.key,.progress)' "$W/al.L.json" | jq -S 'del(.result)')" == "$(jq -S 'del(.key,.progress)' "$W/al.M.json" | jq -S 'del(.result)')" ]] && ok "$1: job doc fields equal (status, task)" || bad "$1: doc fields differ"
  # the second poll of a finished job is served from the cache file
  [[ "$(job_status M "$mk")" == complete ]] && ok "$1: GET jobs/<key> on M is complete" || bad "$1: GET jobs on M not complete"
}
dl() { # side key file dest [extra curl args]
  local s="$1" k="$2" f="$3" d="$4"; shift 4
  curl -s --max-time 60 "$@" -o "$d" -D "$d.hdr" "$(base_of "$s")/api/media/captions/$k/$f"
}
caption_case() { # label path
  local lr mr lk mk n
  lr=$(submit L /api/media/captions "{\"path\":\"$2\"}"); lk=$(echo "$lr" | jq -r .key); mr=$(submit M /api/media/captions "{\"path\":\"$2\"}"); mk=$(echo "$mr" | jq -r .key)
  wait_job L "$lk" > "$W/cap.L.json"; l=$?; wait_job M "$mk" > "$W/cap.M.json"; m=$?
  [[ $l -eq 0 && $m -eq 0 ]] || { bad "$1: a job did not complete (L=$l M=$m)"; return; }
  FILTER='.result | .artifacts |= map(if (.file|test("^decoder-.*\\.log$")) or .file=="captions.zip" then del(.bytes) else . end)'
  if [[ "$(jq -S "$FILTER" "$W/cap.L.json")" == "$(jq -S "$FILTER" "$W/cap.M.json")" ]]; then ok "$1: result equal (except decoder-log and captions.zip byte counts)"
  else bad "$1: results differ"; diff <(jq -S "$FILTER" "$W/cap.L.json") <(jq -S "$FILTER" "$W/cap.M.json") | head -20; fi
  [[ "$(jq -c '[.result.artifacts[].file]|sort' "$W/cap.L.json")" == "$(jq -c '[.result.artifacts[].file]|sort' "$W/cap.M.json")" ]] && ok "$1: artifact name sets equal ($(jq '.result.artifacts|length' "$W/cap.M.json") files)" || bad "$1: artifact name sets differ"
  mkdir -p "$W/$1.L" "$W/$1.M"
  for f in $(jq -r '.result.artifacts[].file' "$W/cap.M.json"); do
    dl L "$lk" "$f" "$W/$1.L/$f"; dl M "$mk" "$f" "$W/$1.M/$f"
  done
  # (drop the .hdr side files from the comparison directories)
  mkdir -p "$W/$1.hdr"; mv "$W/$1.L"/*.hdr "$W/$1.hdr/" 2>/dev/null; for f in "$W/$1.M"/*.hdr; do mv "$f" "$W/$1.hdr/M.$(basename "$f")"; done
  out=$(python3 -I "$CDIR/compare_captions.py" "$W/$1.L" "$W/$1.M"); rc=$?; echo "  $out"
  [[ $rc -eq 0 ]] && ok "$1: every artifact byte-identical (zip: names+CRC; decoder logs excluded)" || bad "$1: artifact differences"
  cmp -s "$W/$1.L/report.json" "$W/$1.M/report.json" && ok "$1: report.json byte-identical" || bad "$1: report.json differs"
  # headers and Range
  f=$(jq -r '.result.artifacts[]|select(.file|endswith(".srt"))|.file' "$W/cap.M.json" | head -1)
  [[ -n "$f" ]] || f=report.json
  for s in L M; do k=$lk; [[ $s == M ]] && k=$mk
    curl -s --max-time 30 -r 0-9 -o "$W/range.$s" -D "$W/range.$s.hdr" "$(base_of $s)/api/media/captions/$k/$f"
    c=$(head -1 "$W/range.$s.hdr" | awk '{print $2}'); n=$(wc -c < "$W/range.$s" | tr -d ' ')
    [[ "$c" == 206 && "$n" == 10 ]] && ok "$1: $s Range 0-9 of $f -> 206, 10 bytes" || bad "$1: $s Range -> $c, $n bytes"
  done
  for h in content-disposition cache-control content-type accept-ranges; do
    a=$(grep -i "^$h:" "$W/range.L.hdr" | tr -d '\r' | tr 'A-Z' 'a-z'); b=$(grep -i "^$h:" "$W/range.M.hdr" | tr -d '\r' | tr 'A-Z' 'a-z')
    [[ "$a" == "$b" ]] && ok "$1: header $h equal ($b)" || bad "$1: header $h: L='$a' M='$b'"
  done
  [[ "$(code "$L/api/media/captions/$lk/nonexistent.txt")" == "$(code "$M/api/media/captions/$mk/nonexistent.txt")" ]] && ok "$1: unknown export status equal on L and M" || bad "$1: unknown export status differs"
  curl -s "$M/api/media/captions/$mk/nonexistent.txt" > "$W/e.M"; curl -s "$L/api/media/captions/$lk/nonexistent.txt" > "$W/e.L"; cmp -s "$W/e.L" "$W/e.M" && ok "$1: unknown export body equal ($(cat "$W/e.M"))" || bad "$1: unknown export body: L=$(cat "$W/e.L") M=$(cat "$W/e.M")"
  [[ "$(jq -c '.result.warnings' "$W/cap.M.json")" == "[]" ]] && ok "$1: warnings == []" || echo "NOTE: $1 warnings: $(jq -c '.result.warnings' "$W/cap.M.json")"
}
audio_case() { # label path
  local lr mr
  lr=$(submit L /api/audio "{\"path\":\"$2\"}"); mr=$(submit M /api/audio "{\"path\":\"$2\"}")
  [[ "$(echo "$lr" | jq -r .key)" == "$(echo "$mr" | jq -r .key)" ]] && ok "$1: audio keys equal ($(echo "$mr" | jq -r .key | cut -c1-12)...)" || bad "$1: audio keys differ"
  [[ "$(echo "$mr" | jq -r .status)" == running && "$(echo "$mr" | jq -r .progress)" == 0.0 ]] && ok "$1: M POST -> running, progress 0.0 (DB column queued is not exposed)" || bad "$1: M POST answered $mr"
  wait_audio L "$2" > "$W/au.L.json"; l=$?; wait_audio M "$2" > "$W/au.M.json"; m=$?
  [[ $l -eq 0 && $m -eq 0 ]] || { bad "$1: audio did not complete (L=$l M=$m)"; return; }
  D='del(.result.generated)'
  [[ "$(jq -S "$D" "$W/au.L.json")" == "$(jq -S "$D" "$W/au.M.json")" ]] && ok "$1: audio doc equal except generated ($(jq -c '.result.streams|length' "$W/au.M.json") streams)" || { bad "$1: audio docs differ"; diff <(jq -S "$D" "$W/au.L.json") <(jq -S "$D" "$W/au.M.json") | head -20; }
  # force: M deletes the cache and re-runs; the doc is running again
  r=$(curl -s -X POST -H 'Content-Type: application/json' -d "{\"path\":\"$2\",\"force\":true}" "$M/api/audio"); [[ "$(echo "$r" | jq -r .status)" == running ]] && ok "$1: force -> running again on M" || bad "$1: force answered $r"
  wait_audio M "$2" > "$W/au.M2.json" && [[ "$(jq -S "$D" "$W/au.L.json")" == "$(jq -S "$D" "$W/au.M2.json")" ]] && ok "$1: forced re-run result equal" || bad "$1: forced re-run differs"
}
