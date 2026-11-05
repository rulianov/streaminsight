#!/usr/bin/env bash
# 24 h shadow evaluation (design 11.2 SH, R2). Reads ConfigMaps cycle12-shadow-results and cycle12-r2-samples. The window is [H0, H0+24h) where H0 (epoch, a whole hour) is the key
# window_start_epoch of cycle12-shadow-results. Prints "SHADOW WINDOW NOT COMPLETE" until the :05 job after H0+24h has stored the 24th record; then runs d_final.py (criteria of section 11:
# bitrate mean difference < 0.1 %, counters, alarm codes, socket drops, SRT stats, telemetry health, R2). Also compares the production reconnect counters (GET /api/status only) with the
# snapshot taken at the window start (script 17-window-start.sh).
source "$(dirname "$0")/common.sh"
H0=$(KI get cm cycle12-shadow-results -o jsonpath='{.data.window_start_epoch}'); [[ -n "$H0" ]] || { echo "no window_start_epoch: run 17-window-start.sh"; exit 2; }
END=$((H0+86400)); NOW=$(date +%s)
nrec=$(KI get cm cycle12-shadow-results -o json | jq --argjson a "$H0" --argjson b "$END" '[.data|to_entries[]|select(.key|startswith("h-"))|.key|ltrimstr("h-")|tonumber|select(. > $a and . <= $b)]|length')
echo "  window $(date -u -r "$H0" +%FT%TZ) .. $(date -u -r "$END" +%FT%TZ); hourly records in it: $nrec/24"
if (( nrec < 24 )); then
  echo "  SHADOW WINDOW NOT COMPLETE: the last record (hour ending $(date -u -r "$END" +%T)Z) is written by the :05 job after that hour; rerun after $(date -u -r "$((END+600))" +%FT%TZ)."
  bad "24 h shadow window not complete ($nrec/24 records)"; finish; exit 1
fi
KI get cm cycle12-shadow-results -o json > "$LOCAL/shadow-cm.json"; KI get cm cycle12-r2-samples -o json > "$LOCAL/r2-cm.json"; KI get pods -l streaminsight.io/fixture=cycle12 -o json > "$LOCAL/pods.json"
python3 "$CDIR/d_final.py" "$LOCAL/shadow-cm.json" "$LOCAL/r2-cm.json" "$H0" --pods "$LOCAL/pods.json" | tee "$LOCAL/final-report.txt"
rc=${PIPESTATUS[0]}
[[ $rc == 0 ]] && ok "shadow criteria" || bad "shadow criteria failed (see report)"
# pods and restarts at the end of the window
KI get pods -l streaminsight.io/fixture=cycle12 --no-headers | grep -v c12-synth | awk '{print "  "$1" "$3" restarts="$4}' | head -20
[[ "$(KI get pods -l streaminsight.io/fixture=cycle12 -o json | jq '[.items[]|select(.metadata.name|test("c12-synth")|not)|.status.containerStatuses[0].restartCount]|add')" == 0 ]] && ok "0 probe container restarts during the window" || bad "probe containers restarted"
# production unchanged
prod_snapshot end > "$LOCAL/prod-end.tsv"; if [[ -f "$LOCAL/prod-window-start.tsv" ]]; then diff <(awk '{print $1,$2,$3}' "$LOCAL/prod-window-start.tsv") <(awk '{print $1,$2,$3}' "$LOCAL/prod-end.tsv") >/dev/null && ok "production /api/status: status and reconnect counters unchanged over the window" || { echo "  production changes (id status reconnects):"; diff <(awk '{print $1,$2,$3}' "$LOCAL/prod-window-start.tsv") <(awk '{print $1,$2,$3}' "$LOCAL/prod-end.tsv") | sed 's/^/    /'; bad "production counters changed over the window (compare with staging legacy and the transport alarms)"; }; fi
finish
