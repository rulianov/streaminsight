#!/usr/bin/env bash
# /v1/scte35 contract on the real service (in-cluster, GET + POST /v1/admin/resync). The real POST /v1/admin/purge is NEVER sent (see 09 for the scratch run).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
drv_checks d_v1.py
finish
