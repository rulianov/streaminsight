#!/usr/bin/env bash
# G3 Ingest parity on the REAL pipeline: per (stream, hour) the key sets of samples_1s / pid_1m / srt_1m (origin legacy) equal SQLite's for ts in [window_start+1, now-20 s]; values bit-equal on a sample
# (200 random rows per stream); 0 duplicates. G8 (real part): 13 shadow probes -> 0 probe rows stored. WINDOW_H limits the compared window (default: the whole bridge window).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
b=$(bstatus); wst=$(jq '[.tables[].window_start_ts]|max' <<<"$b")
since=$(python3 -c "import sys; w=${WINDOW_H:-0}; print($wst+1 if not w else max($wst+1, $(now)-w*3600))"); until=$(python3 -c "print($(now)-20)")
echo "  window $since .. $until"
sqll s_export.py keys "$since" "$until" > /tmp/c9-keys.json || { bad "export failed"; finish; exit 1; }
out=$(KS exec -i si9-drv -- python /work/d_counts.py "$since" "$until" "real" < /tmp/c9-keys.json 2>&1)
printf '%s\n' "$out" | grep -v '^PASS:\|^FAIL:' | sed 's/^/  /'; PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
rm -f /tmp/c9-keys.json
n=$(sql "select count(*) from samples_1s where origin=2" | jq -r '.[0][0]'); [[ "$n" == 0 ]] && ok "G8: 0 probe-origin rows stored while all probes are shadow" || bad "G8: $n probe rows stored"
p=$(sql "select count(*) from pid_1m where origin=2" | jq -r '.[0][0]'); [[ "$p" == 0 ]] && ok "G8: 0 probe pid rows" || bad "G8: $p probe pid rows"
txt=$(drvr d_tool.py wmetrics "$(writer_ip):8080"); sk=$(grep '^metrics_writer_shadow_skipped_total' <<<"$txt" | awk '{print $2}'); echo "  shadow skipped since start: ${sk:-0}"
[[ "${sk:-0}" -gt 0 ]] && ok "shadow messages are being skipped (${sk})" || echo "  note: no shadow messages seen since the writer started (no probes?)"
rej=$(grep '^metrics_writer_rows_rejected_total' <<<"$txt"); [[ -z "$rej" ]] && ok "no rejected rows" || bad "rejected rows: $rej"
# G3 scratch: the same comparison on the scratch pipeline (the stand-in is the legacy side)
if KS get pod si9s-legacy >/dev/null 2>&1; then
  KS exec -i si9s-legacy -- python - <<'PY' > /tmp/c9-skeys.json
import hashlib, json, sqlite3
c = sqlite3.connect("file:/data/streamscope.db?mode=ro", uri=True)
out = {}
for table in ("metrics", "pid_metrics", "srt_metrics"):
    res = {}
    for (sid,) in c.execute(f"SELECT DISTINCT stream_id FROM {table}").fetchall():
        hours = {}
        for r in c.execute(f"SELECT CAST(ts/3600 AS INTEGER), ts{', pid' if table == 'pid_metrics' else ''} FROM {table} WHERE stream_id=?", (sid,)):
            hours.setdefault(str(r[0]), []).append(repr(r[1]) if len(r) == 2 else f"{r[1]!r}:{r[2]}")
        res[sid] = {h: [len(v), hashlib.sha256("\n".join(sorted(v)).encode()).hexdigest()] for h, v in hours.items()}
    out[table] = res
print(json.dumps(out))
PY
  s0=$(python3 -c "print($(now)-86400)"); s1=$(python3 -c "print($(now)-30)")
  out=$(KS exec -i si9-drv -- python /work/d_counts.py "$s0" "$s1" "scratch" msscratch < /tmp/c9-skeys.json 2>&1); rm -f /tmp/c9-skeys.json
  printf '%s\n' "$out" | grep -v '^PASS:\|^FAIL:' | sed 's/^/  /'; PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
fi
finish
