#!/usr/bin/env bash
# G6 /api/status: legacy-core vs the MAIN health-service every 5 s for 1 h (13 sources): order equal, key sets equal per item, id/name/url/enabled/status equal in >= 99 % of items;
# disabled / unknown handling on scratch LiveSource stubs (scratch namespace: the operator must not watch it, see 00-preconditions.sh).
source "$(dirname "$0")/common.sh"
echo "== G6 (1 h)"
drv status-compare seconds="${SECONDS_TOTAL:-3600}" every=5
echo "== disabled / unknown handling on scratch CRs"
cat <<YAML | KC apply -f - >/dev/null
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: { name: ls-c15-off, namespace: $SCR }
spec: { sourceId: c15-off, displayName: Off, url: "udp://239.1.1.1:5000", enabled: false, position: 1 }
---
apiVersion: streaminsight.io/v1alpha1
kind: LiveSource
metadata: { name: ls-c15-on, namespace: $SCR }
spec: { sourceId: c15-on, displayName: On, url: "udp://239.1.1.2:5000", enabled: true, position: 2 }
YAML
sleep 12
S="$(hs /api/status)"
jqchk "disabled CR -> status disabled" "$S" '.streams[]|select(.id=="c15-off")|.status=="disabled"'
jqchk "enabled CR without a live entry -> status restarting" "$S" '.streams[]|select(.id=="c15-on")|.status=="restarting"'
jqchk "scratch order follows spec.position" "$S" '[.streams[].id]==["c15-off","c15-on"]'
KC delete livesource ls-c15-off ls-c15-on >/dev/null 2>&1
finish
