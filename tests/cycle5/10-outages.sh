#!/usr/bin/env bash
# 6.7 Dependency outages on SCRATCH pods (own schema `catscratch`; the shared PostgreSQL/legacy-core/NATS are never taken down): PostgreSQL unreachable,
# analysis service unreachable, legacy-core / in-use checker unreachable (see 06), tus expiry (60 s), NATS independence, AppArmor denials.
source "$(dirname "$0")/common.sh"
tools_start || exit 1
trap 'scr_cleanup' EXIT
den0=$(denials)
# NATS independence: the service has no NATS client, setting or connection
n=$(KI exec deploy/media-catalog-api -c media-catalog-api -- sh -c 'grep -rli nats /opt/media-catalog/src | wc -l; env | grep -ci nats' | tr '\n' ' '); [[ "$n" == "0 0 " ]] && ok "no NATS code or setting in the catalog (it is NATS-independent by design: events are not published in cycle 5)" || bad "nats references: $n"
conn=$(KI exec deploy/media-catalog-api -c media-catalog-api -- sh -c 'cat /proc/net/tcp | awk "NR>1 && \$4==\"01\" {print \$3}" | wc -l'); echo "  established TCP connections in a catalog pod: $conn (PostgreSQL, importer, NFS)"
# 1. PostgreSQL unreachable
scr_pod ct5-scr-pg '{"CAT_DB_URL":"postgresql://x:x@10.43.255.250:5432/catalog?connect_timeout=2","CAT_IMPORT_INTERVAL_S":"0"}' || true
for i in $(seq 40); do [[ -n "$(scr_ip ct5-scr-pg)" ]] && break; sleep 1; done
absorb < <(Tb outage.py db-down "$(scr_url ct5-scr-pg)")
r=$(KI get pod ct5-scr-pg -o jsonpath='{.status.containerStatuses[0].restartCount} {.status.containerStatuses[0].ready}'); echo "  scratch pod restarts/ready: $r"
[[ "${r%% *}" == 0 ]] && ok "the pod with PostgreSQL unreachable was not restarted by the liveness probe (ready=${r##* })" || bad "restarts $r"
# gateway view: the Service loses endpoints when readiness fails; emulated by the scratch pod being unready (documented behaviour of /readyz)
KI delete pod ct5-scr-pg --wait=false >/dev/null 2>&1
# 2. analysis service unreachable
scr_pod ct5-scr-an '{"CAT_ANALYZE_URL":"http://10.43.255.250:9/api/analyze","CAT_IMPORT_INTERVAL_S":"0","CAT_INUSE_URLS":"[]"}'
absorb < <(Tb outage.py analysis-down "$(scr_url ct5-scr-an)")
KI delete pod ct5-scr-an --wait=false >/dev/null 2>&1
# 3. expiry
scr_pod ct5-scr-ex '{"CAT_UPLOAD_EXPIRY_S":"60","CAT_JANITOR_INTERVAL_S":"5","CAT_IMPORT_INTERVAL_S":"0"}'
out=$(T outage.py expiry "$(scr_url ct5-scr-ex)" 75 2>&1); echo "$out" | grep -v '^UID' | absorb
uid=$(echo "$out" | awk '/^UID/{print $2}')
n=$(KI exec ct5-scr-ex -c media-catalog-api -- sh -c "ls /var/lib/streamscope/.staging | grep -c $uid" 2>/dev/null | tr -d ' '); [[ "$n" == 0 ]] && ok "the expired session's .part is gone from .staging" || bad ".part still there ($n)"
KI delete pod ct5-scr-ex --wait=false >/dev/null 2>&1
# 4. AppArmor
den1=$(denials); [[ "$den1" == "$den0" ]] && ok "no new AppArmor denials (apparmor=DENIED, excluding coredns and signal=urg)" || bad "AppArmor denials: $den0 -> $den1 ($(denials_all=1; node 'sudo -n dmesg | grep "apparmor=\"DENIED\"" | tail -3 | cut -c1-200'))"
n=$(KI get pods -l "$SEL_CAT" -o jsonpath='{range .items[*]}{.metadata.annotations}{"\n"}{end}' | grep -c Unconfined); [[ "$n" == 0 ]] && ok "catalog pods run with the default AppArmor profile (no Unconfined)" || bad "Unconfined annotation"
finish
