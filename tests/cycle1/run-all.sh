#!/usr/bin/env bash
# Run all cycle 1 acceptance checks. KUBECONFIG must be set (path only; never printed).
# 03 and 04 restart/roll back web-ui; optional: MODE=helm, WEBUI_IMAGE_TAG, PROD_URL, CHROME_CHECK=1, DESTRUCTIVE_ROUTE=1.
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh; do echo "=== $t"; bash "$t" || rc=1; done
exit $rc
