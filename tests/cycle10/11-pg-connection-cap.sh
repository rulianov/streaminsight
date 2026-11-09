#!/usr/bin/env bash
# G13 (added for 1.0.3): PostgreSQL connections stay flat and under the cap while the API gets 1,000 requests. Fires 1,000 requests (40 concurrent, GET /v1/notifications/status,
# /api/notifications, /v1/notifications/deliveries, /healthz, /metrics) at localhost inside EVERY pod of the scratch release and of the main release (read-only GETs), and samples
# pg_stat_activity (server side, by application_name 'notification-service%') every 0.5 s through the si-pg pod. Pass: peak per release <= 5 per pod (NT_DB_POOL_MAX) and the count after
# the burst +130 s idle is within the cap and flat over 30 s, total server connections < 80.
source "$(dirname "$0")/common.sh"
PGNS="${DATA_NS}"
sample() { kubectl -n "$PGNS" exec si-pg-1 -c postgres -- psql -U postgres -d postgres -At -F' ' -c "select (select count(*) from pg_stat_activity where backend_type='client backend'), (select count(*) from pg_stat_activity where application_name like 'notification-service%')" 2>/dev/null; }
burst() {   # burst <ns> <pod>
  kubectl -n "$1" exec "$2" -- python -c "
import urllib.request, concurrent.futures as cf
paths=['/v1/notifications/status','/api/notifications','/v1/notifications/deliveries?limit=20','/healthz','/metrics']
def get(i):
    try: return urllib.request.urlopen('http://127.0.0.1:8080'+paths[i%5],timeout=15).status
    except Exception as e: return getattr(e,'code',0)
with cf.ThreadPoolExecutor(40) as ex: r=list(ex.map(get,range(1000)))
print('ok',sum(1 for x in r if x==200),'non200',sum(1 for x in r if x!=200))" 2>&1 | tail -1
}
read -r tot0 ns0 <<<"$(sample)"; echo "before: total=$tot0 notification-service=$ns0"
( while true; do sample; sleep 0.5; done > "$LOCAL/g13-samples.txt" ) & mon=$!
for p in $(pods); do echo "scratch $p: $(burst "$SCR" "$p")"; done
for p in $(KS get pods -l app.kubernetes.io/instance="$MAIN" -o name | sed 's#pod/##'); do echo "main $p: $(burst "$STG" "$p")"; done
kill "$mon" 2>/dev/null; wait "$mon" 2>/dev/null
peak_tot=$(awk '{print $1}' "$LOCAL/g13-samples.txt" | sort -n | tail -1); peak_ns=$(awk '{print $2}' "$LOCAL/g13-samples.txt" | sort -n | tail -1)
echo "during: peak total=$peak_tot peak notification-service=$peak_ns (samples $(wc -l < "$LOCAL/g13-samples.txt"))"
check "peak notification-service connections <= 20 (2 releases x 2 pods x 5)" test "${peak_ns:-999}" -le 20
check "peak total server connections < 80" test "${peak_tot:-999}" -lt 80
sleep 130; read -r tot1 ns1 <<<"$(sample)"; echo "after 130 s idle: total=$tot1 notification-service=$ns1"
sleep 30; read -r tot2 ns2 <<<"$(sample)"; echo "30 s later: total=$tot2 notification-service=$ns2"
# a warmed-up api pool keeps its 2 connections (so idle may sit a little above the cold start value), but it must stay within 5 per pod and flat (a leak grows with the requests)
check "connections after the burst: <= 5 per pod (20) and flat over 30 s (no leak)" test "${ns1:-999}" -le 20 -a "${ns2:-999}" -le "${ns1:-0}"
finish
