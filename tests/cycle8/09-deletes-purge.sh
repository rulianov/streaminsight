#!/usr/bin/env bash
# 10.9 deletes and the purge fan-out, SCRATCH ONLY. The forbidden deletes on staging legacy-core (DELETE /api/database, /api/streams/*, /api/capture) and POST /v1/admin/purge on the real
# scte35-service are NEVER sent: the semantics run on the scratch pipeline (baseline Store stand-in, scratch bridge/ingest/api on schema scscratch) and on a scratch ts-analysis (schema tascratch,
# TA_LEGACY_URL = the stand-in, TA_DB_OWNERS = the scratch API).
#   D1 delete of the max ids (rowid reuse)  D2 delete_stream_history  D3 clean_database(all; ids restart at 1)  D4 prune look-alike
#   P1 POST /v1/admin/purge validation and scopes (direct, scratch API)   P2 DELETE /api/database through the scratch ts-analysis facade: legacy + native counts, owner down -> 502, retry
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
tally() { while read -r l; do case "$l" in PASS*) ok "${l#PASS: }";; FAIL*) bad "${l#FAIL: }";; *) echo "  $l";; esac; done; }
cmpP() { drv d_cmp.py --wait "${2:-90}" --label "$1" --dup-check | grep '^PASS\|^FAIL\|only' | sed 's/^  //' | tally; }
M() { drv d_tool.py metric si8s-ingest:80 "$1"; }
BM() { drv d_tool.py metric si8s-bridge:80 "$1"; }
{ [[ -z "${ONLY_P2:-}" ]] && KS get pod si8s-api >/dev/null 2>&1; } || scr_up >/dev/null 2>&1 || { bad "scratch pipeline"; finish; exit 1; }
# native rows left on the scratch service by 07/08 (file:si8-*.ts) would make the facets differ from the legacy stand-in: remove them first (scratch API, native rows only)
drv d_tool.py http http://si8s-api/v1/admin/purge POST purge-all >/dev/null 2>&1 || true
sc_ctl "rate?n=2" >/dev/null; sleep 40; scr_wait_caught 60 >/dev/null; cmpP "baseline before the deletes" 30
if [[ -z "${ONLY_P2:-}" ]]; then
# D1
sc_ctl "rate?n=0" >/dev/null; sleep 3; scr_wait_caught 30 >/dev/null
d0=$(M scte35_sync_deleted_total); r0=$(BM bridge_tail_resets_total); echo "  D1: $(sc_ctl "delete_max?count=3" | jq -c '{deleted,max_id,rows}')"
cmpP "D1 delete of the 3 max ids mirrored by anti-entropy (within 2 periods)" 70
d1=$(M scte35_sync_deleted_total); python3 -c "import sys; sys.exit(0 if $d1-$d0 >= 3 else 1)" && ok "D1 sync_deleted_total +$(python3 -c "print(int($d1-$d0))") (>= 3)" || bad "D1 sync_deleted_total $d0 -> $d1"
sc_ctl "rate?n=3" >/dev/null; sleep 20; sc_ctl "rate?n=0" >/dev/null; sleep 4; scr_wait_caught 30 >/dev/null
echo "  tail resets $r0 -> $(BM bridge_tail_resets_total)"; cmpP "D1b ids reused by new rows (different ts) replaced in P" 60
# D2
sc_ctl "rate?n=2" >/dev/null; sleep 10
n0=$(drv d_tool.py http "http://si8s-legacy/api/scte35/facets" | jq '[.streams[]|select(.stream_id=="Zed")|.count][0] // 0'); d0=$(M scte35_sync_deleted_total)
echo "  D2: $(sc_ctl "delete_stream?stream_id=Zed" | jq -c '.result')"; sleep 45; sc_ctl "rate?n=0" >/dev/null; sleep 3
cmpP "D2 delete_stream_history(Zed): P mirrors the delete" 90
d1=$(M scte35_sync_deleted_total); python3 -c "import sys; sys.exit(0 if $d1-$d0 >= $n0 else 1)" && ok "D2 sync_deleted_total +$(python3 -c "print(int($d1-$d0))") (>= $n0 Zed rows)" || bad "D2 sync_deleted_total $d0 -> $d1 (< $n0)"
fl=$(drv d_tool.py http "http://si8s-legacy/api/scte35/facets" | jq -c .); fp=$(drv d_tool.py http "http://si8s-api/api/scte35/facets" | jq -c .)
[[ "$fl" == "$fp" ]] && ok "D2 facets equal on both sides after the delete" || bad "D2 facets differ: L=$fl P=$fp"
# D3
sc_ctl "rate?n=2" >/dev/null; sleep 15; r0=$(BM bridge_tail_resets_total); echo "  D3: $(sc_ctl "clean_all" | jq -c '{max_id,rows,error}')"
sleep 30; sc_ctl "rate?n=0" >/dev/null; sleep 3; scr_wait_caught 40 >/dev/null
r1=$(BM bridge_tail_resets_total); python3 -c "import sys; sys.exit(0 if $r1 > $r0 else 1)" && ok "D3 bridge noticed the reset (tail_resets_total $r0 -> $r1)" || bad "D3 no tail reset (ids restarted at 1)"
cmpP "D3 after clean_database(all): P holds exactly the rows of the new id space" 120
sleep 45; g2=$(drv d_tool.py pstats >/dev/null 2>&1; drv d_tool.py http http://si8s-api/v1/scte35/stats | jq .mismatched_blocks)
[[ "$g2" == 0 || "$g2" == 0.0 ]] && ok "D3 antientropy_mismatched_blocks back to 0" || bad "D3 mismatched_blocks $g2"
# D4
sc_ctl "rate?n=3" >/dev/null; sleep 40; sc_ctl "rate?n=0" >/dev/null; sleep 3
echo "  D4: $(sc_ctl "prune_old?seconds=25" | jq -c '{deleted,rows}')"; cmpP "D4 old rows pruned in legacy are pruned in P" 90
# P1: direct purge on the SCRATCH api
echo "  --- P1 POST /v1/admin/purge (scratch API)"
cat > "${TMPDIR:-/tmp}/p1.py" <<'PY'
import sys
from lib8 import check, finish, jget, http_req
P = ("si8s-api", 80)
def purge(body, path="/v1/admin/purge", method="POST"):
    return http_req(P, path, method, body)
s, h, b, _ = purge({}); check(s == 400, f"purge without confirmation -> 400 ({b[:80]!r})")
s, h, b, _ = purge({"confirmation": "DELETE", "scope": "bogus"}); check(s == 400, "purge scope=bogus -> 400")
s, h, b, _ = purge({"confirmation": "DELETE", "scope": "stream"}); check(s == 400, "purge scope=stream without stream_id -> 400")
s, h, b, _ = purge({"confirmation": "DELETE", "scope": "analysis"}); check(s == 400, "purge scope=analysis without analysis_id -> 400")
s, h, b, _ = http_req(P, "/v1/admin/purge", "GET"); check(s in (404, 405), f"GET /v1/admin/purge is not an action ({s})")
st0 = jget(P, "/v1/scte35/stats")[1]
check(st0["native_rows"] >= 8, f"seeded native rows present ({st0['native_rows']})")
# scope=stream removes only that stream's native rows
s, d = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "stream", "stream_id": "file:si8-a.ts"})
st1 = jget(P, "/v1/scte35/stats")[1]
check(s == 200 and d["deleted"]["scte35"] == 3 and st1["native_rows"] == st0["native_rows"] - 3 and st1["legacy_rows"] == st0["legacy_rows"], f"scope=stream: 3 native rows of file:si8-a.ts deleted, legacy rows untouched ({d})")
# scope=analysis
s, d = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "analysis", "analysis_id": int(sys.argv[1])})
st2 = jget(P, "/v1/scte35/stats")[1]
check(s == 200 and d["deleted"]["scte35"] == 2 and st2["native_rows"] == st1["native_rows"] - 2, f"scope=analysis: its 2 native rows deleted ({d})")
# before_ts older than every native row deletes nothing
s, d = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "all", "before_ts": 1.0})
st3 = jget(P, "/v1/scte35/stats")[1]
check(s == 200 and d["deleted"]["scte35"] == 0 and st3["native_rows"] == st2["native_rows"], f"scope=all with before_ts=1.0 deletes nothing ({d})")
s, d = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "all"})
st4 = jget(P, "/v1/scte35/stats")[1]
check(s == 200 and d["deleted"]["scte35"] == st3["native_rows"] and st4["native_rows"] == 0 and st4["legacy_rows"] == st3["legacy_rows"] and "legacy" in d.get("note", ""),
      f"scope=all deletes NATIVE rows only; legacy rows ({st4['legacy_rows']}) stay ({d})")
s, d = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "all"})
check(s == 200 and d["deleted"]["scte35"] == 0, "purge is idempotent (second call deletes 0)")
finish()
PY
KS exec -i si8-drv -- sh -c 'cat > /work/p1.py' < "${TMPDIR:-/tmp}/p1.py"
sc_ctl "rate?n=2" >/dev/null; sleep 6; sc_ctl "rate?n=0" >/dev/null
drv d_seed.py 3 file:si8-a.ts 9600001 >/dev/null; drv d_seed.py 2 file:si8-b.ts 9600002 >/dev/null; n=$(drv d_seed.py 3 file:si8-c.ts 9600003)
echo "  seeded native rows: $n"
drv_checks p1.py 9600002
fi
# P2: through the scratch ts-analysis facade
echo "  --- P2 DELETE /api/database through scratch ts-analysis (legacy = stand-in, owner = scratch API)"
scr_ta_up >/dev/null 2>&1 && ok "scratch ts-analysis up (schema tascratch)" || { bad "scratch ts-analysis did not start"; KI logs si8s-ta 2>&1 | tail -5; }
sc_ctl "rate?n=2" >/dev/null; sleep 10; sc_ctl "rate?n=0" >/dev/null; sleep 3; scr_wait_caught 40 >/dev/null
drv d_seed.py 4 file:si8-d.ts 9600004 >/dev/null
cat > "${TMPDIR:-/tmp}/p2.py" <<'PY'
import sys, time
from lib8 import check, finish, jget, http_req
TA = ("si8s-ta.streaminsight-ingest.svc.cluster.local", 80)
P = ("si8s-api", 80)
LEG = ("si8s-legacy", 80)
step = sys.argv[1]
def d(body):
    s, h, b, t = http_req(TA, "/api/database", "DELETE", body, timeout=60)
    import json
    try: return s, json.loads(b), t
    except Exception: return s, b, t
if step == "validate":
    s, r, _ = d({"scope": "all"}); check(s == 400, f"facade without confirmation -> 400 ({r})")
    s, r, _ = d({"confirmation": "DELETE", "scope": "nope"}); check(s == 400, "facade scope=nope -> 400")
    st = jget(P, "/v1/scte35/stats")[1]; check(st["native_rows"] >= 4, "native rows still there after validation errors")
elif step == "stream":      # scope=stream: forwarded to legacy only (the native fan-out for streams is cycle 11's); native rows survive
    n0 = jget(P, "/v1/scte35/stats")[1]["native_rows"]
    s, r, _ = d({"confirmation": "DELETE", "scope": "stream", "stream_id": "Zed"})
    check(s == 200 and "deleted" in r, f"scope=stream forwarded to the stand-in ({r})")
    check(jget(P, "/v1/scte35/stats")[1]["native_rows"] == n0, "scope=stream leaves native rows alone (cycle 11 fan-out owns that)")
elif step == "all":
    st0 = jget(P, "/v1/scte35/stats")[1]; lrows = jget(LEG, "/ctl/status")[1]["rows"]
    s, r, t = d({"confirmation": "DELETE", "scope": "all"})
    check(s == 200, f"scope=all -> 200 in {t:.1f} s ({r})")
    dl = r["deleted"]
    check(dl.get("scte35") == lrows + st0["native_rows"], f"deleted.scte35 = legacy rows ({lrows}) + native rows ({st0['native_rows']}) = {dl.get('scte35')}")
    check(jget(P, "/v1/scte35/stats")[1]["native_rows"] == 0, "native rows gone from the scratch service")
    check(jget(LEG, "/ctl/status")[1]["rows"] == 0, "stand-in legacy emptied")
elif step == "ownerdown":
    s, r, t = d({"confirmation": "DELETE", "scope": "all"})
    check(s == 502 and "scte35-service is unavailable" in str(r) and "retry" in str(r) and "deleted" in r, f"owner down -> 502 naming scte35-service, asking for a retry, reporting what was deleted ({s} {r}) in {t:.1f} s")
    check(t < 20, f"answer bounded ({t:.1f} s)")
elif step == "legacydown":
    s, r, t = d({"confirmation": "DELETE", "scope": "all"})
    check(s in (502, 503, 504) and t < 20, f"legacy down -> {s} in {t:.1f} s (bounded) ({str(r)[:120]})")
    check(jget(P, "/v1/scte35/stats")[1]["native_rows"] >= 1, "owner was NOT called when legacy failed: native rows survive")
finish()
PY
KS exec -i si8-drv -- sh -c 'cat > /work/p2.py' < "${TMPDIR:-/tmp}/p2.py"
drv_checks p2.py validate; drv_checks p2.py stream
# legacy down first: the owner must not be called
KS delete pod si8s-legacy --wait=true >/dev/null 2>&1; drv_checks p2.py legacydown; scr_legacy_pod >/dev/null 2>&1
# owner down: scratch API removed -> legacy answered 200, own rows deleted, owner call fails -> 502 (partly deleted)
sc_ctl "rate?n=2" >/dev/null; sleep 6; sc_ctl "rate?n=0" >/dev/null
KS delete pod si8s-api --wait=true >/dev/null 2>&1; drv_checks p2.py ownerdown
SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_sc)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si8s-api "$(sc_image)" 10001 8080; scr_wait si8s-api
# retry (idempotent): owner back, everything gone
sc_ctl "rate?n=2" >/dev/null; sleep 6; sc_ctl "rate?n=0" >/dev/null; sleep 3; scr_wait_caught 40 >/dev/null
drv d_seed.py 4 file:si8-e.ts 9600005 >/dev/null
drv_checks p2.py all
sleep 5; scr_wait_caught 60 >/dev/null; sleep 45
[[ "$(drv d_tool.py http http://si8s-api/v1/scte35/stats | jq .legacy_rows)" == 0 ]] && ok "legacy rows converge to 0 after the clean-all (bridge reset + anti-entropy)" || bad "legacy rows remain: $(drv d_tool.py http http://si8s-api/v1/scte35/stats | jq -c .)"
# F1 (ts-analysis 1.1.1): an analysis id is never handed out again after the analyses table was emptied (scratch schema tascratch, the deployed image)
echo "  --- F1 analysis ids after emptying the table (scratch schema tascratch, deployed ts-analysis image)"
KI delete pod si8-f1id --ignore-not-found --wait=true >/dev/null 2>&1
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si8-f1id, labels: { app.kubernetes.io/name: $SCR } }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsUser: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $(ta_image)
      workingDir: /opt/ts-analysis
      command: ["python", "-c"]
      args:
        - |
          import os
          from ts_analysis.store import PgStore
          s = PgStore(os.environ["TA_DB_URL"], "tascratch", 1000000)
          s.migrate()
          a, b = s.create("/f1/a"), s.create("/f1/b")
          s.claim("p"); s.claim("p"); s.complete(a, "p", "{}", []); s.complete(b, "p", "{}", [])
          n = s.delete_all(); s.migrate()
          c = s.create("/f1/c")
          print("F1 ids", a, b, "deleted", n, "next after emptying", c)
          print("F1_RESULT", "PASS" if c > b else "FAIL")
          while True:                      # leave the scratch schema empty (a queued analysis would block DELETE /api/database of the next run)
              j = s.claim("p")
              if not j: break
              s.complete(j["id"], "p", "{}", [])
          s.delete_all()
      env: [ { name: TA_DB_URL, valueFrom: { secretKeyRef: { name: ts-analysis-db, key: uri } } } ]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
YAML
for i in $(seq 1 60); do [[ "$(KI get pod si8-f1id -o jsonpath='{.status.phase}' 2>/dev/null)" =~ Succeeded|Failed ]] && break; sleep 2; done
f1=$(KI logs si8-f1id 2>&1 | tail -4); echo "$f1" | sed 's/^/  /'; KI delete pod si8-f1id --wait=false >/dev/null 2>&1
grep -q 'F1_RESULT PASS' <<<"$f1" && ok "F1: after emptying the analyses table the next analysis id is above the previous maximum (no reuse)" || bad "F1: analysis id reused after the table was emptied"
# real service untouched
[[ "$(pstats | jq .rows)" -ge 100 ]] && ok "the REAL scte35-service still holds its rows ($(pstats | jq -c "{rows,legacy_rows,native_rows}"); the stale native rows were purged earlier with approval)" || bad "real rows dropped!"
finish
