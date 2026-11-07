#!/usr/bin/env bash
# G10: the same 24 invalid payloads, the JSON-only guard and a stale revision go to the service and to a SCRATCH legacy-core (same image as staging legacy-core, EMPTY data dir).
# POSTs are NEVER sent to staging or production legacy-core. Start the scratch legacy-core yourself and pass its in-cluster URL:
#   SCRATCH_LEGACY_URL=http://legacy-core-c10.si-c10-scratch.svc  tests/cycle10/08-g10-api-parity.sh
source "$(dirname "$0")/common.sh"
: "${SCRATCH_LEGACY_URL:?set SCRATCH_LEGACY_URL to a scratch legacy-core in $SCR (empty data dir); staging and production are refused}"
case "$SCRATCH_LEGACY_URL" in *"$SCR"*) ;; *) echo "refusing: $SCRATCH_LEGACY_URL is not in $SCR" >&2; exit 2;; esac
settings channels=aaaaaaaa >/dev/null 2>&1 || true
drv g10 "legacy=$SCRATCH_LEGACY_URL"
finish
