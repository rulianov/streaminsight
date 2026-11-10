#!/usr/bin/env bash
# A2: the NON-PERSISTENT dummy interface for stage M. Needs sudo on the node. Removed by 99-cleanup.sh --level 3 (and by a reboot).
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
approve A2 "ip link add si-bench0 type dummy on $NODE_SSH (multicast loopback for stage M; never bond0)"
node_sh "ip link show si-bench0" >/dev/null 2>&1 && { echo "si-bench0 already exists"; exit 0; }
node_sh "sudo ip link add si-bench0 type dummy && sudo ip link set si-bench0 multicast on up && sudo ip addr add 198.18.14.1/32 dev si-bench0" && ok "si-bench0 up (198.18.14.1/32)" || bad "could not create si-bench0"
node_sh "test -e /sys/class/net/si-bench0/device" && bad "si-bench0 has a device link: not a dummy" || ok "si-bench0 is not hardware-backed"
finish
