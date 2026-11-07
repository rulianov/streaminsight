#!/usr/bin/env bash
# G2 / spikes S1 (float order) and S2 (pid order) on the real data: per stream, 24 h of the three tables are copied read-only from legacy (mode=ro, one stream, short transactions) into a scratch SQLite built
# by the baseline Store DDL, loaded into PostgreSQL schema msspike through the writer code path, and the baseline queries are compared byte for byte (python -m metrics_service.spike).
# Pass: identical bytes. If S1 fails the coder switches the affected aggregates to Python accumulation in ts order (design 8.1). STREAMS="a b" overrides the default (first 2 + the SRT streams).
source "$(dirname "$0")/common.sh"

# Chunked copy si9-sqll:<file> -> si9-drv:<file>: gzip + base64, 512 KiB raw chunks, each chunk retried on its own, sha256 verified at the end.
# (A single `kubectl exec cat` of the 14 MB export was cut by the API connection, websocket 1006, and left a truncated SQLite.)
copy_export() {
  local f="$1" sum n i chunk=524288 tries
  KI exec si9-sqll -- sh -c "gzip -c $f > $f.gz && sha256sum $f | cut -d' ' -f1 > $f.sha && stat -c %s $f.gz" > "$CDIR/.gzsize" || return 1
  n=$(cat "$CDIR/.gzsize"); sum=$(KI exec si9-sqll -- cat $f.sha); rm -f "$CDIR/.gzsize"
  KS exec si9-drv -- sh -c ": > $f.gz.b64" || return 1
  for ((i=0; i*chunk<n; i++)); do
    for tries in 1 2 3 4 5; do
      KI exec si9-sqll -- sh -c "dd if=$f.gz bs=$chunk skip=$i count=1 2>/dev/null | base64 -w0" 2>/dev/null \
        | KS exec -i si9-drv -- sh -c "cat > $f.chunk.$i" 2>/dev/null && break
      sleep 2
    done
    [[ $tries -le 5 ]] || return 1
  done
  KS exec si9-drv -- sh -c "i=0; : > $f.gz; while [ \$i -lt $i ]; do base64 -d $f.chunk.\$i >> $f.gz; rm -f $f.chunk.\$i; i=\$((i+1)); done; gunzip -f $f.gz && sha256sum $f | cut -d' ' -f1" > "$CDIR/.gotsum" || return 1
  [[ "$(tail -1 "$CDIR/.gotsum")" == "$sum" ]]; local rc=$?; rm -f "$CDIR/.gotsum"; return $rc
}
tools_up || { bad tools; finish; exit 1; }
v=$(sqllr s_export.py version); echo "  legacy-side SQLite: $(jq -r .sqlite <<<"$v") (run the spike in the same SQLite the legacy-core image uses; staging measured 3.40.1)"
all=$(sqllr s_export.py streams)
srt=$(drvr d_tool.py http http://legacy-core.streaminsight-ingest.svc.cluster.local/api/status | jq -r '[.streams[]|select((.protocol // "")|test("srt|rist";"i"))|.id][0:1]|join(" ")')
STREAMS="${STREAMS:-$(jq -r '.[0:2]|join(" ")' <<<"$all") $srt}"; echo "  streams: $STREAMS"
now_ts=$(now)
for s in $STREAMS; do
  since=$(python3 -c "print($now_ts-24*3600)")
  sqll s_export.py db /work/export.db "$s" "$since" "$now_ts" | jq -c . | sed 's/^/  copy: /'
  copy_export /work/export.db || { bad "export copy for $s failed (checksum)"; continue; }
  out=$(KS exec si9-drv -- python -m metrics_service.spike --legacy-db /work/export.db --stream "$s" --hours 24 --until "$now_ts" --schema msspike 2>&1)
  printf '%s\n' "$out" | sed 's/^/  /' | cut -c1-260
  grep -q 'S1/S2: PASS' <<<"$out" && ok "S1/S2 stream $s: identical bytes (metric_series x6 buckets, bitrate_series, pid_rows, srt_history)" || bad "S1/S2 stream $s differs"
  KI exec si9-sqll -- sh -c 'rm -f /work/export.db /work/export.db.gz /work/export.db.sha'; KS exec si9-drv -- rm -f /work/export.db
done
finish
