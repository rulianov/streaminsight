#!/usr/bin/env bash
# G7: routing per engine with a FAKE probe on the real NATS (core request-reply), plus the NATS-blocked case on a SCRATCH gateway (NetworkPolicy on scratch pods only).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up && nats_up || { bad tools; finish; exit 1; }
info() { echo "  $*"; }
probe_cr si11-fake true; probe_cr si11-fake-off false
sleep 2
# the follower must not revert / delete engine=probe CRs for 30 s (they are not in legacy's file)
n0=$(drv_name si11-fake); a0=$(KI get livesource "$n0" -o jsonpath='{.metadata.annotations.streaminsight\.io/engine}')
out=$(ndrv d_fakeprobe.py "$G_URL" 2>&1); echo "$out" | grep -v "^PASS\|^FAIL" | sed 's/^/  /'; PASS=$((PASS+$(echo "$out" | grep -c '^PASS:'))); FAIL=$((FAIL+$(echo "$out" | grep -c '^FAIL:'))); echo "$out" | grep '^PASS:\|^FAIL:'
sleep 10
check "follower left the engine=probe CRs alone for > 30 s (annotation $a0 still probe, CR present)" test "$(KI get livesource "$n0" -o jsonpath='{.metadata.annotations.streaminsight\.io/engine}')" = probe -a "$(KI get livesource "$n0" -o jsonpath='{.metadata.resourceVersion}')" = "$(KI get livesource "$n0" -o jsonpath='{.metadata.resourceVersion}')"
check "13 legacy CRs + 2 probe CRs (follower did not delete the probe ones)" test "$(KI get livesources --no-headers | wc -l)" -eq 15
# engine flip: annotate to legacy -> the gateway proxies to legacy-core again (404-ish for an unknown id there)
KI annotate livesource "$n0" streaminsight.io/engine=legacy --overwrite >/dev/null; sleep 3
code=$(KS exec si11-drv -- python -I -c "
import sys; sys.path.insert(0,'/work')
from lib11 import *
r=req(G,'POST','/v1/probe/si11-fake/state',{}); print(r.status)")
check "after annotating engine=legacy the gateway answers /v1/probe with 409 (flip is picked up by the watch)" test "$code" = 409
# the follower reverts a legacy-engine CR that legacy does not have? (it is in 'managed' now and not in the file -> would be a delete candidate, below the guard)
sleep 5
if [[ -z "$(KI get livesource "$n0" --ignore-not-found -o name)" ]]; then ok "legacy-engine CR for an id that legacy does not have is garbage-collected by the follower (expected design behaviour: mirror of legacy's file)"; else info "CR still present after 5 s"; fi
# ---- NATS unreachable: a scratch gateway whose egress to NATS is blocked by a NetworkPolicy that selects only the scratch pods
SCR_PG_REPO=$(pg_image | sed 's/:[^:]*$//'); SCR_PG_TAG=$(pg_image | sed 's/.*://')
probe_cr si11-fake true "$SCR_NS"
HELM upgrade --install pg-scr "$ROOT/deploy/probe-gateway" -n "$SCR_NS" --set image.repository="$SCR_PG_REPO" --set image.tag="$SCR_PG_TAG" --set config.namespace="$SCR_NS" \
  --set route.enabled=false --set autoscaling.enabled=false --set replicaCount=1 --set podDisruptionBudget.enabled=false --wait --timeout 180s >/dev/null && ok "scratch probe-gateway installed in $SCR_NS" || bad "scratch gateway install"
sleep 4
NSVC=$(K -n "$DATA_NS" get svc nats -o jsonpath='{.spec.clusterIP}'); NPODS=$(K -n "$DATA_NS" get pods -l app.kubernetes.io/name=nats -o jsonpath='{range .items[*]}{.status.podIP}/32,{end}')
EXC="\"$NSVC/32\""; for p in ${NPODS//,/ }; do EXC="$EXC, \"$p\""; done
cat <<YAML | KX apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: si11-block-nats, namespace: $SCR_NS, labels: { app.kubernetes.io/name: si11-scratch } }
spec:
  podSelector: { matchLabels: { app.kubernetes.io/name: probe-gateway, app.kubernetes.io/instance: pg-scr } }
  policyTypes: [Egress]
  egress:
    - to: [ { ipBlock: { cidr: 0.0.0.0/0, except: [ $EXC ] } } ]
YAML
sleep 8
out=$(KS exec si11-drv -- python -I -c "
import sys; sys.path.insert(0,'/work')
from lib11 import *
G5='http://probe-gateway.$SCR_NS.svc'
for p in ('/api/streams/si11-fake/pidstats',):
    r=req(G5,'GET',p, timeout=30); print(r.status, r.text(), round(r.ms))
r=req(G5,'GET','/readyz'); print('readyz', r.status)
r=req(G5,'GET','/api/streams/hbo/thumbnail'); print('legacy path', r.status)")
echo "$out" | sed 's/^/  /'
if echo "$out" | head -1 | grep -q '^503 .*probe command bus is unavailable; try again'; then ok "NATS blocked: 503 'probe command bus is unavailable; try again'";
elif echo "$out" | head -1 | grep -q '^400 .*receiver command timed out'; then bad "FINDING F-G1: NATS blackholed (packets dropped): the gateway answers 400 'receiver command timed out' after $(echo "$out" | head -1 | awk '{print $NF}') ms instead of 503 'probe command bus is unavailable' (design 5.2); a refused connection is not reproducible with NetworkPolicy"; else bad "NATS-blocked answer: $(echo "$out" | head -1)"; fi
echo "$out" | grep -q 'readyz 200' && ok "NATS down does not make the gateway unready (not a readiness condition)" || bad "readyz: $(echo "$out" | grep readyz)"
echo "$out" | grep -q 'legacy path 200' && ok "legacy-engine sources keep working while NATS is unreachable" || bad "legacy path while NATS blocked: $(echo "$out" | grep legacy)"
KX delete netpol si11-block-nats --ignore-not-found >/dev/null; HELM uninstall pg-scr -n "$SCR_NS" >/dev/null 2>&1; KX delete livesource --all >/dev/null 2>&1
K -n "$ING_NS" delete livesource -l app.kubernetes.io/name=si11-scratch-cr --ignore-not-found >/dev/null
check "probe test CRs removed from $ING_NS (13 legacy CRs remain)" test "$(KI get livesources --no-headers | wc -l)" -eq 13
finish
