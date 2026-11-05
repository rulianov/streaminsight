#!/usr/bin/env bash
# Does the DB-down fallback (design 0, "DB down") work THROUGH THE SERVICE? The chart's readinessProbe is /healthz when config.legacyFallback is true (cycle 8 fixes F2; it was /readyz, the database ping). Scratch API pod with the SAME probe settings as deploy/scte35-service/templates/deployment-api.yaml
# (periodSeconds 5, timeoutSeconds 4, failureThreshold 2) and its own Service; PostgreSQL egress cut by NetworkPolicy; then: is the pod still an endpoint, does a request through the Service get the fallback answer?
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
KS get pod si8s-api >/dev/null 2>&1 || scr_up >/dev/null 2>&1 || { bad "scratch pipeline"; finish; exit 1; }
SP_PROBES='readinessProbe: { httpGet: { path: /healthz, port: 8080 }, periodSeconds: 5, timeoutSeconds: 4, failureThreshold: 2 }' \
SP_ARGS='args: ["api"]' SP_ENV="$(scr_env_sc)" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod si8s-api2 "$(sc_image)" 10001 8080
scr_wait si8s-api2 && ok "scratch API pod with the chart's readiness probe is Ready" || { bad "pod not ready"; finish; exit 1; }
ip=$(KS get pod si8s-api2 -o jsonpath='{.status.podIP}')
scr_cut si8s-api2 pg >/dev/null; sleep 25
rdy=$(KS get pod si8s-api2 -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}'); ep=$(KS get endpoints si8s-api2 -o jsonpath='{.subsets[*].addresses[*].ip}')
echo "  PostgreSQL cut 25 s ago: Ready=$rdy, Service endpoints='${ep}'"
cat > "${TMPDIR:-/tmp}/o7.py" <<'PY'
import sys
from lib8 import check, finish, http_req
svc, ip = ("si8s-api2", 80), (sys.argv[1], 8080)
s, h, b, t = http_req(svc, "/api/scte35?limit=5", timeout=10)
check(s == 200 and h.get("x-si-upstream") == "legacy-core", f"through the Service: the DB-down fallback answer is served ({s} {b[:60]!r} after {t:.1f} s)")
s, h, b, t = http_req(ip, "/api/scte35?limit=5", timeout=10)
check(s == 200 and h.get("x-si-upstream") == "legacy-core", f"directly on the pod: the fallback works ({s}, X-SI-Upstream={h.get('x-si-upstream')})")
finish()
PY
KS exec -i si8-drv -- sh -c 'cat > /work/o7.py' < "${TMPDIR:-/tmp}/o7.py"
drv_checks o7.py "$ip"
check "pod stays Ready/endpoint while PostgreSQL is down (needed for the fallback to be reachable)" bash -c "[[ '$rdy' == True && -n '$ep' ]]"
scr_restore si8s-api2 pg; sleep 12
[[ "$(KS get pod si8s-api2 -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')" == True ]] && ok "pod Ready again 12 s after PostgreSQL returned" || bad "pod not Ready after recovery"
KS delete pod,svc si8s-api2 --ignore-not-found >/dev/null 2>&1
finish
