#!/usr/bin/env bash
# Shared by 04 (synthetic) and 05 (real captures): report and PSI parity cases. Needs W (scratch dir) and common.sh.
# Equal = the objects are equal after removing the volatile fields (id, ts, alarms/scte35 timestamps and whatever the L-vs-L control
# finds) AND key order is equal (report_cmp.py). The control analyses the same file twice on L; any extra field that differs between
# the two L runs is reported (NOTE) and added to the ignore list for that file, never silently.
RC_PY="$CDIR/report_cmp.py"
wait_both() { # <L id> <P id> : polls both until complete/failed; sets TL / TP (seconds since this call) and WL / WP (final status)
  local lid="$1" pid="$2" t0 i sl sp; t0=$(now_s); TL=""; TP=""; WL=""; WP=""
  for ((i=0; i<${3:-$JOB_TIMEOUT}*2; i++)); do
    [[ -z "$WL" ]] && { sl=$(curl -s --max-time 20 "$L/api/analysis/$lid" | jq -r '.status // empty'); [[ "$sl" == complete || "$sl" == failed ]] && { WL=$sl; TL=$(awk -v a="$t0" -v b="$(now_s)" 'BEGIN{printf "%.1f", b-a}'); }; }
    [[ -z "$WP" ]] && { sp=$(curl -s --max-time 20 "$P/api/analysis/$pid" | jq -r '.status // empty'); [[ "$sp" == complete || "$sp" == failed ]] && { WP=$sp; TP=$(awk -v a="$t0" -v b="$(now_s)" 'BEGIN{printf "%.1f", b-a}'); }; }
    [[ -n "$WL" && -n "$WP" ]] && return 0
    sleep 0.5
  done
  return 1
}
ignore_from_control() { # report_cmp output on stdin -> ignore paths (value differences only)
  grep -E '^  DIFF /' | grep -v 'key order\|list length' | sed -E 's/^  DIFF \/([^:]*):.*/\1/' | sed -E 's#(^|/)[0-9]+(/|$)#\1*\2#g; s#(^|/)[0-9]+(/|$)#\1*\2#g' | sort -u
}
report_case() { # label path [L analysis id already complete]
  local lbl="$1" path="$2" lid="${3:-}" l2 pid ign args=() out rc
  [[ -z "$lid" ]] && lid=$(analyze L "$path"); l2=$(analyze L "$path"); pid=$(analyze P "$path")
  [[ -n "$lid" && -n "$l2" && -n "$pid" ]] || { bad "$lbl: submit failed (L $lid, L2 $l2, P $pid)"; return 1; }
  wait_analysis L "$lid" >/dev/null; wait_both "$l2" "$pid" || { bad "$lbl: analyses did not finish (L2 '$WL', P '$WP')"; return 1; }
  local f="$W/$lbl"; f=${f// /_}
  curl -s --max-time 60 "$L/api/analysis/$lid" > "$f.L1"; curl -s --max-time 60 "$L/api/analysis/$l2" > "$f.L2"; curl -s --max-time 60 "$P/api/analysis/$pid" > "$f.P"
  echo "  $lbl: L id $lid / $l2, P id $pid; L status $(jq -r .status "$f.L1"), P status $WP; time submit-to-complete: L $TL s, P $TP s; report bytes L $(wc -c < "$f.L1" | tr -d ' ') P $(wc -c < "$f.P" | tr -d ' ')"
  eval "LAST_PID=$pid LAST_LID=$lid LAST_TL=$TL LAST_TP=$TP LAST_SIZE=$(wc -c < "$f.P" | tr -d ' ')"
  # control L vs L
  out=$(python3 -I "$RC_PY" "$f.L1" "$f.L2"); rc=$?
  if (( rc == 0 )); then ok "$lbl: L-vs-L control: the two legacy runs are equal after the volatile list (no extra volatile field)"
  else ign=$(echo "$out" | ignore_from_control); echo "$out" | head -8 | sed 's/^/    control: /'
    echo "NOTE: $lbl: L-vs-L control found extra volatile fields: $(echo $ign | tr '\n' ' ') (added to the ignore list for this file)"; [[ -n "$ign" ]] && for p in $ign; do args+=(--ignore "$p"); done; ok "$lbl: L-vs-L control done (extra volatile fields listed above)"; fi
  [[ "$(jq -r .status "$f.L1")" == "$WP" ]] && ok "$lbl: status equal ($WP)" || bad "$lbl: status L $(jq -r .status "$f.L1") P $WP"
  [[ "$(jq -r .path "$f.L1")" == "$(jq -r .path "$f.P")" && "$(jq -c .capture "$f.L1")" == "$(jq -c .capture "$f.P")" ]] && ok "$lbl: path and capture equal (capture $(jq -c .capture "$f.P" | cut -c1-60))" || bad "$lbl: path/capture differ: L $(jq -c '[.path,.capture]' "$f.L1" | cut -c1-120) P $(jq -c '[.path,.capture]' "$f.P" | cut -c1-120)"
  out=$(python3 -I "$RC_PY" "$f.L1" "$f.P" --roundtrip ${args[@]+"${args[@]}"}); rc=$?
  echo "$out" | sed 's/^/    /' | head -12
  (( rc == 0 )) && ok "$lbl: P report equals L (volatile fields removed, key order equal, stored text round-trips: raw bytes = legacy compact JSON)" || bad "$lbl: P report differs from L"
  [[ "$(jq -r .error "$f.L1")" == "$(jq -r .error "$f.P")" ]] && ok "$lbl: error field equal ($(jq -r .error "$f.P" | cut -c1-70))" || bad "$lbl: error differs: L '$(jq -r .error "$f.L1")' P '$(jq -r .error "$f.P")'"
  psi_case "$lbl" "$lid" "$pid" "$f"
}
psi_case() { # label L-id P-id file-prefix : PSI exports byte-identical (including the status of failures) and headers equal
  local lbl="$1" lid="$2" pid="$3" f="$4" n last sp tp u i cl cp urls=() k=0 bad_n=0
  n=$(jq -r '.result.sections // [] | length' "$f.P"); last=$(( n > 0 ? n-1 : 0 ))
  sp=$(jq -r '[.result.sections // [] | .[] | select(.table_id==252)] | .[0].pid // empty' "$f.P")
  urls=("psi.xml" "psi.xml?mode=generic" "psi.bin" "psi.xml?index=0" "psi.bin?index=0" "psi.xml?index=$last" "psi.bin?index=$last" "psi.bin?pid=0&table_id=0" "psi.xml?pid=0&table_id=0")
  [[ -n "$sp" ]] && urls+=("psi.bin?pid=$sp&table_id=0xFC" "psi.xml?pid=$sp&table_id=0xFC" "psi.xml?mode=generic&pid=$sp&table_id=252")
  for u in "${urls[@]}"; do
    k=$((k+1)); cl=$(curl -s --max-time 120 -D "$f.psiL.hdr" -o "$f.psiL" -w '%{http_code}' "$L/api/analysis/$lid/$u"); cp=$(curl -s --max-time 120 -D "$f.psiP.hdr" -o "$f.psiP" -w '%{http_code}' "$P/api/analysis/$pid/$u")
    local pr=""
    [[ "$cl" == "$cp" ]] || pr="status L $cl P $cp;"
    cmp -s "$f.psiL" "$f.psiP" || pr="$pr bytes differ;"
    for h in content-disposition content-type cache-control content-length; do
      [[ "$(grep -i "^$h:" "$f.psiL.hdr" | tr -d '\r' | tr 'A-Z' 'a-z')" == "$(grep -i "^$h:" "$f.psiP.hdr" | tr -d '\r' | tr 'A-Z' 'a-z')" ]] || pr="$pr header $h differs;"
    done
    [[ -z "$pr" ]] || { bad "$lbl: PSI $u: $pr (L $cl $(head -c 60 "$f.psiL") | P $cp $(head -c 60 "$f.psiP"))"; bad_n=$((bad_n+1)); }
  done
  (( bad_n == 0 )) && ok "$lbl: ${#urls[@]} PSI exports byte-identical on L and P incl. Content-Disposition (sections $n, scte pid '${sp:-none}'; last: $cp, $(wc -c < "$f.psiP" | tr -d ' ') bytes: $(head -c 50 "$f.psiP" | tr '\n' ' '))"
}
