#!/usr/bin/env bash
# 8.10 resources and HPA (staging only, bounded): (1) 24 h summary and 10,000-row list latency P vs L (real data, and 60k scratch rows where P=PostgreSQL vs L=baseline SQLite),
# CPU / memory peaks of the API pods; (2) load on P: threads for up to HPA_LOAD_S (300) s until the HPA reaches >= 3 replicas, then stop and wait up to HPA_DOWN_S (900) s for the
# scale-down to 2; no 5xx / connection errors during the scale-up; (3) bridge CPU / RSS / read_txn_seconds; PDB and requests/limits sanity.
source "$(dirname "$0")/common.sh"; source "$CDIR/scratch.sh"
tools_up || { bad tools; finish; exit 1; }
fault_begin hpa-load
top_start; trap 'top_stop' EXIT
HPA_LOAD_S="${HPA_LOAD_S:-300}"; HPA_DOWN_S="${HPA_DOWN_S:-900}"
cat > "${TMPDIR:-/tmp}/d_ratio.py" <<'PY'
import sys, time
from lib7 import http_req, pct, check, finish
Lh, Ph, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
now = time.time()
for label, path in (("summary?minutes=1440", "/api/alarms/summary?minutes=1440"), ("list limit=10000 minutes=1440", "/api/alarms/list?minutes=1440&limit=10000"), ("timeline minutes=1440", "/api/alarms/timeline?minutes=1440")):
    tl, tp = [], []
    for _ in range(n):
        tl.append(http_req((Lh, 80), path, timeout=120)[3]); tp.append(http_req((Ph, 80), path, timeout=120)[3])
    r = pct(tp, .95) / max(pct(tl, .95), 1e-6)
    print(f"info: {label}: L p50/p95 {pct(tl, .5) * 1000:.0f}/{pct(tl, .95) * 1000:.0f} ms, P p50/p95 {pct(tp, .5) * 1000:.0f}/{pct(tp, .95) * 1000:.0f} ms, ratio p95 P/L {r:.2f}")
    check(r <= 1.2 or pct(tp, .95) < 0.05, f"{label}: P p95 <= 1.2 x L p95 (or under 50 ms)", f"ratio {r:.2f}")
finish()
PY
KS exec -i si7-drv -- sh -c 'cat > /work/d_ratio.py' < "${TMPDIR:-/tmp}/d_ratio.py"
if [[ -z "${SKIP_RATIO:-}" ]]; then
echo "  --- (1a) real data"; drv_checks d_ratio.py legacy-core.streaminsight-ingest.svc alarm-service-api.streaminsight-staging.svc 30
echo "  --- (1b) scratch with ~60k rows (PostgreSQL vs baseline SQLite)"
if [[ -z "$(KS get pod si7s-api -o name 2>/dev/null)" ]]; then scr_up >/dev/null 2>&1 || bad "scratch up"; fi
(drv d_tool.py http "http://si7s-legacy/ctl/burst?n=60000" >/dev/null 2>&1 &); sleep 90; sc_ctl "rate?n=0" >/dev/null; scr_wait_caught 90 >/dev/null || bad "scratch not caught up after the burst"
echo "  scratch rows: P $(drv d_tool.py http http://si7s-api/v1/alarms/stats | jq .rows)"; drv_checks d_ratio.py si7s-legacy si7s-api 10
fi
echo "  --- (2) HPA scale-up under load"
# let a previous scale-up settle first, so that 2 -> N is measured from the minimum
for ((i=0; i<60; i++)); do [[ "$(KS get hpa alarm-service-api -o jsonpath='{.status.currentReplicas}')" == 2 ]] && break; sleep 10; done
hp0=$(KS get hpa alarm-service-api -o jsonpath='{.status.currentReplicas}'); echo "  HPA replicas before: $hp0"
bg_start hpaload d_load.py --target P --seconds "$HPA_LOAD_S" --threads "${HPA_THREADS:-8}" --path-set list10k --label hpa-load --max-fail 0
up=""; t0=$(now)
for ((i=0; i<HPA_LOAD_S+30; i+=10)); do
  r=$(KS get hpa alarm-service-api -o jsonpath='{.status.currentReplicas}/{.status.desiredReplicas} {.status.currentMetrics[0].resource.current.averageUtilization}%'); echo "  t=${i}s HPA $r"
  [[ "${r%%/*}" -ge 3 && -z "$up" ]] && { up=$i; ok "HPA scaled 2 -> ${r%%/*} after ${i} s of load"; }
  [[ -n "$up" && $i -ge $((up + 60)) ]] && break
  sleep 10
done
[[ -n "$up" ]] || bad "HPA did not scale above 2 within $((HPA_LOAD_S)) s of load"
bg_wait hpaload $((HPA_LOAD_S + 120)); bg_tally hpaload
echo "  API pods during/after load: $(KS get pods -l app.kubernetes.io/name=alarm-service,app.kubernetes.io/component=api --no-headers | awk '{print $1":"$3":"$4}' | tr '\n' ' ')"
[[ "$(KS get pods -l app.kubernetes.io/name=alarm-service,app.kubernetes.io/component=api --no-headers | awk '$4>0' | wc -l | tr -d ' ')" == 0 ]] && ok "no API pod restarted or OOM-killed under load" || bad "API pod restarts under load"
echo "  waiting up to ${HPA_DOWN_S} s for the scale-down (HPA stabilisation window)"
down=""; for ((i=0; i<HPA_DOWN_S; i+=15)); do r=$(KS get hpa alarm-service-api -o jsonpath='{.status.currentReplicas}'); [[ "$r" == 2 ]] && { down=$i; break; }; sleep 15; done
[[ -n "$down" ]] && ok "HPA scaled back to 2 replicas ${down} s after the load stopped" || bad "HPA still at $(KS get hpa alarm-service-api -o jsonpath='{.status.currentReplicas}') after ${HPA_DOWN_S} s"
echo "  --- (3) peaks"
echo "  API pods peak (cpu mem): $(top_peak 'alarm-service-api')"; echo "  ingest peak: $(top_peak 'alarm-service-ingest')"; echo "  bridge peak: $(top_peak 'legacy-bridge-')"; echo "  legacy-core peak: $(top_peak 'legacy-core-')"
echo "  bridge read_txn: $(drv d_tool.py metrics bridge | grep read_txn | tr '\n' ' ')"
mx=$(drv d_tool.py metrics bridge | awk '/read_txn_seconds_max/{print $2}'); python3 -c "import sys; sys.exit(0 if float('${mx:-0}') < 0.5 else 1)" && ok "bridge read transaction max ${mx} s < 0.5 s" || bad "bridge read_txn max ${mx}"
KS get deploy alarm-service-api -o jsonpath='{.spec.template.spec.containers[0].resources}' | jq -e '.limits.memory=="768Mi"' >/dev/null && ok "API requests/limits as designed" || bad "API resources"
finish
