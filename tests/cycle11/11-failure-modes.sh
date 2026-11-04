#!/usr/bin/env bash
# G10: dependencies down. legacy-core unreachable and API-server unreachable are produced with NetworkPolicies that select ONLY scratch pods (si11-role=reg-m) in si-c11-scratch;
# follower killed / scaled to 0 is done on a scratch follower and on the staging follower (a namespaced Deployment of this cycle). legacy-core itself is never touched.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
info() { echo "  $*"; }
IMAGE=$(sr_image); VERSION=$(echo "$IMAGE" | sed 's/.*://' | cut -d- -f1)
scr_clean_crs; KX delete pod si11-fol si11-reg-m --ignore-not-found --wait=true >/dev/null
scr_registry_up && ok "scratch release installed (provides the ServiceAccount and Role)" || { bad "scratch release"; finish; exit 1; }
KX scale deploy source-registry-api --replicas=0 >/dev/null
fake() { python3 - <<'PY'
import json
print(json.dumps({"streams": [{"id": f"si11-f000{i}", "name": f"fake {i}", "url": f"srt://192.0.2.{20+i}:9000", "interface": "", "enabled": False} for i in range(5)]}))
PY
}
put_cfg() { KX exec -i si11-fol -- sh -c 'cat > /cfg/config.json.tmp && mv /cfg/config.json.tmp /cfg/config.json'; }
start_fol() { IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/follower-pod.yaml.tmpl" | KX apply -f - >/dev/null; KX wait --for=condition=Ready pod/si11-fol --timeout=90s >/dev/null 2>&1; fake | put_cfg; }
start_fol
for i in $(seq 30); do [[ $(KX get livesources --no-headers 2>/dev/null | wc -l) -eq 5 ]] && break; sleep 1; done
check "scratch follower mirrored the 5 fake entries" test "$(KX get livesources --no-headers | wc -l)" -eq 5
IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/reg-mirror-pod.yaml.tmpl" | KX apply -f - >/dev/null
KX wait --for=condition=Ready pod/si11-reg-m --timeout=90s >/dev/null && ok "scratch mirror registry pod ready" || bad "scratch mirror pod"
RIP=$(KX get pod si11-reg-m -o jsonpath='{.status.podIP}')
chk() { local out; out=$(drv d_failure.py "$1" "$RIP" 2>&1); echo "$out" | grep -v '^PASS\|^FAIL\|^--' | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'; }
chk baseline
# ---- legacy-core unreachable
LSVC=$(KI get svc legacy-core -o jsonpath='{.spec.clusterIP}'); LPOD=$(KI get pod -l app.kubernetes.io/name=legacy-core -o jsonpath='{.items[0].status.podIP}')
# legacy-core runs with hostNetwork (its endpoint is <node IP>:8080, the API server answers on <node IP>:6443): block one of them by port.
NODEIP=$(K get node -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
np() { # np <name> <except list> <allowed node port>
  cat <<YAML | KX apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: $1, namespace: $SCR_NS, labels: { app.kubernetes.io/name: si11-scratch } }
spec:
  podSelector: { matchLabels: { si11-role: reg-m } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ $2 ] } } ]
    - to: [ { ipBlock: { cidr: $NODEIP/32 } } ]
      ports: [ { port: $3, protocol: TCP } ]
YAML
}
np si11-block-legacy "\"$LSVC/32\", \"$NODEIP/32\"" 6443; sleep 8
chk legacy-down
KX delete netpol si11-block-legacy >/dev/null; sleep 6
# ---- follower killed: heartbeat goes stale after 30 s, exports fall back to legacy; back: cache again
KX delete pod si11-fol --wait=true >/dev/null; info "scratch follower killed; waiting 40 s for the heartbeat to age"; sleep 40
chk follower-stale
start_fol; sleep 14
chk follower-fresh
# ---- API server unreachable (the node IP carries 6443 after the service DNAT; block both the service VIP and the node)
APISVC=$(K get svc kubernetes -o jsonpath='{.spec.clusterIP}')
np si11-block-api "\"$APISVC/32\", \"$NODEIP/32\"" 8080; sleep 8
chk api-down
KX delete pod si11-reg-m --wait=true >/dev/null; IMAGE=$IMAGE VERSION=$VERSION envsubst < "$CDIR/scratch/reg-mirror-pod.yaml.tmpl" | KX apply -f - >/dev/null
for i in $(seq 30); do [[ -n "$(KX get pod si11-reg-m -o jsonpath='{.status.podIP}' 2>/dev/null)" ]] && break; sleep 1; done; sleep 12
RIP=$(KX get pod si11-reg-m -o jsonpath='{.status.podIP}')
chk not-ready
KX delete netpol si11-block-api >/dev/null
chk ready
# ---- the staging follower scaled to 0: pending on a write, then export forwarded after 30 s, converge when scaled back
info "staging follower -> 0"
KI scale deploy/source-registry-follower --replicas=0 >/dev/null; KI wait --for=delete pod -l app.kubernetes.io/component=follower --timeout=60s >/dev/null 2>&1
r=$(KS exec si11-drv -- python -I -c "
import sys;sys.path.insert(0,'/work')
from lib11 import *
r=req(R,'POST','/api/streams',{'id':'si11-fw1','name':'follower down','url':'srt://192.0.2.67:9000','enabled':False})
print(r.status, r.headers.get('x-si-mirror'))")
check "follower down: write through R = 201 + X-SI-Mirror: pending (legacy applied, CR not yet)" test "$r" = "201 pending"
check "no CR yet for si11-fw1" test -z "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-fw1")|.metadata.name')"
info "waiting 40 s for the staging heartbeat to go stale"; sleep 40
r=$(KS exec si11-drv -- python -I -c "
import sys;sys.path.insert(0,'/work')
from lib11 import *
r=req(R,'GET','/api/inputs/export?format=xlsx'); ids=[x['id'] for x in rows_of(r.body)]
s=req(R,'GET','/v1/sources')
print('si11-fw1' in ids, len(ids), s.headers.get('x-si-mirror'))
met=metrics_of(R); print({k:v for k,v in met.items() if 'stale' in k})")
echo "  $r" | tr '\n' ' '; echo
check "follower stale: export through R includes si11-fw1 (forwarded to legacy, 14 rows); /v1/sources marked stale" test "$(echo "$r" | head -1)" = "True 14 stale"
KI scale deploy/source-registry-follower --replicas=1 >/dev/null; KI rollout status deploy/source-registry-follower --timeout=120s >/dev/null
for i in $(seq 30); do [[ -n "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-fw1")|.metadata.name')" ]] && break; sleep 1; done
check "follower back: converges, CR for si11-fw1 appears" test -n "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-fw1")|.metadata.name')"
r=$(KS exec si11-drv -- python -I -c "
import sys;sys.path.insert(0,'/work')
from lib11 import *
r=req(R,'DELETE','/api/streams/si11-fw1'); print(r.status, r.headers.get('x-si-mirror'), r.text())")
check "cleanup delete through R after convergence: synced" test "${r%% *}" = 200
sleep 3; check "CR removed again" test -z "$(KI get livesources -o json | jq -r '.items[]|select(.spec.sourceId=="si11-fw1")|.metadata.name')"
check "13 CRs in the mirror, nothing blocked" test "$(KI get livesources --no-headers | wc -l)" -eq 13
KX delete pod si11-fol si11-reg-m --ignore-not-found --wait=false >/dev/null; KX delete netpol --all >/dev/null; scr_registry_down
finish
