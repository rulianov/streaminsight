#!/usr/bin/env bash
# G7 /api/interfaces: byte-identical with legacy-core's (both read the host network namespace of the same node).
source "$(dirname "$0")/common.sh"
echo "== G7"
drv compare path=/api/interfaces same=1
finish
