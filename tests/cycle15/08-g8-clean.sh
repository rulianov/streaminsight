#!/usr/bin/env bash
# G8 clean-database fan-out, SCRATCH ONLY: the scratch release with stub owners (legacy-core, ts-analysis, alarm, scte35, metrics, source-registry stubs in pod si15-stubs).
# NEVER against staging legacy-core or the main release (that would delete real history; needs the user's approval and is not part of this suite).
source "$(dirname "$0")/common.sh"
echo "== G8"
check "the scratch release points every owner at the stubs" bash -c "kubectl -n $SCR get deploy $REL -o json | jq -e '.spec.template.spec.containers[0].env[]|select(.name==\"HS_OWNERS\")|.value|(contains(\"si15-stubs\")) and (contains(\"streaminsight\")|not)'"
drv g8
finish
