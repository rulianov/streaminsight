#!/usr/bin/env bash
# Run all cycle 0 acceptance checks. KUBECONFIG and LEGACY_IMAGE must be set.
cd "$(dirname "$0")" || exit 1
rc=0
for t in 0[1-9]-*.sh; do echo "=== $t"; bash "$t" || rc=1; done
exit $rc
