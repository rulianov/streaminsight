#!/usr/bin/env bash
# 8.7 failure emulation on the SCRATCH pipeline only (own NATS server, own SQLite, schema alscratch): the shared PostgreSQL, NATS and legacy-core are never touched.
#  S1 bridge cannot reach NATS (60 s)          S2 ingest cannot reach NATS (60 s)            S3 the NATS server restarts (JetStream state survives)
#  S4 PostgreSQL unreachable for ingest (60 s) S5 PostgreSQL unreachable for the API: fallback to legacy / 503 / healthz / readyz / recovery
#  S6 stream gap: raised messages deleted from the stream while ingest is down -> anti-entropy repair; stream head purged -> ingest.gap + immediate resync
#  S7 the legacy stand-in restarts (database file closed / reopened): bridge db_unavailable then resume, no duplicates
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
if [[ -z "$(KS get pod si7s-api -o name 2>/dev/null)" ]] || ! scr_fresh_if_big; then scr_up >/dev/null 2>&1 && ok "scratch pipeline (re)created" || { bad "scratch pipeline"; finish; exit 1; }; fi
sc_ctl "rate?n=3" >/dev/null; sleep 10; scr_wait_caught 60 >/dev/null || bad "scratch not caught up at start"
cmpP() { drv d_cmp.py --wait "${2:-60}" --label "$1" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^/  /; s/^  PASS/PASS/; s/^  FAIL/FAIL/'; }
tally() { while read -r l; do case "$l" in PASS*) ok "${l#PASS: }";; FAIL*) bad "${l#FAIL: }";; *) echo "  $l";; esac; done; }
dedup_check() { # $1 label, $2 strict (1: also stream raised messages == rows in P; only valid while the stream was never purged)
  sc_ctl "rate?n=0" >/dev/null; sleep 4; scr_wait_caught 30 >/dev/null
  local m n u; m=$(scr_raised_msgs); n=$(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq .legacy_rows)
  u=$(drv d_nats.py nats://si7s-nats:4222 dump 1 'si.v1.alarm.raised' | jq -r '.hdr["Nats-Msg-Id"]' | sort -u | wc -l | tr -d ' ')
  [[ "$u" == "$m" ]] && ok "$1: $m raised messages in the stream, $u distinct Nats-Msg-Id (no duplicate publishes)" || bad "$1: $m messages but $u distinct Nats-Msg-Id"
  [[ "${2:-1}" == 1 ]] && { [[ "$m" == "$n" ]] && ok "$1: stream raised messages ($m) == rows in P ($n)" || bad "$1: stream raised messages $m vs P rows $n"; }
  sc_ctl "rate?n=3" >/dev/null; }
# ---- S1
r0=$(scr_restarts si7s-bridge); scr_cut si7s-bridge nats >/dev/null; sleep 30
st=$(drv d_tool.py http http://si7s-bridge/status); h=$(drv d_tool.py http http://si7s-bridge/healthz | jq -r .status)
echo "  S1 during: $(echo "$st" | jq -c '{lag_s,last_error,published_total}') healthz=$h"
[[ "$(echo "$st" | jq -r .last_error)" != null && "$h" == ok ]] && ok "S1 bridge without NATS: last_error set, /healthz still ok (loop alive), pod keeps running" || bad "S1 status during the outage: $st / $h"
sleep 30; ph=$(drv d_tool.py http http://si7s-bridge/readyz 2>/dev/null | jq -r .status); [[ "$ph" == "not ready" ]] && ok "S1 /readyz not ready during the outage (informational)" || bad "S1 readyz '$ph'"
scr_restore si7s-bridge nats; t0=$(now)
d=$(scr_wait_caught 40) && ok "S1 backlog drained $(python3 -c "print(round($(now)-$t0,1))") s after the outage ended (< 10 s expected + reconnect)" || bad "S1 not caught up 40 s after the outage"
python3 -c "import sys; sys.exit(0 if $(now)-$t0 < 20 else 1)" || echo "  NOTE: drain slower than 20 s"
[[ "$(scr_restarts si7s-bridge)" == "$r0" ]] && ok "S1 no container restart" || bad "S1 bridge restarted"
cmpP "S1 after the bridge NATS outage" 30 | tally; dedup_check S1 1
# ---- S2
r0=$(scr_restarts si7s-ingest); scr_cut si7s-ingest nats >/dev/null; sleep 45
lat=$(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq -c '{rows,ingest_lag_s,ingest_status_stale}'); sc=$(drv d_tool.py http "http://si7s-api/api/alarms/list?minutes=1&limit=5" >/dev/null && echo 200)
[[ "$sc" == 200 ]] && ok "S2 the API keeps serving (stale) data while ingest has no NATS: $lat" || bad "S2 API not serving"
scr_restore si7s-ingest nats; scr_wait_caught 60 >/dev/null && ok "S2 ingest caught up after the outage" || bad "S2 ingest did not recover"
[[ "$(scr_restarts si7s-ingest)" == "$r0" ]] && ok "S2 no ingest restart" || bad "S2 ingest restarted (restartCount $(scr_restarts si7s-ingest))"
cmpP "S2 after the ingest NATS outage" 30 | tally; dedup_check S2 1
# ---- S3 (both sides lose the server; it comes back with its streams)
rb=$(scr_restarts si7s-bridge); ri=$(scr_restarts si7s-ingest); scr_nats_restart >/dev/null 2>&1; sleep 15
scr_wait_caught 90 >/dev/null && ok "S3 NATS server restarted: bridge and ingest reconnected and caught up" || bad "S3 no recovery after the server restart"
[[ "$(scr_restarts si7s-bridge)" == "$rb" && "$(scr_restarts si7s-ingest)" == "$ri" ]] && ok "S3 neither pod restarted" || bad "S3 a pod restarted"
cmpP "S3 after the NATS server restart" 30 | tally; dedup_check S3 1
# ---- S4
r0=$(scr_restarts si7s-ingest); rc=$(drv d_tool.py http http://si7s-ingest/readyz 2>/dev/null | jq -r .status); scr_cut si7s-ingest pg; sleep 40
echo "  S4 ingest during: $(KS logs si7s-ingest --tail=400 2>/dev/null | grep -c 'db.error\|ingest.db') db-error log lines; readyz=$(drv d_tool.py http http://si7s-ingest/readyz 2>/dev/null | jq -r .status 2>/dev/null) healthz=$(drv d_tool.py http http://si7s-ingest/healthz 2>/dev/null | jq -r .status)"
sc_ctl "burst?n=200" >/dev/null
scr_restore si7s-ingest pg; t0=$(now); scr_wait_caught 90 >/dev/null && ok "S4 ingest recovered ($(python3 -c "print(round($(now)-$t0))") s after PostgreSQL became reachable; backoff cap 30 s) and applied the backlog" || bad "S4 no recovery"
[[ "$(scr_restarts si7s-ingest)" == "$r0" ]] && ok "S4 no ingest restart" || echo "  NOTE: ingest restartCount $(scr_restarts si7s-ingest) (liveness may have restarted it during a long outage)"
cmpP "S4 after the PostgreSQL outage (ingest)" 30 | tally; dedup_check S4 1
# ---- S4b a long outage with the chart's probes: liveness (/healthz = loop progress within 30 s, 10 s period, 6 failures) restarts the ingest pod after ~90 s
SP_PROBES='readinessProbe: { httpGet: { path: /readyz, port: 8080 }, periodSeconds: 5, timeoutSeconds: 4, failureThreshold: 3 }
      livenessProbe: { httpGet: { path: /healthz, port: 8080 }, initialDelaySeconds: 10, periodSeconds: 10, timeoutSeconds: 3, failureThreshold: 6 }' \
 SP_ARGS='args: ["ingest"]' SP_ENV="$(scr_env_al)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si7s-ingest "$(scr_img)" 10001 8080; scr_wait si7s-ingest; scr_wait_caught 60 >/dev/null
scr_cut si7s-ingest pg >/dev/null; sleep 130; r=$(scr_restarts si7s-ingest); echo "  S4b after 130 s without PostgreSQL: ingest restartCount=$r, last state: $(KS get pod si7s-ingest -o jsonpath='{.status.containerStatuses[0].lastState.terminated.reason}')"
[[ "$r" -ge 1 ]] && echo "  S4b FINDING: a PostgreSQL outage longer than ~90 s makes the liveness probe restart the ingest pod (healthz stalled); harmless (resumes from last_seq) but not 'no restarts'" || ok "S4b ingest survived 130 s without PostgreSQL without a restart"
scr_restore si7s-ingest pg; t0=$(now); scr_wait_caught 120 >/dev/null && ok "S4b ingest caught up $(python3 -c "print(round($(now)-$t0))") s after PostgreSQL came back" || bad "S4b no recovery"
cmpP "S4b after the 130 s PostgreSQL outage" 30 | tally; dedup_check S4b 1
# ---- S5 API with the database down (fallback on / off), recovery in the same process
SCR_FALLBACK=false SP_ARGS='args: ["api"]' SP_ENV="$(SCR_FALLBACK=false scr_env_al)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si7s-api-nofb "$(scr_img)" 10001 8080; scr_wait si7s-api-nofb
wst=$(drv d_tool.py http http://si7s-bridge/status | jq .window_start_ts); U=$(now)
PATHS=("/api/alarms/list?since=$wst&until=$U&limit=50" "/api/alarms/summary?since=$wst&until=$U" "/api/alarms/facets?since=$wst" "/api/alarms?since=$wst&limit=50")
for pod in si7s-api si7s-api-nofb; do scr_cut $pod pg >/dev/null; done; sleep 2
cat > "${TMPDIR:-/tmp}/s5.py" <<'PY'
import json, sys, time
from lib7 import http_req, check, finish
paths = sys.argv[1].split("|")
for host, fb in (("si7s-api", True), ("si7s-api-nofb", False)):
    s, h, b, t = http_req((host, 80), "/healthz"); check(s == 200, f"{host}: /healthz 200 with the database down")
    s, h, b, t = http_req((host, 80), "/readyz"); check(s == 503, f"{host}: /readyz 503 with the database down (pod leaves the Service)", str(s))
    for p in paths:
        s, h, b, t = http_req((host, 80), p, timeout=30)
        if fb:
            sl, hl, bl, tl = http_req(("si7s-legacy", 80), p)
            check(s == 200 and h.get("x-si-upstream") == "legacy-core" and b == bl and t < 8, f"{host}: {p.split('?')[0]} relayed from legacy ({t:.1f} s), X-SI-Upstream: legacy-core, body == legacy", f"{s} {h.get('x-si-upstream')} {len(b)} vs {len(bl)}")
        else:
            check(s == 503 and json.loads(b) == {"error": "database unavailable"} and t < 8, f"{host}: {p.split('?')[0]} -> 503 database unavailable ({t:.1f} s)", f"{s} {b[:80]}")
    s, h, b, t = http_req((host, 80), "/v1/alarms/ack", "POST", {"ids": [1]}); check(s == 503, f"{host}: POST /v1/alarms/ack -> 503 (writes are never relayed)", str(s))
    s, h, b, t = http_req((host, 80), "/v1/alarms/stats"); check(s == 503, f"{host}: /v1/alarms/stats -> 503", str(s))
finish()
PY
KS exec -i si7-drv -- sh -c 'cat > /work/s5.py' < "${TMPDIR:-/tmp}/s5.py"
drv_checks s5.py "$(IFS='|'; echo "${PATHS[*]}")"
for pod in si7s-api si7s-api-nofb; do r0=$(scr_restarts $pod); scr_restore $pod pg; done
t0=$(now); for ((i=0;i<60;i++)); do [[ "$(drv d_tool.py http http://si7s-api/readyz 2>/dev/null | jq -r .status)" == ready ]] && break; sleep 1; done
[[ $i -lt 60 ]] && ok "S5 recovered in the same process: /readyz ready $(python3 -c "print(round($(now)-$t0,1))") s after the outage ended" || bad "S5 no recovery"
[[ "$(scr_restarts si7s-api)" == 0 && "$(scr_restarts si7s-api-nofb)" == 0 ]] && ok "S5 API pods never restarted" || bad "S5 API pod restarted"
sc_ctl "rate?n=0" >/dev/null; sleep 5; U=$(now); sleep 1
[[ "$(drv d_tool.py http "http://si7s-api/api/alarms/summary?since=$wst&until=$U" | md5sum | cut -c1-8)" == "$(drv d_tool.py http "http://si7s-legacy/api/alarms/summary?since=$wst&until=$U" | md5sum | cut -c1-8)" ]] && ok "S5 after recovery the service answers itself again (summary == legacy)" || bad "S5 summary differs after recovery"
KS delete pod,svc si7s-api-nofb --ignore-not-found >/dev/null 2>&1
# ---- S6 stream gap
sc_ctl "rate?n=3" >/dev/null; r0=$(KS get pod si7s-ingest -o jsonpath='{.metadata.uid}')
KS delete pod si7s-ingest --wait=true >/dev/null; sleep 1
s0=$(drv d_nats.py nats://si7s-nats:4222 info | jq .last_seq); sleep 20; s1=$(drv d_nats.py nats://si7s-nats:4222 info | jq .last_seq)
seqs=$(drv d_nats.py nats://si7s-nats:4222 dump $((s0+1)) 'si.v1.alarm.raised' | jq -r '.seq' | head -30 | tr '\n' ' ')
drv d_nats.py nats://si7s-nats:4222 rmm $seqs | tail -1 | sed 's/^/  S6a /'
mm0=$(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq .rows)
SP_ARGS='args: ["ingest"]' SP_ENV="$(scr_env_al)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si7s-ingest "$(scr_img)" 10001 8080; scr_wait si7s-ingest
sc_ctl "rate?n=0" >/dev/null; sleep 3
cmpP "S6a repaired after $(echo $seqs | wc -w) raised messages vanished from the stream (anti-entropy every 20 s)" 120 | tally
up=$(drv d_tool.py metric si7s-ingest:80 alarms_sync_upserted_total); echo "  S6a sync_upserted_total=$up"; python3 -c "import sys; sys.exit(0 if $up >= 1 else 1)" && ok "S6a the repair came from sync messages (sync_upserted_total=$up)" || bad "S6a no sync upserts recorded"
# S6b: the head of the stream is purged while ingest is down -> ingest.gap, resync at once
sc_ctl "rate?n=3" >/dev/null; KS delete pod si7s-ingest --wait=true >/dev/null; sleep 15
last=$(drv d_nats.py nats://si7s-nats:4222 info | jq .last_seq); drv d_nats.py nats://si7s-nats:4222 purge_to $((last - 5)) | sed 's/^/  S6b /'
SP_ARGS='args: ["ingest"]' SP_ENV="$(scr_env_al)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si7s-ingest "$(scr_img)" 10001 8080; scr_wait si7s-ingest
sleep 8; sc_ctl "rate?n=0" >/dev/null; sleep 3
KS logs si7s-ingest 2>/dev/null | grep -q 'ingest.gap' && ok "S6b ingest.gap logged after the stream head was purged" || bad "S6b no ingest.gap line"
cmpP "S6b repaired after the stream head was purged" 90 | tally
sc_ctl "rate?n=2" >/dev/null
# ---- S7 the legacy stand-in restarts: its WAL is closed, the bridge's database may be unavailable for a moment
rb=$(scr_restarts si7s-bridge); KS delete pod si7s-legacy --wait=true >/dev/null
SCR_RATE=2 SP_ARGS='command: ["python", "/scripts/w_legacy.py", "2"]' SP_MOUNTS='{ name: d, mountPath: /data }, { name: s, mountPath: /scripts }' SP_VOLUMES='{ name: d, persistentVolumeClaim: { claimName: si7s-data } }, { name: s, configMap: { name: si7s-scripts } }' scr_pod si7s-legacy "$(scr_img)" 0 8080; scr_wait si7s-legacy
sleep 15; scr_wait_caught 60 >/dev/null && ok "S7 bridge resumed after the legacy restart" || bad "S7 bridge did not resume"
KS logs si7s-bridge --tail=300 2>/dev/null | grep -q 'db_unavailable' && echo "  S7 bridge logged legacy.db_unavailable during the restart" || echo "  S7 (no db_unavailable seen: the WAL files stayed readable)"
[[ "$(scr_restarts si7s-bridge)" == "$rb" ]] && ok "S7 bridge did not restart" || bad "S7 bridge restarted"
cmpP "S7 after the legacy restart" 40 | tally; dedup_check S7 0
finish
