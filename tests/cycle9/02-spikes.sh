#!/usr/bin/env bash
# G2 / spikes S1 (float order) and S2 (pid order) on the real data: per stream, 24 h of the three tables are copied read-only from legacy (mode=ro, one stream, short transactions) into a scratch SQLite built
# by the baseline Store DDL, loaded into PostgreSQL schema msspike through the writer code path, and the baseline queries are compared byte for byte (python -m metrics_service.spike).
# Pass: identical bytes. If S1 fails the coder switches the affected aggregates to Python accumulation in ts order (design 8.1). STREAMS="a b" overrides the default (first 2 + the SRT streams).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
v=$(sqllr s_export.py version); echo "  legacy-side SQLite: $(jq -r .sqlite <<<"$v") (run the spike in the same SQLite the legacy-core image uses; staging measured 3.40.1)"
all=$(sqllr s_export.py streams)
srt=$(drvr d_tool.py http http://legacy-core.streaminsight-ingest.svc.cluster.local/api/status | jq -r '[.streams[]|select((.protocol // "")|test("srt|rist";"i"))|.id][0:1]|join(" ")')
STREAMS="${STREAMS:-$(jq -r '.[0:2]|join(" ")' <<<"$all") $srt}"; echo "  streams: $STREAMS"
now_ts=$(now)
for s in $STREAMS; do
  since=$(python3 -c "print($now_ts-24*3600)")
  sqll s_export.py db /work/export.db "$s" "$since" "$now_ts" | jq -c . | sed 's/^/  copy: /'
  K -n "$ING_NS" exec si9-sqll -- cat /work/export.db | KS exec -i si9-drv -- sh -c 'cat > /work/export.db'
  out=$(KS exec si9-drv -- python -m metrics_service.spike --legacy-db /work/export.db --stream "$s" --hours 24 --until "$now_ts" --schema msspike 2>&1)
  printf '%s\n' "$out" | sed 's/^/  /' | cut -c1-260
  grep -q 'S1/S2: PASS' <<<"$out" && ok "S1/S2 stream $s: identical bytes (metric_series x6 buckets, bitrate_series, pid_rows, srt_history)" || bad "S1/S2 stream $s differs"
  KI exec si9-sqll -- rm -f /work/export.db; KS exec si9-drv -- rm -f /work/export.db
done
finish
