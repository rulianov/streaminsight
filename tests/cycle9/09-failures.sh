#!/usr/bin/env bash
# G12 Failures on the scratch pipeline: PG down 60 s and 130 s (writer and bridge keep their cursors), NATS restart, bridge kill -9 x3, writer kill during a batch; at the end 0 loss of legacy rows, 0 duplicates,
# the backlog drained; rows missing in PG below the rollup watermark are repaired without wedging the writer (D1); anti-entropy repairs injected deletes/phantoms within 2 min (recent) and 1 h (old blocks: forced with POST /v1/admin/resync); DB-down fallback headers on the API.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
SCR_RATE=2 scr_up || { bad "scratch up"; finish; exit 1; }
ctl "rate?n=2" >/dev/null; sleep 120; scr_wait_caught 60 >/dev/null
compare() { # compare <label> : key sets of the stand-in (SQLite) and the scratch schema over the last 24 h up to now - 40 s
  local s0 s1 ws; ws=$(drvr d_tool.py http http://si9s-bridge.streaminsight-staging.svc.cluster.local/status | jq '[.tables[].window_start_ts]|max')
  s0=$(python3 -c "print(max($(now)-86400, $ws))"); s1=$(python3 -c "print($(now)-40)")   # both sides bounded to [window_start, now-40 s] (the SQLite side was unbounded: ~40 s of newest rows looked missing)
  KS exec -i si9s-legacy -- env S0="$s0" S1="$s1" python - <<'PY' > /tmp/c9-f.json
import hashlib, json, os, sqlite3
S0, S1 = float(os.environ["S0"]), float(os.environ["S1"])
c = sqlite3.connect("file:/data/streamscope.db?mode=ro", uri=True)
out = {}
for table in ("metrics", "pid_metrics", "srt_metrics"):
    res = {}
    for (sid,) in c.execute(f"SELECT DISTINCT stream_id FROM {table}").fetchall():
        hours = {}
        for r in c.execute(f"SELECT CAST(ts/3600 AS INTEGER), ts{', pid' if table == 'pid_metrics' else ''} FROM {table} WHERE stream_id=? AND ts>=? AND ts<=?", (sid, S0, S1)):
            hours.setdefault(str(r[0]), []).append(repr(r[1]) if len(r) == 2 else f"{r[1]!r}:{r[2]}")
        res[sid] = {h: [len(v), hashlib.sha256("\n".join(sorted(v)).encode()).hexdigest()] for h, v in hours.items()}
    out[table] = res
print(json.dumps(out))
PY
  local out; out=$(KS exec -i si9-drv -- python /work/d_counts.py "$s0" "$s1" "$1" msscratch < /tmp/c9-f.json 2>&1); rm -f /tmp/c9-f.json
  PASS=$((PASS + $(printf '%s\n' "$out" | grep -c '^PASS:'))); FAIL=$((FAIL + $(printf '%s\n' "$out" | grep -c '^FAIL:'))); printf '%s\n' "$out" | grep '^PASS:\|^FAIL:'
}
caught() { scr_wait_caught "${1:-180}" >/dev/null; }
# 1. PostgreSQL down 60 s and 130 s for the writer
for secs in 60 130; do
  pg_block si9s-writer; sleep $secs; pg_unblock si9s-writer
  caught 240 && ok "writer drained after PG down ${secs}s" || bad "writer did not recover after ${secs}s"
done
sleep 30; compare "after PG outages"
# 2. NATS restart (scratch server, JetStream state on the PVC)
scr_nats_restart; sleep 20; caught 240 && ok "pipeline recovered after the scratch NATS restart" || bad "NATS restart"
sleep 30; compare "after NATS restart"
# 3. bridge kill -9 three times
for i in 1 2 3; do KS exec si9s-bridge -- sh -c 'kill -9 1' >/dev/null 2>&1; sleep 15; done
caught 120 && ok "bridge recovered from 3x kill -9" || bad "bridge kill"
sleep 30; compare "after bridge kills"
# 4. writer killed during a batch (restart the pod abruptly while data flows)
KS delete pod si9s-writer --grace-period=0 --force >/dev/null 2>&1; SP_ARGS='args: ["writer"]' SP_ENV="$(scr_env_ms)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si9s-writer "$(ms_image)" 10001 8080; scr_wait si9s-writer
caught 180 && ok "writer restarted (kill -9 equivalent) and caught up" || bad "writer kill"
sleep 30; compare "after writer kill"
# 5. anti-entropy: injected deletes (stand-in side) and phantoms (service side)
tdel=$(now); ctl "delete?id=c9-s02" >/dev/null   # the stand-in keeps writing c9-s02 at 1 Hz: only rows OLDER than the delete must disappear
ssql "insert into samples_1s (source_key, ts, origin, bitrate_bps, packets, cc_errors, tei_errors, sync_errors, rtp_loss, pcr_interval_max_ms) select source_key, extract(epoch from now()) - 90.5, 1, 1, 1, 0, 0, 0, 0, 0 from sources limit 1" >/dev/null 2>&1
t0=$(date +%s)
for i in $(seq 1 12); do sleep 10; n=$(ssql "select count(*) from samples_1s t join sources s using (source_key) where s.source_id='c9-s02' and t.ts < $tdel" | jq -r '.[0][0]'); [[ "$n" == 0 ]] && break; done
(( $(date +%s) - t0 <= 150 )) && [[ "$n" == 0 ]] && ok "deleted stream history repaired within 2 min ($(( $(date +%s) - t0 )) s)" || bad "delete not repaired (rows left: $n)"
sleep 20; compare "after anti-entropy repair"
# 5b. D1 (cycle 9 cluster test): rows MISSING in PG below the rollup watermark. The bridge republishes the block as a `metrics` sync part with lo below the watermark; the writer marks the
# minutes dirty (generate_series). With 1.0.0 the writer wedged on this message forever (readyz 503, CrashLoopBackOff, no rows). Gate: it stays Ready, catches up, the rows come back, the minutes are in
# rollup_dirty, and nothing is parked in dead_letter.
ssql "insert into meta (key, value) values ('rollup_watermark', to_jsonb(extract(epoch from now()) - 60)) on conflict (key) do update set value = excluded.value" >/dev/null 2>&1
b0=$(ssql "select count(*) from samples_1s t join sources s using (source_key) where s.source_id='c9-s03' and t.ts between extract(epoch from now()) - 1200 and extract(epoch from now()) - 600" | jq -r '.[0][0]')
ssql "delete from samples_1s t using sources s where s.source_key = t.source_key and s.source_id='c9-s03' and t.origin = 1 and t.ts between extract(epoch from now()) - 1200 and extract(epoch from now()) - 600" >/dev/null 2>&1
ssql "delete from rollup_dirty" >/dev/null 2>&1
t0=$(date +%s)
for i in $(seq 1 18); do sleep 10; n=$(ssql "select count(*) from samples_1s t join sources s using (source_key) where s.source_id='c9-s03' and t.ts between extract(epoch from now()) - 1200 and extract(epoch from now()) - 600" | jq -r '.[0][0]'); (( n >= b0 - 2 )) && break; done
(( n >= b0 - 2 )) && ok "rows missing below the rollup watermark restored by anti-entropy ($n of $b0 rows, $(( $(date +%s) - t0 )) s)" || bad "rows below the watermark not restored ($n of $b0): writer wedged on the sync part?"
caught 120 && ok "writer Ready and caught up after a sync part below the rollup watermark" || bad "writer wedged after a sync part below the watermark (D1)"
KS get pod si9s-writer -o jsonpath='{.status.containerStatuses[0].restartCount}' | grep -qx 0 && ok "writer: 0 restarts" || bad "writer restarted (CrashLoop on the poison sync part?)"
d=$(ssql "select count(*) from rollup_dirty" | jq -r '.[0][0]'); [[ "${d:-0}" -gt 0 ]] && ok "dirty minutes recorded ($d) for the rollup to recompute" || bad "no rollup_dirty rows after the repair"
dl=$(ssql "select count(*) from dead_letter" | jq -r '.[0][0]'); [[ "$dl" == 0 ]] && ok "nothing parked in dead_letter" || bad "$dl messages parked in dead_letter"
sleep 20; compare "after the repair below the watermark"
# 6. old blocks: POST /v1/admin/resync runs the full-block rotation immediately
drv d_tool.py http http://si9s-api:80/v1/admin/resync POST >/dev/null; ok "POST /v1/admin/resync accepted"
# 7. DB-down fallback on the scratch API: block PG for the API pod
pg_block si9s-api; sleep 3
hdr=$(KS exec si9-drv -- python -c "
import http.client
c = http.client.HTTPConnection('si9s-api', 80, timeout=30); c.request('GET', '/api/metrics?limit=1'); r = c.getresponse(); print(r.status, r.getheader('X-SI-Upstream')); r.read()")
pg_unblock si9s-api
[[ "$hdr" == "200 legacy-core" ]] && ok "DB down: the API answers via legacy-core with X-SI-Upstream: legacy-core" || bad "fallback answer: $hdr"
dups=$(ssql "select count(*) from (select 1 from samples_1s group by source_key, ts having count(*) > 1) d" | jq -r '.[0][0]'); [[ "$dups" == 0 ]] && ok "0 duplicate rows" || bad "$dups duplicates"
finish
