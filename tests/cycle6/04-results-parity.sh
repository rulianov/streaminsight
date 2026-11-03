#!/usr/bin/env bash
# 7.4 Results parity on synthetic files: S1 (4 SCTE-35 cues with one bad CRC, 1 CC error), a second copy of S1, 188-byte aligned random
# bytes and a 0-byte .ts (the failure/edge paths). POST /api/analyze on P, poll to the end, compare with L's analysis of the same path
# (see parity-lib.sh for the equality rules, the L-vs-L control and the PSI checks).
source "$(dirname "$0")/common.sh"
need_pf; media_ensure
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
source "$(dirname "$0")/parity-lib.sh"
report_case "S1" "$S1"
f="$W/S1"; r=$(jq -c '.result | {scte: .scte35_count, crc_bad: ([.scte35[]|select(.crc_ok==false)]|length), cc: .cc_errors, sections: (.sections|length), pcr_pid, streams: (.streams|length)}' "$f.P")
echo "  S1 content: $r"
[[ "$(echo "$r" | jq -c '[.scte,.crc_bad,.cc]')" == "[4,1,1]" ]] && ok "S1 holds what was injected: 4 SCTE-35 events (1 with a bad CRC) and 1 CC error" || bad "S1 content unexpected: $r"
[[ "$(jq -r '.id' "$f.P")" -ge $ID_BASE ]] && ok "P analysis id $(jq -r .id "$f.P") is >= the id base" || bad "P id below base"
[[ "$(jq -r 'keys_unsorted|join(",")' "$f.P")" == "id,ts,path,status,result,error,capture" ]] && ok "detail keys in legacy order: id,ts,path,status,result,error,capture" || bad "detail key order: $(jq -r 'keys_unsorted|join(",")' "$f.P")"
report_case "S1 copy" "$LINK"
report_case "random bytes" "$RAND"
echo "  random: L $(jq -c '{status,error,size:.result.size,packets:.result.packets,sync:.result.sync_errors}' "$W/random_bytes.L1")"
report_case "empty file" "$EMPTY"
echo "  empty: L $(jq -c '{status,error}' "$W/empty_file.L1")"
# PSI on a failed analysis (if the edge files failed) and on an unknown id: both give 'no PSI/SI sections stored'
for lbl in random_bytes empty_file; do
  if [[ "$(jq -r .status "$W/$lbl.P")" == failed ]]; then
    pid=$(jq -r .id "$W/$lbl.P"); lid=$(jq -r .id "$W/$lbl.L1")
    a=$(curl -s "$L/api/analysis/$lid/psi.xml"); b=$(curl -s "$P/api/analysis/$pid/psi.xml")
    [[ "$a" == "$b" && "$a" == *"no PSI/SI sections stored"* ]] && ok "PSI of the failed analysis ($lbl): same text on L and P: $a" || bad "PSI on failed analysis $lbl: L '$a' P '$b'"
  fi
done
a=$(curl -s "$L/api/analysis/999999999/psi.bin"); b=$(curl -s "$P/api/analysis/999999999/psi.bin")
[[ "$a" == "$b" && "$a" == *"no PSI/SI sections stored"* ]] && ok "PSI of an unknown id: same text on L and P" || bad "PSI unknown id: '$a' vs '$b'"
# local-id PSI error cases (P rows): index out of range, no match filter, bad int
pid=$(jq -r .id "$W/S1.P"); lid=$(jq -r .id "$W/S1.L1")
for u in "psi.xml?index=999" "psi.bin?index=999" "psi.xml?pid=0x1FFF" "psi.bin?pid=zz" "psi.bin?pid=0&table_id=zz" "psi.xml?index=-1" "psi.xml?index=x" "psi.xml?mode=bogus" "psi.bin?table_id=0x42"; do
  cl=$(curl -s -o "$W/e.L" -w '%{http_code}' "$L/api/analysis/$lid/$u"); cp=$(curl -s -o "$W/e.P" -w '%{http_code}' "$P/api/analysis/$pid/$u")
  [[ "$cl" == "$cp" ]] && cmp -s "$W/e.L" "$W/e.P" && ok "S1 $u: $cl equal ($(head -c 60 "$W/e.P"))" || bad "S1 $u: L $cl '$(head -c 80 "$W/e.L")' P $cp '$(head -c 80 "$W/e.P")'"
done
finish
