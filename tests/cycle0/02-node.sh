#!/usr/bin/env bash
# Node labels, pods=250, rmem_max, bond0 link speed, and SO_RCVBUF from a hostNetwork pod.
source "$(dirname "$0")/common.sh"
labels=$(K get node "$NODE_NAME" -o jsonpath='{.metadata.labels}')
[[ "$labels" == *'"streaminsight.io/multicast":"true"'* ]] && ok "label streaminsight.io/multicast=true" || bad "multicast label missing"
[[ "$labels" == *'"streaminsight.io/if-media":"bond0"'* ]] && ok "label streaminsight.io/if-media=bond0" || bad "if-media label missing"
pods=$(K get node "$NODE_NAME" -o jsonpath='{.status.allocatable.pods}')
[[ "$pods" == "250" ]] && ok "allocatable pods = 250" || bad "allocatable pods = $pods"
# Read-only checks on the node over ssh (no sudo, no writes)
rmem=$(ssh -o BatchMode=yes "$NODE_SSH" sysctl -n net.core.rmem_max 2>/dev/null || echo unknown)
[[ "$rmem" == "134217728" ]] && ok "rmem_max = 134217728" || bad "rmem_max = $rmem (plan prerequisite 2)"
speed=$(ssh -o BatchMode=yes "$NODE_SSH" 'cat /sys/class/net/bond0/speed 2>/dev/null' || echo unknown)
echo "INFO: bond0 link speed = ${speed} Mb/s (record this; 10000 expected for full density)"
# Probe-like socket: hostNetwork pod, python from the legacy image if given, else python:3.12-slim
IMG="${LEGACY_IMAGE:-python:3.12-slim}"
OVR='{"spec":{"hostNetwork":true,"nodeSelector":{"streaminsight.io/multicast":"true"}}}'
got=$(run_pod si-rcvbuf "$ING_NS" "$IMG" "$OVR" python3 -c "
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,134217728)
print(s.getsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF))" 2>/dev/null | tail -1)
[[ "$got" == "268435456" ]] && ok "SO_RCVBUF = 268435456 (kernel doubles 128 MiB)" || bad "SO_RCVBUF = ${got:-none}"
finish
