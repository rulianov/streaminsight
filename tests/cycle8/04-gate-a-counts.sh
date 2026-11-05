#!/usr/bin/env bash
# 10.3 Gate A, counts and identity on the REAL pipeline: SQL-L (read-only SQLite) vs the legacy-origin rows of the scte35 database over a closed window
# [window_start_ts + 1, now - 10 s]; per-(stream, command) counts, (id, ts) set, sha256(data), columns. Then the native rows vs the ts-analysis reports.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
wait_lag 60 || bad "not caught up"
b=$(bstatus); wst=$(jq .window_start_ts <<<"$b")
sleep 12; U=$(python3 -c "import time;print(time.time()-10)"); S=$(python3 -c "print($wst+1)")
age=$(python3 -c "print(round(($U-$wst)/3600,2))"); echo "  window age ${age} h (the design asks for >= 6 h; the 24 h soak repeats this on the whole window)"
f=$(mktemp)
for i in 1 2 3 4; do sqll s_dump.py "$S" "$U" > "$f" 2>/dev/null && jq -e . "$f" >/dev/null 2>&1 && break; sleep 2; done
echo "  SQL-L rows in window: $(jq length "$f")"
out=$(K -n "$STG_NS" exec -i si8-drv -- python /work/d_counts.py "$S" "$U" "real window" < "$f" 2>&1); rm -f "$f"
printf '%s\n' "$out" | grep -v '^PASS:\|^FAIL:' | sed 's/^/  /'
PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
# no backfill: no service row with ts < window start (legacy origin), and legacy rows older than the window exist only in L
cnt=$(KS exec si8-drv -- python -c "
import os,psycopg
c=psycopg.connect(os.environ['SC_DB_URL']);print(c.execute(\"select count(*) from scte35 where origin='legacy' and ts < %s\",($wst,)).fetchone()[0])")
[[ "$cnt" == 0 ]] && ok "no backfill: 0 legacy-origin rows older than window_start_ts" || bad "$cnt legacy rows before the window"
# ids: native ids >= 1e9, legacy ids < 1e9
KS exec si8-drv -- python -c "
import os,psycopg
c=psycopg.connect(os.environ['SC_DB_URL'])
a=c.execute(\"select count(*) from scte35 where (origin='legacy') <> (id < 1000000000)\").fetchone()[0]
n=c.execute(\"select count(*) from scte35 where origin<>'legacy' and id < 1000000000\").fetchone()[0]
print(a,n)" | grep -q '^0 0$' && ok "id spaces disjoint (legacy < 1e9 <= native)" || bad "id space overlap"
# native rows vs ts-analysis reports
drv_checks d_native.py reports
finish
