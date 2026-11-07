#!/usr/bin/env bash
# Removes every cycle 13 scratch object: c13-* LiveSources (their pods follow by ownerReference), generators, placeholder pods, the tools pod and the generator ConfigMap.
# Restores nothing else: helm overrides used by individual gates (G5, G6, G7, G14) are reverted by the person who set them. Real CRs are never deleted here.
source "$(dirname "$0")/common.sh"
cleanup_scratch
KI delete pod -l streaminsight.io/fixture=cycle13-fill --ignore-not-found --wait=false >/dev/null
KI delete pod si13-drv --ignore-not-found --wait=false >/dev/null
sleep 5
echo "scratch LiveSources left: $(scratch_crs | wc -l | tr -d ' ')"; echo "c13 pods left: $(KI get pods --no-headers 2>/dev/null | grep -c 'probe-c13-\|c13-')"
