#!/usr/bin/env bash
# Multicast storm check: the 6 staging multicast inputs (sports1 hbo tsn SPORTS2 euronews la) were reported with bitrate 0 and NO_SIGNAL every 10 s (finding F1, ~52k alarms/day).
# Now: are they receiving, and is the alarm rate back to normal (SQL-L rates per hour / per code over the last 24 h; read-only)?
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
cat > "${TMPDIR:-/tmp}/s_rate.py" <<'PY'
import json, sqlite3, time
c = sqlite3.connect("file:/var/lib/streamscope/streamscope.db?mode=ro", uri=True, timeout=5)
c.execute("PRAGMA query_only=1")
now = time.time()
out = {}
for h in (1, 6, 24):
    out[f"last_{h}h"] = c.execute("SELECT count(*), sum(code='NO_SIGNAL') FROM alarms WHERE ts > ?", (now - h * 3600,)).fetchone()
out["no_signal_by_stream_24h"] = c.execute("SELECT stream_id, count(*) FROM alarms WHERE code='NO_SIGNAL' AND ts > ? GROUP BY 1 ORDER BY 2 DESC", (now - 86400,)).fetchall()
out["last_no_signal_ts_ago_s"] = [(r[0], round(now - r[1])) for r in c.execute("SELECT stream_id, max(ts) FROM alarms WHERE code='NO_SIGNAL' GROUP BY 1").fetchall()]
out["hourly_24h"] = c.execute("SELECT cast((? - ts)/3600 as int) h, count(*) FROM alarms WHERE ts > ? GROUP BY 1 ORDER BY 1", (now, now - 86400)).fetchall()
print(json.dumps(out))
PY
KI exec -i si7-sqll -- sh -c 'cat > /work/s_rate.py' < "${TMPDIR:-/tmp}/s_rate.py"
r=$(sqllr s_rate.py); echo "$r" | jq -c '.' | cut -c1-900
st=$(drv d_tool.py http http://legacy-core.streaminsight-ingest.svc/api/status)
echo "$st" | jq -r '[.streams[] | select(.id as $i | ["sports1","hbo","tsn","SPORTS2","euronews","la"] | index($i)) | "\(.id): status=\(.status) bitrate_bps=\(.metrics.bitrate_bps // 0 | floor) packets=\(.metrics.packets // 0)"] | .[]' | sed 's/^/  input /'
nz=$(echo "$st" | jq '[.streams[] | select(.id as $i | ["sports1","hbo","tsn","SPORTS2","euronews","la"] | index($i)) | select((.metrics.bitrate_bps // 0) > 0)] | length')
[[ "$nz" == 6 ]] && ok "all 6 staging multicast inputs receive (bitrate_bps > 0)" || bad "only $nz of 6 multicast inputs receive"
n1=$(echo "$r" | jq '.last_1h[1] // 0'); t1=$(echo "$r" | jq '.last_1h[0]')
echo "  last hour: $t1 alarms, $n1 NO_SIGNAL (storm rate was ~2,150/h overall, ~358/h per input)"
python3 -c "import sys; sys.exit(0 if $n1 < 300 else 1)" && ok "NO_SIGNAL storm over: $n1 NO_SIGNAL alarms in the last hour (storm: ~2,150)" || bad "NO_SIGNAL still frequent: $n1 in the last hour"
python3 -c "import sys; sys.exit(0 if $t1 < 1000 else 1)" && ok "alarm rate normal: $t1 alarms in the last hour ($(python3 -c "print(round($t1/60,1))")/min; storm ~36/min)" || bad "alarm rate high: $t1/h"
finish
