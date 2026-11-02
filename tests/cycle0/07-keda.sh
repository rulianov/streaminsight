#!/usr/bin/env bash
# KEDA dummy ScaledObject scales 0 -> 1 -> 0 (forced with the paused-replicas annotation).
source "$(dirname "$0")/common.sh"
HERE="$(cd "$(dirname "$0")" && pwd)"
K apply -f "$HERE/../../deploy/platform/keda/dummy-scaledobject.yaml" >/dev/null || { bad "apply dummy"; finish; exit 1; }
replicas() { local r; r=$(K -n "$STG_NS" get deploy keda-dummy -o jsonpath='{.status.readyReplicas}' 2>/dev/null); echo "${r:-0}"; }
wait_for() { local want="$1" i; for i in $(seq 40); do [[ "$(replicas)" == "$want" ]] && return 0; sleep 3; done; return 1; }
wait_for 0 && ok "starts at 0 replicas" || bad "did not start at 0"
K -n "$STG_NS" annotate scaledobject keda-dummy autoscaling.keda.sh/paused-replicas=1 --overwrite >/dev/null
wait_for 1 && ok "scaled 0 -> 1" || bad "no scale up"
K -n "$STG_NS" annotate scaledobject keda-dummy autoscaling.keda.sh/paused-replicas- >/dev/null
wait_for 0 && ok "scaled 1 -> 0" || bad "no scale down"
K delete -f "$HERE/../../deploy/platform/keda/dummy-scaledobject.yaml" --ignore-not-found >/dev/null
finish
