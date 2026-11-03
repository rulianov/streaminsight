#!/usr/bin/env bash
# 6.5 Delete in use: active recording (delegated to legacy-core), running analysis in legacy-core and in ts-analysis (in-use checker), success shape, metadata
# removal; legacy-core unreachable (scratch pod): 503, nothing deleted; in-use checker unreachable (scratch pod): 503.
source "$(dirname "$0")/common.sh"
tools_start; media_ensure || exit 1
cap=$(LX sh -c "ls -S $CAPS/hallmark-*-buffer.ts 2>/dev/null | head -1")
[[ -n "$cap" ]] || { bad "no hallmark buffer capture to copy (run 04 first)"; finish; exit 1; }
LX sh -c "test -s $CAPS/si5-big.ts || { cat $cap $cap $cap $cap > $CAPS/si5-big.ts; }" && ok "large capture si5-big.ts ready ($(LX sh -c "stat -c %s $CAPS/si5-big.ts") bytes)"
while IFS= read -r line; do case "$line" in TRACK\ *) track_file "${line#TRACK }";; TRACKA*) echo "$line" | awk '{print $2" "$3}' >> /tmp/si5-analyses.txt;; DELETED*) n=$(cat_sql "SELECT count(*) FROM capture_meta WHERE path=%s" "${line#DELETED }"); [[ "$n" == 0 ]] && ok "catalog metadata row of the deleted capture is gone from PostgreSQL" || bad "capture_meta row still there ($n)";; PASS:*) ok "${line#PASS: }";; FAIL:*) bad "${line#FAIL: }";; *) echo "  $line";; esac; done < <(T delete.py "$LSVC" "$PSVC" "$GSVC" "$CAPS" "$RUN")
# 4. legacy-core unreachable / in-use checker unreachable (scratch pods)
scr_pod ct5-scr-down '{"CAT_LEGACY_URL":"http://10.43.255.250:9","CAT_IMPORT_INTERVAL_S":"0","CAT_INUSE_URLS":"[\"http://10.43.255.251:9\"]"}' || { bad "scratch pod failed"; finish; exit 1; }
S=$(scr_url ct5-scr-down); echo "  scratch pod $S"
LX sh -c "echo x > $CAPS/si5-$RUN-del.ts"; sleep 1
out=$(Tb scratch_down.py "$S" "$CAPS/si5-$RUN-del.ts"); echo "$out" | absorb
LX test -f "$CAPS/si5-$RUN-del.ts" && ok "the file is still there after both refusals" || bad "file was deleted"
scr_pod ct5-scr-down2 '{"CAT_LEGACY_URL":"http://10.43.255.250:9","CAT_IMPORT_INTERVAL_S":"0","CAT_INUSE_URLS":"[]"}'
S2=$(scr_url ct5-scr-down2); out=$(Tb scratch_down.py "$S2" "$CAPS/si5-$RUN-del.ts" legacy-only); echo "$out" | absorb
LX test -f "$CAPS/si5-$RUN-del.ts" && ok "file intact after the legacy-down refusal" || bad "file was deleted"
scr_cleanup
finish
