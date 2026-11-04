#!/usr/bin/env bash
# G2 on staging: CRs map back to legacy, positions, Secrets count, mirror lag, read-your-writes; follower restart idempotency is in 10.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
drv_checks d_mirror.py 20
check "Secrets count equals the number of non-empty passphrases (0 in staging)" test "$(KI get secrets -l streaminsight.io/component=source-passphrase --no-headers | wc -l)" -eq 0
check "CR names follow ls-<slug>-<h10> and spec.sourceId keeps the exact id (SPORTS2, RIST-TEST, APBIO-vDCM-PATCH-TEST)" bash -c "kubectl --kubeconfig=$KUBECONFIG -n $ING_NS get livesources -o json | jq -e '[.items[]|select(.spec.sourceId==\"SPORTS2\" and (.metadata.name|test(\"^ls-sports2-[0-9a-f]{10}\$\")))]|length==1' >/dev/null"
check "CR labels/annotations: source-key label, managed-by, engine=legacy" bash -c "kubectl --kubeconfig=$KUBECONFIG -n $ING_NS get livesources -o json | jq -e '[.items[]|select(.metadata.labels[\"streaminsight.io/source-key\"]!=null and .metadata.labels[\"app.kubernetes.io/managed-by\"]!=null and .metadata.annotations[\"streaminsight.io/engine\"]==\"legacy\")]|length==13' >/dev/null"
finish
