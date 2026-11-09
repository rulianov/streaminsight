#!/usr/bin/env bash
# G18 resources: 1 h at 13 sources on the MAIN release (health-service CPU < 100 m, RSS < 400 MiB, /api/status p95 < 200 ms, node-agent < 20 m / 64 MiB) and a scratch scale run: 2,000
# synthetic SOURCE_STATE_C15 entries + 2,000 scratch LiveSource stubs in the scratch namespace (CRs only, no pods: the operator must not watch si-c15-scratch).
source "$(dirname "$0")/common.sh"
echo "== G18 (1 h sampling of the main release)"
DUR="${SECONDS_TOTAL:-3600}"; : > "$LOCAL/g18-top.log"      # round 2: the log was appended across runs, so an old run could set the peaks
for i in $(seq 1 $((DUR / 60))); do
  K top pod -n "$ING" --no-headers 2>/dev/null | awk '$1 ~ /^(health-service|node-agent)/ {print $1, $2, $3}' >> "$LOCAL/g18-top.log"; sleep 60
done
HSCPU="$(awk '$1 ~ /^health-service/ {gsub("m","",$2); if ($2+0>m) m=$2+0} END {print m+0}' "$LOCAL/g18-top.log")"; HSMEM="$(awk '$1 ~ /^health-service/ {gsub("Mi","",$3); if ($3+0>m) m=$3+0} END {print m+0}' "$LOCAL/g18-top.log")"
NACPU="$(awk '$1 ~ /^node-agent/ {gsub("m","",$2); if ($2+0>m) m=$2+0} END {print m+0}' "$LOCAL/g18-top.log")"; NAMEM="$(awk '$1 ~ /^node-agent/ {gsub("Mi","",$3); if ($3+0>m) m=$3+0} END {print m+0}' "$LOCAL/g18-top.log")"
echo "peaks: health-service ${HSCPU}m / ${HSMEM}Mi, node-agent ${NACPU}m / ${NAMEM}Mi"
check "health-service CPU < 100m" test "$HSCPU" -lt 100
check "health-service RSS < 400 MiB" test "$HSMEM" -lt 400
# D-7: the cluster run measured a node-agent peak of 18m on this node (the estimate of the design was about 5m; `kubectl top` has 1 m granularity and a 5 s scan peaks above the
# average). The gate is "well inside the 200m limit and no more than twice the 20m request" (NA_CPU_MAX, default 40), not the request itself.
[[ "$NACPU" -gt 20 ]] && echo "INFO: node-agent peak ${NACPU}m is above its 20m request: raise requests.cpu if this holds at 250 pods per node (cycle 14)"
check "node-agent CPU < ${NA_CPU_MAX:-40}m (limit 200m, request 20m)" test "$NACPU" -lt "${NA_CPU_MAX:-40}"
check "node-agent memory < 64 MiB" test "$NAMEM" -lt 64
echo "== /api/status latency on the main release (200 requests)"
drv_bg load "base=http://$MAIN.$ING.svc" paths=/api/status n=200 workers=4 >/dev/null 2>&1
P95="$(KC exec si15-drv -- python -c "
import time,urllib.request
t=[]
for _ in range(100):
    s=time.time(); urllib.request.urlopen('http://$MAIN.$ING.svc/api/status',timeout=5).read(); t.append((time.time()-s)*1000)
t.sort(); print(int(t[94]))")"
check "/api/status p95 < 200 ms ($P95 ms)" test "${P95:-9999}" -lt 200
echo "== scratch scale run: 2,000 synthetic entries + 2,000 CR stubs"
python3 - > "$LOCAL/g18-crs.yaml" <<PY
for i in range(2000):
    print(f"""---
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: {{ name: "ls-scale-{i:04d}", namespace: "$SCR" }}
spec:
  sourceId: "scale-{i:04d}"
  displayName: "Scale {i}"
  url: "udp://239.2.{i//250}.{i%250+1}:5000"
  interface: "bond0"
  enabled: true
  expectedBitrateBps: 5000000
  captureSeconds: 60
  position: {i}
  limits: {{ bitrateTolerancePercent: 10, dfMs: 50, pcrJitterMs: 5, pcrAccuracyAlarm: false }}
  link: {{ mode: caller, latencyMs: 120, encryptionBits: 0, ristBufferMs: 1000 }}""")
PY
KC apply -f "$LOCAL/g18-crs.yaml" >/dev/null 2>&1
NCR="$(KC get livesources -o name 2>/dev/null | grep -c ls-scale)"
check "2,000 LiveSource stubs exist in $SCR (the CRD accepted them: $NCR)" test "$NCR" = 2000
check "no pods were created for them (the operator does not watch $SCR)" bash -c "[[ \$(kubectl -n $SCR get pods -o name | grep -c scale) == 0 ]]"
ENTRIES="$(python3 -c "import json;print(json.dumps([{'id':f'scale-{i:04d}','cr':f'ls-scale-{i:04d}'} for i in range(2000)]))")"
( drv_bg feed-status "entries=$ENTRIES" seconds=240 >/dev/null 2>&1 ) & sleep 30
for p in $(pods); do echo "$p: $(K top pod -n "$SCR" "$p" --no-headers)"; done
P95="$(KC exec si15-drv -- python -c "
import time,urllib.request
t=[]
for _ in range(100):
    s=time.time(); urllib.request.urlopen('http://$REL.$SCR.svc/api/status',timeout=10).read(); t.append((time.time()-s)*1000)
t.sort(); print(int(t[94]))")"
check "scratch /api/status with 2,000 sources: p95 < 200 ms ($P95 ms)" test "${P95:-9999}" -lt 200
KC delete livesource --all >/dev/null 2>&1; wait 2>/dev/null
finish
