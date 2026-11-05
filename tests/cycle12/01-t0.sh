#!/usr/bin/env bash
# T0 platform checks (read-only): CRD fields, 13 CRs untouched, KV bucket, PriorityClass, slot directory on the node, deployed versions, gateway smoke.
source "$(dirname "$0")/common.sh"
tools_up || { bad "tools pod"; finish; exit 1; }
check "CRD accepts spec.ringBuffer enum memory|disk" bash -c "kubectl get crd livesources.streaminsight.io -o json | jq -e '.spec.versions[0].schema.openAPIV3Schema.properties.spec.properties.ringBuffer.enum==[\"memory\",\"disk\"]'"
check "CRD accepts spec.bindGroupAddress boolean" bash -c "kubectl get crd livesources.streaminsight.io -o json | jq -e '.spec.versions[0].schema.openAPIV3Schema.properties.spec.properties.bindGroupAddress.type==\"boolean\"'"
now_rv=$(KI get livesource -o json | jq -r '.items[]|select(.metadata.name|test("c12-synth")|not)|"\(.metadata.name) \(.metadata.resourceVersion)"')   # the synthetic CR of the cluster tests is not one of the 13
[[ -f "$LOCAL/cr-rv-before.txt" ]] || echo "$now_rv" > "$LOCAL/cr-rv-before.txt"
[[ "$now_rv" == "$(cat "$LOCAL/cr-rv-before.txt")" ]] && ok "13 LiveSource CRs: resourceVersions unchanged since the start of the cluster test" || bad "CR resourceVersions changed: $(diff <(echo "$now_rv") "$LOCAL/cr-rv-before.txt" | head -5)"
[[ "$(echo "$now_rv" | wc -l | tr -d ' ')" == 13 ]] && ok "13 CRs present" || bad "CR count"
check "all 13 CRs engine=legacy" bash -c "KI() { kubectl -n $ING_NS \"\$@\"; }; [ \"\$(KI get livesource -o json | jq '[.items[]|select(.metadata.annotations[\"streaminsight.io/engine\"]==\"legacy\")]|length')\" = 13 ]"
check "PriorityClass si-probe exists (100000)" bash -c "kubectl get priorityclass si-probe -o jsonpath='{.value}' | grep -qx 100000"
drv_checks d_t0.py
slots=$(ssh -o BatchMode=yes "$NODE_SSH" 'stat -c "%a" /var/lib/streaminsight/thumbnail-slots; for i in 0 1 2 3; do stat -c "%a" /var/lib/streaminsight/thumbnail-slots/slot-$i; done' 2>&1 | tr '\n' ' ')
[[ "$slots" == "777 666 666 666 666 " ]] && ok "probe-worker-node prepared the slot directory (0777, 4 files 0666)" || bad "slot dir: $slots"
[[ "$(KI get ds probe-worker-node -o jsonpath='{.status.numberReady}/{.status.desiredNumberScheduled}')" == 1/1 ]] && ok "DaemonSet probe-worker-node 1/1" || bad "daemonset"
info() { echo "  $*"; }
info "images: probe-worker $(probe_image | sed 's/.*://'), probe-gateway $(KS get deploy probe-gateway -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's/.*://'), media-catalog $(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's/.*://')"
[[ "$(KS get deploy probe-gateway -o jsonpath='{.spec.template.spec.containers[0].image}')" == *1.1.0* ]] && ok "probe-gateway runs 1.1.0" || bad "probe-gateway version"
[[ "$(KI get deploy media-catalog-api -o jsonpath='{.spec.template.spec.containers[0].image}')" == *1.1.0* ]] && ok "media-catalog runs 1.1.0" || bad "media-catalog version"
check "no HTTPRoute for probe-gateway / route OFF" bash -c "! kubectl -n $STG_NS get httproute probe-gateway 2>/dev/null | grep -q probe-gateway"
echo "  media-catalog CAT_INUSE_URLS: $(KI get deploy media-catalog-api -o json | jq -r '.spec.template.spec.containers[0].env[]|select(.name=="CAT_INUSE_URLS")|.value')"
drv_checks d_t0b.py
finish
