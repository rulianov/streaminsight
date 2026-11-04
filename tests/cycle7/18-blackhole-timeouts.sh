#!/usr/bin/env bash
# Timeouts (not just refused connections): SCRATCH API pods whose PostgreSQL / legacy URL is a blackhole (10.255.255.1: packets dropped, so only the client timeouts end the wait).
#  bh1: DB blackholed, legacy reachable (stand-in)  -> every /api/alarms* request is answered from legacy within the connect timeout, /healthz 200, /readyz 503
#  bh2: DB blackholed AND legacy blackholed          -> a bounded error (no hang), /healthz 200
#  bh3: DB refused (label), legacy reachable, fallback on: latency is small (control)
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
if [[ -z "$(KS get pod si7s-api -o name 2>/dev/null)" ]]; then scr_up >/dev/null 2>&1 || { bad "scratch"; finish; exit 1; }; fi
bhapi() { # name dburl legacyurl
  local env; env="$(scr_env_al | grep -v 'AL_DB_URL\|AL_LEGACY_URL')
        - { name: AL_DB_URL, value: \"$2\" }
        - { name: AL_LEGACY_URL, value: \"$3\" }"
  SP_ARGS='args: ["api"]' SP_ENV="$env" SP_MOUNTS='{ name: t, mountPath: /tmp }' SP_VOLUMES='{ name: t, emptyDir: {} }' scr_pod "$1" "$(scr_img)" 10001 8080; scr_wait "$1"; }
bhapi si7s-api-bh1 "postgresql://nobody:x@10.255.255.1:5432/none" "http://si7s-legacy"
bhapi si7s-api-bh2 "postgresql://nobody:x@10.255.255.1:5432/none" "http://10.255.255.1"
cat > "${TMPDIR:-/tmp}/bh.py" <<'PY'
import sys
from lib7 import http_req, check, finish
for host, mode in (("si7s-api-bh1", "fallback"), ("si7s-api-bh2", "both-down")):
    s, h, b, t = http_req((host, 80), "/healthz"); check(s == 200, f"{host}: /healthz 200")
    s, h, b, t = http_req((host, 80), "/readyz", timeout=30); print(f"info: {host} /readyz {s} in {t:.1f} s"); check(s == 503 and t < 12, f"{host}: /readyz 503 within 12 s (DB connect timeout), got {s} in {t:.1f} s")
    p = "/api/alarms/list?minutes=5&limit=5"
    s, h, b, t = http_req((host, 80), p, timeout=60)
    sl, hl, bl, tl = http_req(("si7s-legacy", 80), p)
    print(f"info: {host} {p} -> {s} {h.get('x-si-upstream')} {b[:80]!r} in {t:.1f} s")
    if mode == "fallback":
        check(s == 200 and h.get("x-si-upstream") == "legacy-core" and b == bl and t < 15, f"{host}: answered from legacy within {t:.1f} s (DB connect timeout + relay), X-SI-Upstream: legacy-core")
    else:
        check(s in (502, 503, 504) and t < 30, f"{host}: bounded error {s} in {t:.1f} s (no hang)")
    s, h, b, t = http_req((host, 80), "/healthz"); check(s == 200, f"{host}: /healthz still 200 after the failed requests")
finish()
PY
KS exec -i si7-drv -- sh -c 'cat > /work/bh.py' < "${TMPDIR:-/tmp}/bh.py"
drv_checks bh.py
[[ "$(scr_restarts si7s-api-bh1)" == 0 && "$(scr_restarts si7s-api-bh2)" == 0 ]] && ok "neither pod restarted" || bad "restart"
KS delete pod,svc si7s-api-bh1 si7s-api-bh2 --ignore-not-found >/dev/null 2>&1
finish
