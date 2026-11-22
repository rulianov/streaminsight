#!/usr/bin/env bash
# Removes what the gates created: report definitions named c22-gate-* (their runs age out after 90 days) and the driver pod. WRITTEN, NOT RUN.
source "$(dirname "$0")/cluster-common.sh"
echo "== cleanup"
ensure_driver
for id in $(get "$RP_URL/api/reports/definitions" | jq -r '.body.definitions[]|select(.name|startswith("c22-gate"))|.id'); do
  KS exec "$DRV" -- python -c "import urllib.request;urllib.request.urlopen(urllib.request.Request('$RP_URL/api/reports/definitions/$id',method='DELETE'))" && ok "deleted $id"
done
KS delete pod "$DRV" --wait=false >/dev/null 2>&1 && ok "driver pod removed"
finish
