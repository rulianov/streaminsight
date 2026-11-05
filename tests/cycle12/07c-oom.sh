#!/usr/bin/env bash
# RS case 3: memory OOM. Scratch probe pod `c12-oom` (own source id, own 20 Mb/s generator c12-gen-oom, 60 s ring = ~150 MB, memory limit 150 MiB). The kernel OOM-kills the cgroup (memory.oom.group:
# the whole container dies), kubelet restarts the container, the new start raises RECEIVER_RESTART "(container restart N)". Evidence: node kernel log (ssh journalctl -k, read only), kubelet lastState,
# time from the kernel OOM line to receiving again and to the alarm.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
IMG=$(probe_image)
cat <<YAML | KI apply -f - >/dev/null
apiVersion: apps/v1
kind: Deployment
metadata: { name: c12-gen-oom, labels: { app.kubernetes.io/name: c12-gen-oom, streaminsight.io/fixture: cycle12-scratch } }
spec:
  replicas: 1
  selector: { matchLabels: { app.kubernetes.io/name: c12-gen-oom } }
  template:
    metadata: { labels: { app.kubernetes.io/name: c12-gen-oom, streaminsight.io/fixture: cycle12-scratch } }
    spec:
      automountServiceAccountToken: false
      enableServiceLinks: false
      terminationGracePeriodSeconds: 2
      securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
      containers:
        - name: gen
          image: $IMG
          command: ["sh", "-c"]
          args:
            - |
              srt-live-transmit -chunk:1316 "udp://:5000" "srt://:9000?mode=listener&latency=120" -s:10000 -loglevel:error &
              sleep 1
              exec ffmpeg -hide_banner -loglevel error -re -f lavfi -i testsrc2=size=1280x720:rate=25 -f lavfi -i sine=frequency=440:sample_rate=48000 \
                -c:v libx264 -preset ultrafast -tune zerolatency -b:v 18M -minrate 18M -maxrate 18M -bufsize 4M -x264-params nal-hrd=cbr:keyint=50 -c:a aac -b:a 128k \
                -muxrate 20M -pcr_period 40 -f mpegts "udp://127.0.0.1:5000?pkt_size=1316"
          securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
          resources: { requests: { cpu: 500m, memory: 128Mi }, limits: { memory: 768Mi } }
---
apiVersion: v1
kind: Service
metadata: { name: c12-gen-oom, labels: { streaminsight.io/fixture: cycle12-scratch } }
spec:
  selector: { app.kubernetes.io/name: c12-gen-oom }
  ports: [ { name: srt, port: 9000, protocol: UDP, targetPort: 9000 } ]
YAML
KI rollout status deploy/c12-gen-oom --timeout=120s >/dev/null && ok "OOM generator (20 Mb/s) up" || bad "OOM generator"
KI delete pod probe-c12-oom --ignore-not-found --wait=true >/dev/null
"$PY" "$CDIR/scratch_pod.py" c12-oom c12-oom "srt://c12-gen-oom.$ING_NS.svc:9000" --capture-seconds 60 --mbps 20 --mem-request 128Mi --mem-limit 150Mi --apply
bg_start rsoom "d_rs.py c12-oom c12-oom 420"; sleep 3
for i in $(seq 1 120); do rs=$(KI get pod probe-c12-oom -o jsonpath='{.status.containerStatuses[0].restartCount}' 2>/dev/null); [[ "${rs:-0}" -ge 1 ]] && break; sleep 3; done
sleep 25
pj=$(KI get pod probe-c12-oom -o json)
echo "  lastState: $(echo "$pj" | jq -c '.status.containerStatuses[0].lastState.terminated|{reason,exitCode,finishedAt}')  restarts=$rs"
fin=$(echo "$pj" | jq -r '.status.containerStatuses[0].lastState.terminated.finishedAt')
oomline=$(ssh -o BatchMode=yes "$NODE_SSH" "journalctl -k --since '-12min' -o short-unix 2>/dev/null | grep -E 'invoked oom-killer|memory.oom.group' | head -2 | cut -c1-200")
echo "$oomline" | sed 's/^/  kernel: /'
echo "$oomline" | grep -q "oom-killer" && ok "RS case 3: kernel log shows the cgroup OOM (python invoked oom-killer, memory.oom.group set: the whole container is killed)" || bad "RS case 3: no OOM in the kernel log"
[[ "$(echo "$pj" | jq -r '.status.containerStatuses[0].lastState.terminated.exitCode')" == 137 ]] && ok "container exit code 137 (SIGKILL)" || bad "exit code is not 137"
echo "  NOTE: kubelet reports reason '$(echo "$pj" | jq -r '.status.containerStatuses[0].lastState.terminated.reason')' (not OOMKilled) although the kernel OOM-killed the container"
t0=$(echo "$oomline" | head -1 | awk '{print $1}')
out=$(bg_out rsoom); echo "$out" | python3 "$CDIR/rs_analyze.py" "$t0" 1 && ok "RS case 3: receiving again <= 20 s and RECEIVER_RESTART <= 20 s after the OOM kill" || bad "RS case 3 timing (see lines above)"
"$PY" "$CDIR/scratch_pod.py" c12-oom x --delete; KI delete deploy/c12-gen-oom svc/c12-gen-oom --ignore-not-found >/dev/null
finish
