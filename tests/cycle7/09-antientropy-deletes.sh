#!/usr/bin/env bash
# 8.8 deletions and anti-entropy. The FORBIDDEN deletes on staging legacy-core (scope=stream / scope=all / DELETE /api/database) are NOT run: the semantics are tested on the
# SCRATCH pipeline (baseline Store on a scratch SQLite, scratch bridge, scratch ingest on schema alscratch, anti-entropy every 20 s):
#   D1 delete of the max ids (rowid reuse), D2 delete_stream_history of one input, D3 clean_database (all, ids restart at 1, VACUUM), D4 shutdown-prune look-alike
# and on the REAL service a self-healing fault injection (D5): 3 recent rows removed from P's own table, one phantom legacy row inserted; the real bridge/ingest anti-entropy
# (60 s) must restore / remove them with no change to legacy-core.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
fault_begin antientropy-injection
if [[ -z "$(KS get pod si7s-api -o name 2>/dev/null)" ]] || ! scr_fresh_if_big 30000; then scr_up >/dev/null 2>&1 && ok "scratch pipeline (re)created" || { bad "scratch pipeline"; finish; exit 1; }; fi
tally() { while read -r l; do case "$l" in PASS*) ok "${l#PASS: }";; FAIL*) bad "${l#FAIL: }";; *) echo "  $l";; esac; done; }
cmpP() { drv d_cmp.py --wait "${2:-90}" --label "$1" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^  //' | tally; }
M() { drv d_tool.py metric si7s-ingest:80 "$1"; }
BM() { drv d_tool.py metric si7s-bridge:80 "$1"; }
sc_ctl "rate?n=2" >/dev/null; sleep 40; scr_wait_caught 60 >/dev/null; cmpP "baseline before the deletes" 30
# ---- D1 delete the max ids, no new rows: P keeps 3 stale rows until anti-entropy mirrors the delete
sc_ctl "rate?n=0" >/dev/null; sleep 3; scr_wait_caught 30 >/dev/null
d0=$(M alarms_sync_deleted_total); r0=$(BM bridge_tail_resets_total); echo "  before D1: $(sc_ctl status)"
out=$(sc_ctl "delete_max?count=3"); echo "  D1: $out"
cmpP "D1 delete of the 3 max ids mirrored by anti-entropy (within 2 periods)" 70
d1=$(M alarms_sync_deleted_total); python3 -c "import sys; sys.exit(0 if $d1-$d0 >= 3 else 1)" && ok "D1 sync_deleted_total grew by $(python3 -c "print(int($d1-$d0))") (>= 3)" || bad "D1 sync_deleted_total $d0 -> $d1"
# rowid reuse: new rows take the deleted ids with new ts
sc_ctl "rate?n=3" >/dev/null; sleep 20; sc_ctl "rate?n=0" >/dev/null; sleep 4; scr_wait_caught 30 >/dev/null
r1=$(BM bridge_tail_resets_total); echo "  tail resets $r0 -> $r1"; cmpP "D1b ids reused by new rows (different ts) replaced in P" 60
# ---- D2 delete one input's history
sc_ctl "rate?n=2" >/dev/null; sleep 10; n0=$(drv d_tool.py http "http://si7s-legacy/api/alarms/facets" | jq '[.streams[]|select(.stream_id=="Zed")|.count][0]')
d0=$(M alarms_sync_deleted_total); out=$(sc_ctl "delete_stream?stream_id=Zed"); echo "  D2: $(echo "$out" | jq -c '.result')"
sleep 45; sc_ctl "rate?n=0" >/dev/null; sleep 3
cmpP "D2 delete_stream_history(Zed): P mirrors the delete" 90
d1=$(M alarms_sync_deleted_total); python3 -c "import sys; sys.exit(0 if $d1-$d0 >= $n0 else 1)" && ok "D2 sync_deleted_total grew by $(python3 -c "print(int($d1-$d0))") (>= $n0 Zed rows)" || bad "D2 sync_deleted_total $d0 -> $d1 (< $n0)"
# (the writer keeps inserting Zed rows after the delete, so compare with the stand-in instead of expecting no Zed)
w=$(drv d_tool.py http http://si7s-bridge/status | jq .window_start_ts); fl=$(drv d_tool.py http "http://si7s-legacy/api/alarms/facets?since=$w" | jq -c '[.streams[]|select(.stream_id=="Zed")|.count]'); fp=$(drv d_tool.py http "http://si7s-api/api/alarms/facets?since=$w" | jq -c '[.streams[]|select(.stream_id=="Zed")|.count]')
[[ "$fl" == "$fp" ]] && ok "D2 facets: Zed count after the delete equal on both sides ($fp)" || bad "D2 Zed facets differ: legacy $fl service $fp"
# ---- D3 clean_database(all): ids restart, VACUUM
sc_ctl "rate?n=2" >/dev/null; sleep 15; r0=$(BM bridge_tail_resets_total); out=$(sc_ctl "clean_all"); echo "  D3: $(echo "$out" | jq -c '{max_id,rows,error}')"
sleep 30; sc_ctl "rate?n=0" >/dev/null; sleep 3; scr_wait_caught 40 >/dev/null
r1=$(BM bridge_tail_resets_total); python3 -c "import sys; sys.exit(0 if $r1 > $r0 else 1)" && ok "D3 bridge noticed the reset (tail_resets_total $r0 -> $r1)" || bad "D3 no tail reset (ids restarted at 1)"
cmpP "D3 after clean_database(all): P holds exactly the rows of the new id space" 120
g=$(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq .mismatched_blocks); sleep 45; g2=$(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq .mismatched_blocks)
[[ "$g2" == 0 || "$g2" == 0.0 ]] && ok "D3 antientropy_mismatched_blocks back to 0 (was $g)" || bad "D3 mismatched_blocks $g2 after 45 s"
# ---- D4 shutdown-prune look-alike
sc_ctl "rate?n=3" >/dev/null; sleep 40; sc_ctl "rate?n=0" >/dev/null; sleep 3
out=$(sc_ctl "prune_old?seconds=25"); echo "  D4: $(echo "$out" | jq -c '{deleted,rows}')"
cmpP "D4 old rows pruned in legacy are pruned in P" 90
# ---- D5 REAL service: self-healing injection
echo "  --- D5 real service"
KS get svc si7-ingest-metrics >/dev/null 2>&1 || { KS apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Service
metadata: { name: si7-ingest-metrics, labels: { app.kubernetes.io/name: si7-tools } }
spec: { selector: { app.kubernetes.io/name: alarm-service, app.kubernetes.io/component: ingest }, ports: [ { port: 8080, targetPort: 8080 } ] }
YAML
}
cat > "${TMPDIR:-/tmp}/d5.py" <<'PY'
import json, sys, time
from lib7 import B, P, check, finish, http_req, jget, pg
c = pg()
b = jget(B, "/status")[1]
wst = b["window_start_ts"]
rows = c.execute("SELECT id, ts FROM alarms WHERE origin='legacy' AND ts < %s ORDER BY id DESC LIMIT 3", (time.time() - 120,)).fetchall()
mx = c.execute("SELECT max(id) FROM alarms").fetchone()[0]
phantom = mx + 700
def metric(name):
    t = http_req(("si7-ingest-metrics", 8080), "/metrics")[2].decode()
    return sum(float(l.split()[-1]) for l in t.splitlines() if l.startswith(name))
u0, d0 = metric("alarms_sync_upserted_total"), metric("alarms_sync_deleted_total")
n0 = c.execute("SELECT count(*) FROM alarms").fetchone()[0]
c.execute("DELETE FROM alarms WHERE id = ANY(%s)", ([r[0] for r in rows],))
c.execute("INSERT INTO alarms (id, ts, stream_id, priority, code, message, origin, src_seq) VALUES (%s, %s, 'PHANTOM', 1, 'PHANTOM', 'injected', 'legacy', 0)", (phantom, time.time() - 300))
print(f"info: removed {[r[0] for r in rows]}, inserted phantom id {phantom}; rows {n0} -> {c.execute('SELECT count(*) FROM alarms').fetchone()[0]}")
t0 = time.time()
healed = False
while time.time() - t0 < 200:
    time.sleep(3)
    have = {r[0] for r in c.execute("SELECT id FROM alarms WHERE id = ANY(%s)", ([r[0] for r in rows] + [phantom],)).fetchall()}
    if have == {r[0] for r in rows}:
        healed = True
        break
dt = time.time() - t0
check(healed, f"anti-entropy restored the 3 removed rows and removed the phantom row in {dt:.0f} s (period 60 s; limit 150 s)", str(have))
check(dt <= 150, "repair within 2.5 periods")
check(metric("alarms_sync_upserted_total") - u0 >= 3 and metric("alarms_sync_deleted_total") - d0 >= 1, f"sync_upserted_total +{metric('alarms_sync_upserted_total') - u0:.0f}, sync_deleted_total +{metric('alarms_sync_deleted_total') - d0:.0f}")
check(c.execute("SELECT count(*) FROM alarms").fetchone()[0] >= n0, "row count back to its previous value or higher")
t1 = time.time()
mb = None
while time.time() - t1 < 150:                       # the gauge shows the repairs of the PREVIOUS round: 0 again within two more periods
    mb = jget(P, "/v1/alarms/stats")[1]["mismatched_blocks"]
    if mb in (0, 0.0):
        break
    time.sleep(5)
check(mb in (0, 0.0), f"antientropy_mismatched_blocks back to 0 {time.time() - t1:.0f} s after the repair (within 2 periods)", str(mb))
finish()
PY
KS exec -i si7-drv -- sh -c 'cat > /work/d5.py' < "${TMPDIR:-/tmp}/d5.py"
drv_checks d5.py
sc_ctl "rate?n=2" >/dev/null
finish
