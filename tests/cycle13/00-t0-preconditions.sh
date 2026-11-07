#!/usr/bin/env bash
# T0: preconditions of cycle 13 (read-only). Fails fast with the missing prerequisite; changes nothing.
source "$(dirname "$0")/common.sh"
ver=$(K version -o json 2>/dev/null | jq -r '.serverVersion|"\(.major).\(.minor)"' | tr -d '+')
echo "  server version $ver"; check "Kubernetes >= 1.33 (in-place resize beta, stable 1.35)" python3 -c "import sys;a,b=map(int,'$ver'.split('.')[:2]);sys.exit(0 if (a,b)>=(1,33) else 1)"
check "pods/resize subresource served" bash -c "kubectl get --raw /api/v1 | jq -e '.resources[]|select(.name==\"pods/resize\")'"
check "CRD livesources has status.sizing / measured / restarts" bash -c "kubectl get crd livesources.streaminsight.io -o json | jq -e '.spec.versions[0].schema.openAPIV3Schema.properties.status.properties|has(\"sizing\") and has(\"measured\") and has(\"restarts\")'"
check "CRD proberollouts exists" K get crd proberollouts.streaminsight.io
check "PriorityClass si-probe" K get priorityclass si-probe
img=$(probe_image); echo "  probe image $img"
check "probe-worker 1.1.x deployed (KV cgroup fields, set_active)" bash -c "[[ '$img' == *:1.1.* ]]"
check "operator Deployment has 2/2 Ready" bash -c "[[ \"\$(kubectl -n $STG_NS get deploy source-controller -o jsonpath='{.status.readyReplicas}')\" == 2 ]]"
L=$(leader_pod); echo "  leader $L"; check "Lease source-controller has a holder" test -n "$L"
check "leader reports si_leader 1" bash -c "[[ \"\$(kubectl -n $STG_NS get --raw /api/v1/namespaces/$STG_NS/pods/$L:8080/proxy/metrics | awk '/^si_leader /{print \$2}')\" == 1 ]]"
sa="system:serviceaccount:$STG_NS:source-controller"
check "operator can patch pods/resize" bash -c "[[ \"\$(kubectl auth can-i patch pods --subresource=resize -n $ING_NS --as=$sa)\" == yes ]]"
check "operator can NOT read Secrets" bash -c "[[ \"\$(kubectl auth can-i get secrets -n $ING_NS --as=$sa)\" == no && \"\$(kubectl auth can-i list secrets -n $ING_NS --as=$sa)\" == no ]]"
check "operator can NOT write LiveSource spec" bash -c "[[ \"\$(kubectl auth can-i patch livesources -n $ING_NS --as=$sa)\" == no ]]"
check "metrics-server answers (fallback path)" bash -c "kubectl top pods -n $ING_NS --no-headers | head -1 | grep -q ."
fx=$(KI get pods -l streaminsight.io/fixture=cycle12 --no-headers 2>/dev/null | wc -l | tr -d ' ')
echo "  cycle 12 fixture pods still present: $fx (01-handover-fixture.sh replaces them one source at a time)"
if K get validatingadmissionpolicy si-probe-pod-creator >/dev/null 2>&1; then ok "VAP si-probe-pod-creator installed"; else echo "  (VAP not installed: optional, see deploy/source-controller/templates/vap.yaml)"; fi
tools_up && ok "tools pod si13-drv up" || bad "tools pod"
gen_up t0 8 && ok "generator c13-gen-t0 up" || bad generator
mkcr c13-t0 c13-t0 "$(gen_url t0)" expected=10000000
wait_for 120 "c13-t0 Running" cr_running c13-t0 && ok "scratch CR reached Running" || bad "scratch CR not Running: $(KI get livesource c13-t0 -o jsonpath='{.status.reason}')"
# Pod Running is not the same as the receiver running: wait for the KV state to say `running` (SRT connect + first samples), THEN step the rate and sample.
wait_for 120 "KV status running" bash -c "kubectl -n $ING_NS exec si13-drv -- env NATS_URL=nats://nats.$DATA_NS.svc:4222 python -I /work/d_kv.py SOURCE_STATE_SHADOW c13-t0 | grep -q ' running '" && ok "probe reports running in the KV" || bad "probe never reported running: $(kvline c13-t0)"
gen_rate t0 12; sleep 30
rates=""; for i in 1 2 3 4 5; do line=$(kvline c13-t0); rates="$rates $(echo "$line" | awk '{print $8}')"; sleep 3; done
echo "  last KV line: $line"; echo "  bitrate samples (bps):$rates"; echo "  generator log:"; KI logs deploy/c13-gen-t0 --tail=3 2>/dev/null | sed 's/^/    /'
med=$(echo $rates | tr ' ' '\n' | sort -n | sed -n 3p)
# The generator pads with null packets; the monolith's analyzer counts every TS packet byte (analyzer.feed_packet), so the KV rate must equal the padded rate. Tolerance 8 %.
check "KV bitrate (median of 5) follows the generator rate file within 8 %" awk -v v="${med:-0}" 'BEGIN{exit !(v>11.04e6 && v<12.96e6)}'
cleanup_scratch; gen_down t0
finish
