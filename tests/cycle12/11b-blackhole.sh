#!/usr/bin/env bash
# F1 with a REAL blackhole. A NetworkPolicy cannot do it here (k3s' policy controller REJECTs new connections at once and lets established flows through), so the blackhole is a TCP proxy pod
# `si12-proxy` in front of NATS (d_proxy.py): while the flag /work/bh exists it swallows bytes in both directions and never answers new connections; lifting it closes the connections that lived
# through it. The shared NATS server is never touched. Gateway side: a scratch copy of the live probe-gateway pod (same ServiceAccount) with PG_NATS_URL -> the proxy. Probe side: a scratch multicast
# probe `c12-f1` (own source id, group of `la`) with PROBE_NATS_URL -> the proxy.
# Usage: 11b-blackhole.sh gw | probe
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
IMG=$(probe_image); PROXY="nats://si12-proxy.$ING_NS.svc:4222"
KI create cm si12-proxy-script --from-file=d_proxy.py="$CDIR/d_proxy.py" --dry-run=client -o yaml | KI apply -f - >/dev/null
KI delete pod si12-proxy --ignore-not-found --wait=true >/dev/null
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si12-proxy, labels: { app.kubernetes.io/name: si12-proxy, streaminsight.io/fixture: cycle12-scratch } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $IMG
      command: ["python", "-I", "/scripts/d_proxy.py"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 50m, memory: 64Mi }, limits: { memory: 256Mi } }
      volumeMounts: [ { name: work, mountPath: /work }, { name: scripts, mountPath: /scripts } ]
  volumes: [ { name: work, emptyDir: {} }, { name: scripts, configMap: { name: si12-proxy-script } } ]
---
apiVersion: v1
kind: Service
metadata: { name: si12-proxy, labels: { streaminsight.io/fixture: cycle12-scratch } }
spec:
  selector: { app.kubernetes.io/name: si12-proxy }
  ports: [ { name: nats, port: 4222, targetPort: 4222 } ]
YAML
KI wait --for=condition=Ready pod/si12-proxy --timeout=60s >/dev/null && sleep 3 && ok "NATS blackhole proxy up" || { bad "proxy"; finish; exit 1; }
bh_on()  { KI exec si12-proxy -- sh -c 'touch /work/bh'; }
bh_off() { KI exec si12-proxy -- sh -c 'rm -f /work/bh'; }
j() { echo "$1" | jq -r "$2"; }
case "${1:-gw}" in
gw)
  KS get deploy probe-gateway -o json | jq --arg u "$PROXY" '{apiVersion:"v1",kind:"Pod",metadata:{name:"si12-gw",labels:{"app.kubernetes.io/name":"si12-scratch-gw","streaminsight.io/fixture":"cycle12-scratch"}},spec:(.spec.template.spec|.terminationGracePeriodSeconds=2|.containers[0].env|=map(if .name=="PG_NATS_URL" then .value=$u else . end))}' | KS apply -f - >/dev/null
  KS wait --for=condition=Ready pod/si12-gw --timeout=120s >/dev/null && ok "scratch probe-gateway 1.1.0 pod ready (bus = proxy)" || { bad "scratch gateway"; finish; exit 1; }
  GIP=$(KS get pod si12-gw -o jsonpath='{.status.podIP}'); sleep 4
  drv_checks d_f1.py baseline "$GIP" c12-synth-srt
  bh_on; t0=$(date +%s); sleep 1
  drv_checks d_f1.py blackhole "$GIP" c12-synth-srt
  while (( $(date +%s) - t0 < 45 )); do sleep 2; done
  drv_checks d_f1.py stale "$GIP" c12-synth-srt
  drv_checks d_f1.py legacy "$GIP" c12-synth-srt
  bh_off; sleep 2
  drv_checks d_f1.py recovered "$GIP" c12-synth-srt
  KS delete pod si12-gw --wait=false >/dev/null
  ;;
probe)
  "$PY" "$CDIR/scratch_pod.py" c12-f1 c12-f1 --like ls-la-b737ca7ee5 --env PROBE_NATS_URL=$PROXY --apply
  KI wait --for=condition=Ready pod/probe-c12-f1 --timeout=90s >/dev/null; sleep 20
  b=$(drv d_snap.py c12-f1); echo "  before: $b" | cut -c1-200
  [[ "$(j "$b" .status)" == running ]] && ok "scratch probe running through the proxy" || { bad "scratch probe not running"; finish; exit 1; }
  bh_on; tb=$(date +%s); echo "  [$(date -u +%T)] NATS blackholed for the probe (5 min)"; sleep 300
  a0=$(drv d_snap.py c12-f1); echo "  during (stale KV): age $(j "$a0" .age) s"
  bh_off; te=$(date +%s)
  for i in $(seq 1 40); do a=$(drv d_snap.py c12-f1); age=$(j "$a" .age); [[ "$age" != null && "${age%.*}" -lt 5 && "$(j "$a" .pub)" != "$(j "$b" .pub)" ]] && break; sleep 2; done
  rec=$(( $(date +%s) - te )); echo "  after: $a" | cut -c1-260; echo "  first fresh KV value $rec s after unblocking"
  { [[ "$(j "$a0" .age)" == null ]] || python3 -c "import sys;sys.exit(0 if float('$(j "$a0" .age)')>60 else 1)"; } && ok "KV gap visible during the outage (the entry expired after its 90 s ttl: key absent or older than 60 s)" || bad "no KV gap during the blackhole"
  [[ "$(j "$a" .boot)" == "$(j "$b" .boot)" && "$(j "$a" .pid)" == "$(j "$b" .pid)" ]] && ok "same boot and receiver pid: the probe never restarted" || bad "boot/pid changed"
  [[ "$(KI get pod probe-c12-f1 -o jsonpath='{.status.containerStatuses[0].restartCount}')" == 0 ]] && ok "container restartCount 0 (watchdog did not fire)" || bad "container restarted"
  python3 - "$(j "$b" .packets)" "$(j "$a" .packets)" "$(j "$b" .bps)" "$(( $(date +%s) - tb ))" <<'PY' && ok "packets counter kept growing through the outage (reception continued)" || bad "packet counter did not grow as expected"
import sys
p0, p1, bps, dt = float(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
exp = bps / 8 / 188 * dt
print(f"  packets grew by {p1 - p0:.0f}, expected about {exp:.0f} over {dt:.0f} s")
sys.exit(0 if (p1 - p0) > 0.9 * exp else 1)
PY
  [[ "$(j "$a" .publisher_drops)" -gt 0 ]] && ok "publisher_drops counted ($(j "$a" .publisher_drops))" || bad "publisher_drops not counted"
  [[ $rec -le 30 ]] && ok "telemetry/KV fresh again $rec s after unblocking (<= 30 s)" || bad "recovery took $rec s"
  "$PY" "$CDIR/scratch_pod.py" c12-f1 x --delete
  ;;
esac
KI delete pod si12-proxy --ignore-not-found --wait=false >/dev/null; KI delete svc si12-proxy --ignore-not-found >/dev/null
finish
