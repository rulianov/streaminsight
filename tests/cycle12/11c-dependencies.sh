#!/usr/bin/env bash
# F3 / F4 with TIMEOUT semantics: ts-analysis and media-catalog are replaced, for a scratch SRT probe `c12-f3` only, by a tarpit (a pod that accepts TCP connections and never answers; env override
# PROBE_TS_ANALYSIS_URL / PROBE_CATALOG_URL on that pod). The real ts-analysis and media-catalog services are never touched.
# F3: capture(analyze=true) must answer 201-shape with analysis_id null within 4 s (the 3 s ts-analysis timeout); F4: capture succeeds, probe_meta_failures is counted (2 s catalog timeout).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
IMG=$(probe_image); TAR="http://si12-tarpit.$ING_NS.svc"
j() { echo "$1" | jq -r "$2"; }
cat <<YAML | KI apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: { name: si12-tarpit, labels: { app.kubernetes.io/name: si12-tarpit, streaminsight.io/fixture: cycle12-scratch } }
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 2
  securityContext: { runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $IMG
      command: ["python", "-I", "/scripts/d_proxy.py", "tarpit", "80"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      resources: { requests: { cpu: 20m, memory: 48Mi }, limits: { memory: 128Mi } }
      volumeMounts: [ { name: scripts, mountPath: /scripts } ]
  volumes: [ { name: scripts, configMap: { name: si12-proxy-script } } ]
---
apiVersion: v1
kind: Service
metadata: { name: si12-tarpit, labels: { streaminsight.io/fixture: cycle12-scratch } }
spec:
  selector: { app.kubernetes.io/name: si12-tarpit }
  ports: [ { name: http, port: 80, targetPort: 80 } ]
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: c12-gen-f3, labels: { app.kubernetes.io/name: c12-gen-f3, streaminsight.io/fixture: cycle12-scratch } }
spec:
  replicas: 1
  selector: { matchLabels: { app.kubernetes.io/name: c12-gen-f3 } }
  template:
    metadata: { labels: { app.kubernetes.io/name: c12-gen-f3, streaminsight.io/fixture: cycle12-scratch } }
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
              exec ffmpeg -hide_banner -loglevel error -re -f lavfi -i testsrc2=size=640x360:rate=25 -c:v libx264 -preset ultrafast -tune zerolatency -b:v 2M -muxrate 3M -f mpegts "udp://127.0.0.1:5000?pkt_size=1316"
          securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
          resources: { requests: { cpu: 300m, memory: 128Mi }, limits: { memory: 512Mi } }
---
apiVersion: v1
kind: Service
metadata: { name: c12-gen-f3, labels: { streaminsight.io/fixture: cycle12-scratch } }
spec:
  selector: { app.kubernetes.io/name: c12-gen-f3 }
  ports: [ { name: srt, port: 9000, protocol: UDP, targetPort: 9000 } ]
YAML
KI create cm si12-proxy-script --from-file=d_proxy.py="$CDIR/d_proxy.py" --dry-run=client -o yaml | KI apply -f - >/dev/null
KI rollout status deploy/c12-gen-f3 --timeout=120s >/dev/null; KI wait --for=condition=Ready pod/si12-tarpit --timeout=60s >/dev/null
run_case() {   # run_case <f3|f4> : fresh scratch probe with exactly ONE dependency pointing at the tarpit
  local envs; [[ "$1" == f3 ]] && envs="--env PROBE_TS_ANALYSIS_URL=$TAR" || envs="--env PROBE_CATALOG_URL=$TAR"
  "$PY" "$CDIR/scratch_pod.py" c12-f3 c12-f3 "srt://c12-gen-f3.$ING_NS.svc:9000" --mbps 3 $envs --apply
  for i in $(seq 1 40); do l=$(drv d_kv.py SOURCE_STATE_SHADOW c12-f3 | grep '^KV c12-f3'); [[ "$l" == *" running "* ]] && break; sleep 3; done
  [[ "$l" == *" running "* ]] && ok "$1: scratch probe running with only the ${1/f3/ts-analysis} dependency hanging" || bad "$1: scratch probe not running"
  sleep 40   # let the ring fill
}
run_case f3
out=$(drv d_cap.py c12-f3 1); echo "  F3 (analyze=true, ts-analysis hangs): $out"
sec=$(echo "$out" | sed -n 's/^REPLY \([0-9.]*\)s.*/\1/p'); echo "$out" | grep -q '"analysis_id": null' && python3 -c "import sys;sys.exit(0 if float('${sec:-99}')<=4.0 else 1)" && ok "F3: ts-analysis hangs: capture answers with analysis_id null in ${sec} s (<= 4 s)" || bad "F3: $out"
sleep 2; a=$(drv d_snap.py c12-f3); [[ "$(j "$a" .analysis_failures)" -ge 1 ]] && ok "F3: analysis_failures counted ($(j "$a" .analysis_failures))" || bad "F3: analysis_failures not counted"
KI logs probe-c12-f3 | grep -E 'analysis' | tail -2 | cut -c1-200 | sed 's/^/  log: /'
"$PY" "$CDIR/scratch_pod.py" c12-f3 x --delete
run_case f4
out=$(drv d_cap.py c12-f3 0); echo "  F4 (analyze=false, media-catalog hangs): $out"
sec=$(echo "$out" | sed -n 's/^REPLY \([0-9.]*\)s.*/\1/p'); echo "$out" | grep -q '"path"' && ok "F4: media-catalog hangs: the capture still succeeds (reply in ${sec} s, the 2 s catalog timeout)" || bad "F4: $out"
sleep 2; a=$(drv d_snap.py c12-f3); [[ "$(j "$a" .meta_failures)" -ge 1 ]] && ok "F4: probe_meta_failures counted ($(j "$a" .meta_failures))" || bad "F4: probe_meta_failures not counted"
KI logs probe-c12-f3 | grep -E 'meta' | tail -2 | cut -c1-200 | sed 's/^/  log: /'
"$PY" "$CDIR/scratch_pod.py" c12-f3 x --delete; KI delete pod si12-tarpit --ignore-not-found >/dev/null; KI delete svc/si12-tarpit deploy/c12-gen-f3 svc/c12-gen-f3 --ignore-not-found >/dev/null
drv d_cmds.py cleanup c12-f3 | tail -2
finish
