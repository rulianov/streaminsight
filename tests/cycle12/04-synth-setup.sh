#!/usr/bin/env bash
# Synthetic source (design 11.1): in-cluster SRT listener generator `c12-gen-srt` (probe image: ffmpeg testsrc2 -> srt-live-transmit, ~5 Mb/s, ClusterIP Service 9000/UDP),
# the CR `c12-synth-srt` (engine=probe, created directly with kubectl) and its probe Pod through the fixture. Nothing is sent on the media VLAN.
# MODE=memory (default) | disk selects spec.ringBuffer of the synthetic CR (D1); re-running with another MODE recreates only the synthetic probe pod.
source "$(dirname "$0")/common.sh"
SYN="$(synth_cr)"; MODE="${MODE:-memory}"; IMG="${IMG:-$(probe_image)}"
cat <<YAML | KI apply -f - >/dev/null
apiVersion: apps/v1
kind: Deployment
metadata: { name: c12-gen-srt, labels: { app.kubernetes.io/name: c12-gen-srt, streaminsight.io/fixture: cycle12-scratch } }
spec:
  replicas: 1
  selector: { matchLabels: { app.kubernetes.io/name: c12-gen-srt } }
  template:
    metadata: { labels: { app.kubernetes.io/name: c12-gen-srt, streaminsight.io/fixture: cycle12-scratch } }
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
                -c:v libx264 -preset ultrafast -tune zerolatency -b:v 4M -minrate 4M -maxrate 4M -bufsize 1M -x264-params nal-hrd=cbr:keyint=50 -c:a aac -b:a 128k \
                -muxrate 5M -pcr_period 40 -f mpegts "udp://127.0.0.1:5000?pkt_size=1316"
          securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
          resources: { requests: { cpu: 500m, memory: 128Mi }, limits: { memory: 768Mi } }
---
apiVersion: v1
kind: Service
metadata: { name: c12-gen-srt, labels: { streaminsight.io/fixture: cycle12-scratch } }
spec:
  selector: { app.kubernetes.io/name: c12-gen-srt }
  ports: [ { name: srt, port: 9000, protocol: UDP, targetPort: 9000 } ]
YAML
KI rollout status deploy/c12-gen-srt --timeout=120s >/dev/null && ok "generator c12-gen-srt Running" || bad "generator not ready"
cat <<YAML | KI apply -f - >/dev/null
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata:
  name: $SYN
  annotations: { streaminsight.io/engine: probe }
  labels: { streaminsight.io/fixture: cycle12-scratch }
spec:
  sourceId: c12-synth-srt
  displayName: cycle 12 synthetic SRT
  url: srt://c12-gen-srt.$ING_NS.svc:9000
  interface: ""
  enabled: true
  expectedBitrateBps: 5000000
  captureSeconds: 30
  position: 9001
  ringBuffer: $MODE
  limits: { bitrateTolerancePercent: 15, dfMs: 50, pcrJitterMs: 25, pcrAccuracyAlarm: false }
  link: { mode: caller, latencyMs: 120, encryptionBits: 0, ristBufferMs: 0 }
YAML
KI delete livesource c12-synth-srt --ignore-not-found >/dev/null; KI delete pod probe-c12-synth-srt --ignore-not-found --wait=true >/dev/null   # (first attempt used a name the gateway does not index)
KI delete pod "probe-$SYN" --ignore-not-found --wait=true >/dev/null
fixture apply --image "$IMG" --only "$SYN" --allow-disk-ring  # expectedBitrateBps is set: no legacy status lookup needed
tools_up
for i in $(seq 1 40); do l=$(drv d_kv.py SOURCE_STATE_SHADOW "$SYN" | grep "^KV $SYN"); [[ "$l" == *" running "* ]] && break; sleep 3; done
echo "  $l"; [[ "$l" == *" running "* ]] && ok "synthetic probe running (ringBuffer=$MODE)" || bad "synthetic probe not running"
finish
