#!/usr/bin/env bash
# 7.1/7.4 with real content (live captures taken on STAGING legacy-core, see common.sh):
#  R1 Hallmark recording with SCTE-35 (armed scte35 trigger, pre 10 s / post 20 s; the legacy auto-analysis of the recording is the L result)
#  R2 60 s SPORTS1-VVC buffer (6 Mb/s VVC: exercises VvcScanner)    R3 60 s Hallmark buffer (20 Mb/s H.264, throughput; SKIP_R3=1 skips)
# Same equality rules as 04 (volatile list, key order, L-vs-L control, PSI byte equality).
source "$(dirname "$0")/common.sh"
need_pf
r1_ensure || { bad "no R1 (Hallmark SCTE-35 recording)"; finish; exit 1; }
r2_ensure || { bad "no R2 (SPORTS1-VVC buffer)"; finish; exit 1; }
[[ "${SKIP_R3:-0}" == 1 ]] || r3_ensure || { bad "no R3"; }
W=$(mktemp -d); trap 'rm -rf "$W"; cleanup' EXIT
source "$(dirname "$0")/parity-lib.sh"
JOB_TIMEOUT="${REAL_JOB_TIMEOUT:-900}"
report_case "R1" "$R1" "$R1_L"
f="$W/R1"; r=$(jq -c '.result | {size, dur: .duration_s, scte: .scte35_count, cmds: [.scte35[].command], crc_ok: [.scte35[].crc_ok], cc: .cc_errors, pids: (.pids|length), alarms: (.alarms|length)}' "$f.P")
echo "  R1 content: $r"; echo "$r" | jq -e '.scte >= 1' >/dev/null && ok "R1 carries real SCTE-35 ($(echo "$r" | jq -c .cmds))" || bad "R1 has no SCTE-35 event"
report_case "R2" "$R2" "$R2_L"
echo "  R2 content: $(jq -c '.result | {size, dur: .duration_s, video: [.video_structure[]|{codec,resolution,aus:.access_units}], alarms: (.alarms|length)}' "$W/R2.P" | cut -c1-300)"
[[ "$(jq -r '[.result.video_structure[].codec]|join(",")' "$W/R2.P")" == VVC ]] && ok "R2 is VVC and went through VvcScanner (video_structure codec VVC)" || bad "R2 codec: $(jq -c '[.result.video_structure[].codec]' "$W/R2.P")"
if [[ "${SKIP_R3:-0}" != 1 ]]; then report_case "R3" "$R3" "$R3_L"; echo "  R3: $(jq -r '.result.size' "$W/R3.P") bytes analysed on P in $LAST_TP s (L $LAST_TL s)"; fi
finish
