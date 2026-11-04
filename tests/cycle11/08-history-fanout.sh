#!/usr/bin/env bash
# G8 (history delete fan-out, DELETE /v1/sources/{id}/history). Real services with a DISABLED scratch input (no alarms exist for it, so counts are 0; no enabled input is created),
# then a SCRATCH mirror registry with a stub history owner (counts summed, owner body checked, owner down -> 502 partial, retry succeeds, legacy unreachable -> 502 and the owner is not called).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
info() { echo "  $*"; }
IMAGE=$(sr_image); VERSION=$(echo "$IMAGE" | sed 's/.*://' | cut -d- -f1)
# ---- real registry -> real legacy
out=$(KS exec -i si11-drv -- python -I - <<'PY' 2>&1
import sys; sys.path.insert(0, "/work")
from lib11 import *
purge_scratch(L)
r = req(R, "POST", "/api/streams", {"id": "si11-hist", "name": "hist", "url": "srt://192.0.2.70:9000", "enabled": False}); check("create si11-hist (disabled) through R", r.status == 201 and r.headers.get("x-si-mirror") == "synced")
d = req(L, "DELETE", "/api/database", {"confirmation": "DELETE", "scope": "stream", "stream_id": "si11-hist"})
f = req(R, "DELETE", "/v1/sources/si11-hist/history")
check("fan-out answer has the same shape as legacy's own scope=stream delete (tables + counters_reset)", f.status == 200 and d.status == 200 and sorted(f.json()) == sorted(d.json()) == ["counters_reset", "deleted"] and sorted(f.json()["deleted"]) == sorted(d.json()["deleted"]) == ["alarms", "metrics", "pid_metrics", "scte35", "srt_metrics"], f"{f.status} {f.text()[:150]} / {d.status} {d.text()[:150]}")
check("counts are integers and counters_reset false", all(isinstance(v, int) for v in f.json()["deleted"].values()) and f.json()["counters_reset"] is False)
r = req(R, "DELETE", "/v1/sources/si11-nope/history"); check("unknown id: 400 'unknown input'", r.status == 400 and r.json() == {"error": "unknown input"}, f"{r.status} {r.text()}")
l = req(L, "DELETE", "/api/database", {"confirmation": "DELETE", "scope": "stream", "stream_id": "si11-nope"})
check("same text as legacy's own answer for an unknown stream", l.status == 400 and l.json() == r.json(), f"L {l.status} {l.text()}")
r = req(R, "DELETE", "/v1/sources/si11-hist/history?reset_counters=true"); check("reset_counters=true on a disabled input is accepted (legacy answers)", r.status in (200, 400), f"{r.status} {r.text()[:100]}")
req(R, "DELETE", "/api/streams/si11-hist"); purge_scratch(L)
sys.exit(finish())
PY
); echo "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
# ---- scratch: stub owner
scr_clean_crs; KX delete pod si11-fol si11-reg-m si11-owner --ignore-not-found --wait=true >/dev/null
scr_registry_up && KX scale deploy source-registry-api --replicas=0 >/dev/null
KS exec -i si11-drv -- python -I -c "
import sys;sys.path.insert(0,'/work')
from lib11 import *
r=req(L,'POST','/api/streams',{'id':'si11-hist','name':'hist','url':'srt://192.0.2.70:9000','enabled':False});print(r.status)" >/dev/null
IMAGE=$IMAGE envsubst < "$CDIR/scratch/stub-owner-pod.yaml.tmpl" | KX apply -f - >/dev/null; KX wait --for=condition=Ready pod/si11-owner --timeout=60s >/dev/null
OIP=$(KX get pod si11-owner -o jsonpath='{.status.podIP}')
IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/follower-pod.yaml.tmpl" | KX apply -f - >/dev/null; KX wait --for=condition=Ready pod/si11-fol --timeout=60s >/dev/null 2>&1
echo '{"streams":[{"id":"si11-hist","name":"hist","url":"srt://192.0.2.70:9000","enabled":false}]}' | KX exec -i si11-fol -- sh -c 'cat > /cfg/config.json.tmp && mv /cfg/config.json.tmp /cfg/config.json'
for i in $(seq 20); do [[ $(KX get livesources --no-headers 2>/dev/null | wc -l) -eq 1 ]] && break; sleep 1; done
OWNERS="[{\"name\":\"stub-owner\",\"url\":\"http://$OIP:8080\"}]" IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/reg-mirror-pod.yaml.tmpl" | KX apply -f - >/dev/null
KX wait --for=condition=Ready pod/si11-reg-m --timeout=90s >/dev/null; RIP=$(KX get pod si11-reg-m -o jsonpath='{.status.podIP}')
fan() { # fan <label> <python boolean expression over r (the fan-out answer)>
  cat > "$SCRATCHPY" <<PY
import sys, json; sys.path.insert(0, "/work")
from lib11 import *
r = req("http://$RIP:8080", "DELETE", "/v1/sources/si11-hist/history")
check("$1", $2, f"{r.status} {r.text()[:160]}")
sys.exit(finish())
PY
  KS exec -i si11-drv -- sh -c 'cat > /work/fan.py' < "$SCRATCHPY"
  local out; out=$(drv fan.py 2>&1); echo "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
}
SCRATCHPY=$(mktemp)
fan "owner reached: counts = legacy's (0) + owner's (alarms 3, scte35 1), shape unchanged" 'r.status == 200 and r.json()["deleted"]["alarms"] == 3 and r.json()["deleted"]["scte35"] == 1 and r.json()["deleted"]["metrics"] == 0 and r.json()["counters_reset"] is False'
check "stub owner saw POST /v1/admin/purge with scope=stream, stream_id, confirmation=DELETE" bash -c "kubectl --kubeconfig=$KUBECONFIG -n $SCR_NS logs si11-owner | grep -q 'PURGE /v1/admin/purge {\"confirmation\": \"DELETE\", \"scope\": \"stream\", \"stream_id\": \"si11-hist\"}'"
KX delete pod si11-owner --wait=true >/dev/null
fan "owner down: 502 'stub-owner is unavailable; history was partly deleted, retry' with the partial counts" 'r.status == 502 and "stub-owner is unavailable; history was partly deleted, retry" in r.text() and "deleted" in r.json()'
IMAGE=$IMAGE envsubst < "$CDIR/scratch/stub-owner-pod.yaml.tmpl" | KX apply -f - >/dev/null; KX wait --for=condition=Ready pod/si11-owner --timeout=60s >/dev/null
OIP2=$(KX get pod si11-owner -o jsonpath='{.status.podIP}')
if [[ "$OIP2" != "$OIP" ]]; then info "owner pod IP changed ($OIP -> $OIP2): restarting the registry pod with the new owner URL"; KX delete pod si11-reg-m --wait=true >/dev/null
  OWNERS="[{\"name\":\"stub-owner\",\"url\":\"http://$OIP2:8080\"}]" IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/reg-mirror-pod.yaml.tmpl" | KX apply -f - >/dev/null; KX wait --for=condition=Ready pod/si11-reg-m --timeout=90s >/dev/null; RIP=$(KX get pod si11-reg-m -o jsonpath='{.status.podIP}'); sleep 5; fi
fan "retry after the owner is back: 200 (idempotent), owner counts again" 'r.status == 200 and r.json()["deleted"]["alarms"] == 3'
n0=$(KX logs si11-owner | grep -c PURGE)
LSVC=$(KI get svc legacy-core -o jsonpath='{.spec.clusterIP}'); LPOD=$(KI get pod -l app.kubernetes.io/name=legacy-core -o jsonpath='{.items[0].status.podIP}')
cat <<YAML | KX apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si11-block-legacy, namespace: $SCR_NS, labels: { app.kubernetes.io/name: si11-scratch } }
spec:
  podSelector: { matchLabels: { si11-role: reg-m } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ "$LSVC/32", "$LPOD/32" ] } } ]
YAML
sleep 8
fan "legacy unreachable: 502 'legacy-core is unavailable; nothing was deleted'" 'r.status == 502 and "legacy-core is unavailable; nothing was deleted" in r.text()'
check "the owner was not called while legacy was unreachable (PURGE count unchanged: $n0)" test "$(KX logs si11-owner | grep -c PURGE)" = "$n0"
KX delete netpol si11-block-legacy --ignore-not-found >/dev/null
KS exec -i si11-drv -- python -I -c "
import sys;sys.path.insert(0,'/work')
from lib11 import *
purge_scratch(L);print('leftover', scratch_ids(L))"
KX delete pod si11-fol si11-reg-m si11-owner --ignore-not-found --wait=false >/dev/null; scr_registry_down; scr_clean_crs; rm -f "$SCRATCHPY"
finish
