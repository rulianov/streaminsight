#!/usr/bin/env bash
# G3: parity of source-registry-api (mirror mode, via the Service) with legacy-core, scratch ids si11-*, shadow counter.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
ips=$(KS get pods -l app.kubernetes.io/name=source-registry,app.kubernetes.io/component=api -o jsonpath='{.items[*].status.podIP}')
echo "  api pods: $ips"
drv_checks d_parity.py $ips
finish
