#!/usr/bin/env bash
# Remove everything the cycle 7 tests created. KEEP_SOAK=1 keeps the soak CronJob + results ConfigMap (default keeps them: the soak must run 24 h; set DROP_SOAK=1 to remove).
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
scr_down && ok "scratch pipeline removed (pods, services, PVCs, policies, schema alscratch)" || bad "scratch leftovers: $(KS get pods -l app.kubernetes.io/name=$SCR -o name | tr '\n' ' ')"
KS delete svc si7-ingest-metrics --ignore-not-found >/dev/null
if [[ -n "${DROP_SOAK:-}" ]]; then KS delete cronjob,cm,sa,role,rolebinding -l app.kubernetes.io/name=si7-soak --ignore-not-found >/dev/null; ok "soak objects removed"; else echo "  soak CronJob and ConfigMap cycle7-soak-results kept (DROP_SOAK=1 removes them)"; fi
# synthetic native rows / acks on the REAL service (the real-service runs only ack/unack pairs; this is a safety net)
n=$(K -n "$STG_NS" exec si7-drv -- python -c "
import os, psycopg
with psycopg.connect(os.environ['AL_DB_URL'], autocommit=True) as c:
    a = c.execute(\"delete from alarms where origin='probe' and stream_id like 'si7-%'\").rowcount
    b = c.execute(\"delete from alarms where stream_id='PHANTOM'\").rowcount
    u = c.execute(\"update alarms set acknowledged=0, acked_at=NULL, acked_by=NULL where acknowledged<>0 and acked_by like 'si7-%'\").rowcount
    print(a, b, u)" 2>/dev/null)
echo "  safety net on the real service (native test rows, phantom rows, test acks): $n"
KS delete pod -l app.kubernetes.io/name=si7-tools --ignore-not-found >/dev/null 2>&1; KI delete pod -l app.kubernetes.io/name=si7-tools --ignore-not-found >/dev/null 2>&1
KS delete svc -l app.kubernetes.io/name=si7-tools --ignore-not-found >/dev/null 2>&1
[[ -z "$(KS get httproute alarm-service -o name 2>/dev/null)" ]] && ok "route alarm-service is OFF" || bad "route alarm-service present"
finish
