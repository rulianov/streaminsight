#!/usr/bin/env bash
# 10.9 failure emulation on the SCRATCH pipeline only (NetworkPolicies on scratch pods; the shared NATS / PostgreSQL / legacy-core are never touched):
#   (legacy down = the stand-in pod is deleted for a moment)
#   O1 bridge cut from NATS ($OUT_NATS s)         O2 ingest cut from PostgreSQL ($OUT_PG s)         O3 API with PostgreSQL down, fallback=true  (answers equal the stand-in's, X-SI-* headers)
#   O4 same, fallback=false (503)                 O5 PostgreSQL AND legacy down (bounded answer)    O6 stream gap (ingest cut from NATS, EVENTS purged below the cursor)
OUT_NATS="${OUT_NATS:-120}"; OUT_PG="${OUT_PG:-300}"
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
tally() { while read -r l; do case "$l" in PASS*) ok "${l#PASS: }";; FAIL*) bad "${l#FAIL: }";; *) echo "  $l";; esac; done; }
cmpP() { drv d_cmp.py --wait "${2:-90}" --label "$1" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^  //' | tally; }
M() { drv d_tool.py metric "$1" "$2"; }
KS get pod si8s-api >/dev/null 2>&1 || scr_up >/dev/null 2>&1 || { bad "scratch pipeline"; finish; exit 1; }
sc_ctl "rate?n=3" >/dev/null; sleep 25; scr_wait_caught 60 >/dev/null; cmpP "baseline before the outages" 30
# ---- O1 bridge <-> NATS
echo "  --- O1 bridge NATS outage ${OUT_NATS}s"
r0=$(scr_restarts si8s-bridge); scr_cut si8s-bridge nats >/dev/null; sleep "$OUT_NATS"
st=$(drv d_tool.py http http://si8s-bridge/status | jq -c '{lag_s,last_error,cursor_id,legacy_max_id}'); echo "  during: bridge $st; legacy $(sc_ctl status | jq -c '{max_id,rows}')"
# F3 (bridge 1.1.1): lag_s = age of the oldest unpublished row while publishing fails, and the backlog is visible (cursor_id < legacy_max_id)
jq -e ".lag_s >= $OUT_NATS * 0.6 and .cursor_id < .legacy_max_id and (.last_error != null)" <<<"$st" >/dev/null && ok "F3 O1: bridge lag_s grows during the NATS cut and the backlog is visible ($(jq -c '{lag_s,cursor_id,legacy_max_id}' <<<"$st"))" || bad "F3 O1: bridge lag_s did not grow / backlog not visible during the NATS cut: $st"
scr_restore si8s-bridge nats; sleep 3
t=$(scr_wait_caught 120) && ok "O1 bridge and service caught up ${t} s after the outage ended" || bad "O1 not caught up 120 s after the outage"
[[ "$(scr_restarts si8s-bridge)" == "$r0" ]] && ok "O1 bridge did not restart during the outage" || echo "  info: O1 bridge restarts $r0 -> $(scr_restarts si8s-bridge) (a restart resumes from KV)"
cmpP "O1 after the NATS outage: P == stand-in, no duplicates" 90
# ---- O2 ingest <-> PostgreSQL
echo "  --- O2 ingest PostgreSQL outage ${OUT_PG}s"
i0=$(scr_restarts si8s-ingest); scr_cut si8s-ingest pg | tail -1; sleep "$OUT_PG"
ps_=$(drv d_tool.py http http://si8s-api/v1/scte35/stats | jq -c '{ingest_lag_s,ingest_status_stale,last_seq,stream_last_seq}')
jq -e ".ingest_lag_s >= $OUT_PG * 0.6" <<<"$ps_" >/dev/null && ok "F3 O2: ingest_lag_s in /v1/scte35/stats grows during the PostgreSQL cut ($ps_)" || bad "F3 O2: ingest_lag_s did not grow during the PostgreSQL cut: $ps_"
im=$(M si8s-ingest:80 scte35_ingest_lag_seconds); python3 -c "import sys; sys.exit(0 if float('${im:-0}') >= $OUT_PG*0.6 else 1)" && ok "F3 O2: gauge scte35_ingest_lag_seconds >= 60% of the cut (${im} s)" || bad "F3 O2: gauge scte35_ingest_lag_seconds ${im} during the cut"
echo "  during: ingest log tail: $(KS logs si8s-ingest --tail=3 2>/dev/null | cut -c1-200 | tr '\n' '|')"; echo "  stream/legacy: $(sc_ctl status | jq -c '{max_id,rows}'), P rows $(drv d_tool.py pstats 2>/dev/null | head -c 0)"
scr_restore si8s-ingest pg; sleep 3
t=$(scr_wait_caught 150) && ok "O2 caught up ${t} s after PostgreSQL returned (ingest backs off up to 30 s)" || bad "O2 not caught up 150 s after the outage"
[[ "$(scr_restarts si8s-ingest)" == "$i0" ]] && ok "O2 ingest survived the outage without a restart (retry with backoff)" || echo "  info: O2 ingest restarts $i0 -> $(scr_restarts si8s-ingest)"
cmpP "O2 after the PostgreSQL outage: P == stand-in, no duplicates" 90
# ---- O3/O4/O5 API with PostgreSQL down
echo "  --- O3 API, PostgreSQL down, fallback=true"
sc_ctl "rate?n=0" >/dev/null; sleep 3; scr_wait_caught 40 >/dev/null
scr_cut si8s-api pg | tail -1; sleep 2
cat > "${TMPDIR:-/tmp}/o3.py" <<'PY'
import sys, time
from lib8 import check, finish, http_req
L, P = ("si8s-legacy", 80), ("si8s-api", 80)
mode = sys.argv[1]
for path in ("/api/scte35?limit=50", "/api/scte35/facets", "/api/scte35?pid=1010&limit=20"):
    t0 = time.time(); sp, hp, bp, tp = http_req(P, path); sl, hl, bl, tl = http_req(L, path)
    if mode == "fallback":
        check(sp == sl == 200 and bp == bl, f"O3 {path}: DB down -> body equal to the stand-in's (legacy-core) answer ({len(bp)} B, {tp*1000:.0f} ms)", f"P={sp} L={sl} {bp[:80]!r}")
        check(hp.get("x-si-upstream") == "legacy-core" and hp.get("x-si-partial") == "scte35-native", f"O3 {path}: headers X-SI-Upstream=legacy-core, X-SI-Partial=scte35-native", str({k: v for k, v in hp.items() if k.startswith("x-")}))
    else:
        check(sp == 503 and bp.strip() == b'{"error":"database unavailable"}', f"O4 {path}: fallback=false -> 503 database unavailable ({tp*1000:.0f} ms)", f"{sp} {bp[:80]!r}")
s, h, b, t = http_req(P, "/v1/scte35/stats")
check(s == 503 and b"database unavailable" in b, f"/v1/scte35/stats never falls back: 503 ({t*1000:.0f} ms)", f"{s} {b[:80]!r}")
s, h, b, t = http_req(P, "/healthz")
check(s == 200, "O3 /healthz stays 200 (liveness does not depend on PostgreSQL)", str(s))
s, h, b, t = http_req(P, "/readyz")
print(f"info: /readyz with PostgreSQL down -> {s} ({t*1000:.0f} ms)")
finish()
PY
KS exec -i si8-drv -- sh -c 'cat > /work/o3.py' < "${TMPDIR:-/tmp}/o3.py"
drv_checks o3.py fallback
echo "  --- O5 PostgreSQL AND legacy down"
KS delete pod si8s-legacy --wait=true >/dev/null 2>&1; sleep 3
cat > "${TMPDIR:-/tmp}/o5.py" <<'PY'
import time
from lib8 import check, finish, http_req
P = ("si8s-api", 80)
for path in ("/api/scte35?limit=50", "/api/scte35/facets"):
    t0 = time.time(); s, h, b, t = http_req(P, path, timeout=60)
    check(s in (502, 503) and t < 15, f"O5 {path}: both dependencies down -> {s} in {t:.1f} s (bounded, no hang)", f"{s} {b[:100]!r}")
finish()
PY
KS exec -i si8-drv -- sh -c 'cat > /work/o5.py' < "${TMPDIR:-/tmp}/o5.py"; drv_checks o5.py
scr_legacy_pod >/dev/null 2>&1; scr_restore si8s-api pg; sleep 3
code=$(drv d_tool.py http "http://si8s-api/api/scte35?limit=5" >/dev/null 2>&1 && echo 200 || echo bad); [[ $code == 200 ]] && ok "O3 API serves from PostgreSQL again after the cut (same process, restarts $(scr_restarts si8s-api))" || bad "O3 API did not recover"
echo "  --- O4 fallback=false"
SCR_FALLBACK=false; SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_sc)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si8s-api "$(sc_image)" 10001 8080; scr_wait si8s-api
scr_cut si8s-api pg | tail -1; sleep 2; drv_checks o3.py nofallback; scr_restore si8s-api pg
SCR_FALLBACK=true; SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_sc)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si8s-api "$(sc_image)" 10001 8080; scr_wait si8s-api
# ---- O6 stream gap
echo "  --- O6 stream gap"
sc_ctl "rate?n=3" >/dev/null; sleep 10; scr_wait_caught 40 >/dev/null
g0=$(M si8s-ingest:80 scte35_native_gap_messages_total); gs0=$(M si8s-ingest:80 scte35_ingest_gap_stream_messages_total); p0=$(M si8s-ingest:80 scte35_events_rejected_total)
scr_cut si8s-ingest nats >/dev/null; sleep 3
# 6 native (ts-analysis shaped) events + the writer's legacy rows accumulate while the ingest cannot read, then EVENTS is purged below the newest sequence
cat > "${TMPDIR:-/tmp}/o6.py" <<'PY'
import asyncio, json, time, uuid, nats
from lib8 import jget
async def main():
    nc = await nats.connect("nats://si8s-nats:4222"); js = nc.jetstream()
    r = jget(("si8s-legacy", 80), "/api/scte35?limit=1")[1][0]["data"]
    aid = 9_500_000 + int(time.time()) % 1000
    for i in range(6):
        e = {"schema": "si.scte35.event", "v": 1, "id": str(uuid.uuid4()), "ts": time.time(), "source_id": "file:si8-gap.ts", "producer": "ts-analysis@1.1.0",
             "data": {"origin": "file", "analysis_id": aid, "path": "/x/si8-gap.ts", "event": dict(r, timestamp=time.time())}}
        await js.publish("si.v1.scte35.event", json.dumps(e).encode(), headers={"Nats-Msg-Id": f"ts-analysis/{aid}/scte35/{i}"})
    await asyncio.sleep(20)
    si = await js.stream_info("EVENTS")
    await js.purge_stream("EVENTS", seq=si.state.last_seq)       # keeps only the newest message: everything the ingest has not read is gone
    si = await js.stream_info("EVENTS"); print("purged; first_seq", si.state.first_seq, "last_seq", si.state.last_seq)
    await nc.close()
asyncio.run(main())
PY
KS exec -i si8-drv -- sh -c 'cat > /work/o6.py' < "${TMPDIR:-/tmp}/o6.py"; drv o6.py
scr_restore si8s-ingest nats; sleep 25
echo "  ingest log: $(KS logs si8s-ingest --since=120s 2>/dev/null | grep -E 'gap|resync|reset' | cut -c1-220 | tail -4 | tr '\n' '|')"
g1=$(M si8s-ingest:80 scte35_native_gap_messages_total); gs1=$(M si8s-ingest:80 scte35_ingest_gap_stream_messages_total)
python3 -c "import sys; sys.exit(0 if $gs1-$gs0 >= 50 else 1)" && ok "F4 O6: ingest_gap_stream_messages_total = raw sequence range of the gap (+$(python3 -c "print(int($gs1-$gs0))"))" || bad "F4 O6: raw gap not counted ($gs0 -> $gs1)"
python3 -c "import sys; sys.exit(0 if 0 <= $g1-$g0 <= $gs1-$gs0 else 1)" && ok "F4 O6: native_gap_messages_total is an estimate not larger than the raw range (+$(python3 -c "print(int($g1-$g0))")); 6 native messages were really lost" || bad "F4 O6: native estimate out of range ($g0 -> $g1, raw $gs0 -> $gs1)"
drv d_tool.py http http://si8s-api/v1/scte35/stats | jq -e 'has("native_gap_messages") and has("gap_stream_messages") and .gap_stream_messages >= 50' >/dev/null && ok "F4 O6: /v1/scte35/stats has native_gap_messages and gap_stream_messages" || bad "F4 O6: stats lack the gap fields"
sc_ctl "rate?n=0" >/dev/null; sleep 5; scr_wait_caught 90 >/dev/null
cmpP "O6 after the gap: legacy rows reconciled by anti-entropy (P == stand-in)" 150
st=$(drv d_tool.py pstats 2>/dev/null); drv d_tool.py http http://si8s-api/v1/scte35/stats | jq -c '{native_gap_messages,mismatched_blocks,last_seq,stream_last_seq}'
echo "  scratch native rows: $(drv d_tool.py http http://si8s-api/v1/scte35/stats | jq .native_rows) (the purged native messages are lost by design, design 5 'Gap repair')"
sc_ctl "rate?n=2" >/dev/null
finish
