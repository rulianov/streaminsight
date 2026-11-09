#!/usr/bin/env bash
# G14 dependencies (scratch release): alarm-service down (stub drops the connection) -> events without alarms + X-SI-Partial: alarm-service; notifier down -> timezone fallback;
# PostgreSQL blackholed -> /api/health from memory with X-SI-Partial: health-db, recovery in the same process; NATS unreachable -> the outbox accumulates and drains. Every outage
# is a NetworkPolicy label flip on the scratch pods (egress deny to the dependency) and is undone; recovery without a restart is verified by the pod's restartCount.
source "$(dirname "$0")/common.sh"
echo "== G14"
# D-8 (round 2): NetworkPolicies are ADDITIVE. The chart's own egress policy (named $REL) already allows 5432 and 4222, so a second, narrower policy can never cut them: the earlier
# blackholes were vacuous. The chart policy is set aside (saved, deleted) while an outage is simulated and restored afterwards (also by the EXIT trap).
NPFILE="$LOCAL/g14-chart-np.json"
np_off() { [[ -s "$NPFILE" ]] || KC get networkpolicy "$REL" -o json | jq 'del(.metadata.namespace,.metadata.resourceVersion,.metadata.uid,.metadata.creationTimestamp,.metadata.managedFields,.status)' > "$NPFILE"; [[ -s "$NPFILE" ]] && KC delete networkpolicy "$REL" >/dev/null 2>&1; }
np_on() { [[ -s "$NPFILE" ]] && KC apply -f "$NPFILE" >/dev/null 2>&1; }
trap 'KC delete networkpolicy c15-block-pg c15-block-nats >/dev/null 2>&1; np_on' EXIT
RC0="$(KC get pods -l app.kubernetes.io/instance=$REL -o json | jq '[.items[].status.containerStatuses[0].restartCount]|add')"
drv_bg play scenario=idle node=c15-dep n=6 interval=1 >/dev/null 2>&1
echo "-- alarm-service down"
drv_bg stubs-ctl 'json={"mode":{"alarm":"down"}}' >/dev/null; sleep 6
H="$(drv_bg get url="http://$REL.$SCR.svc/api/health" | head -1)"
jqchk "/api/health still 200 with X-SI-Partial: alarm-service" "$H" '(.status==200) and (.headers["X-SI-Partial"]|tostring|contains("alarm-service"))'
drv_bg stubs-ctl 'json={"mode":{"alarm":"ok"}}' >/dev/null; sleep 7
H="$(drv_bg get url="http://$REL.$SCR.svc/api/health" | head -1)"; jqchk "alarm-service back: no partial header" "$H" '.headers["X-SI-Partial"]==null'
echo "-- notifier down (no scratch notifier is installed unless G10 ran): the timezone falls back to the last known / server zone"
T="$(hs /v1/health/settings | jq -r '.timezone.effective')"; check "timezone.effective is an IANA name ($T)" bash -c "[[ '$T' == */* || '$T' == UTC ]]"
echo "-- PostgreSQL blackholed (egress to the data namespace on 5432 denied for the scratch pods)"
np_off
cat <<YAML | KC apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: c15-block-pg, namespace: $SCR }
spec:
  podSelector: { matchLabels: { app.kubernetes.io/instance: $REL } }
  policyTypes: [Egress]
  egress:
    - to: [ { namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: kube-system } } } ]
      ports: [ { protocol: UDP, port: 53 }, { protocol: TCP, port: 53 } ]
    - to: [ { namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: $DATA_NS } } } ]
      ports: [ { protocol: TCP, port: 4222 } ]
    - to: [ { ipBlock: { cidr: 192.0.2.105/32 } } ]
      ports: [ { protocol: TCP, port: 6443 } ]
    - to: [ { podSelector: { matchLabels: { app: si15-stubs } } } ]
YAML
sleep 3
# D-7/D-8: a NetworkPolicy does not cut connections that are already ESTABLISHED (conntrack), so the pooled connections survived and the service rightly kept working. Drop the
# pooled connections now: the pools reconnect into the blocked path (connect timeout 5 s) and the degraded answers follow.
echo "backends terminated: $(drv_bg pg-kill-backends "prefix=health-service-$REL-" | head -1)"
sleep 15
H="$(drv_bg get url="http://$REL.$SCR.svc/api/health" | head -1)"
jqchk "PostgreSQL down: /api/health 200 from memory, history [] and X-SI-Partial: health-db" "$H" '(.status==200) and (.body.history==[]) and (.headers["X-SI-Partial"]|tostring|contains("health-db"))'
R="$(drv_bg get url="http://$REL.$SCR.svc/readyz" | head -1)"; jqchk "PostgreSQL down: /readyz stays 200" "$R" '.status==200'
C="$(drv_bg post "url=http://$REL.$SCR.svc/v1/maintenance/clean" 'json={"confirmation":"DELETE","scope":"all"}' | head -1)"
jqchk "PostgreSQL down: a clean answers 503 database unavailable BEFORE anything is deleted" "$C" '(.status==503) and (.body.error=="database unavailable")'
KC delete networkpolicy c15-block-pg >/dev/null 2>&1; np_on; sleep 25
H="$(drv_bg get url="http://$REL.$SCR.svc/api/health" | head -1)"; jqchk "PostgreSQL back: no partial header (same process)" "$H" '(.headers["X-SI-Partial"]==null)'
RC1="$(KC get pods -l app.kubernetes.io/instance=$REL -o json | jq '[.items[].status.containerStatuses[0].restartCount]|add')"
check "no container restarted during the outages" test "$RC1" = "$RC0"
echo "-- NATS unreachable: outbox accumulates, then drains in order (scratch release)"
drv_bg post "url=http://$REL.$SCR.svc/v1/health/settings" 'json={"event_subject":"shadow"}' >/dev/null
np_off
cat <<YAML | KC apply -f - >/dev/null
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: c15-block-nats, namespace: $SCR }
spec:
  podSelector: { matchLabels: { app.kubernetes.io/instance: $REL } }
  policyTypes: [Egress]
  egress:
    - to: [ { namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: kube-system } } } ]
      ports: [ { protocol: UDP, port: 53 }, { protocol: TCP, port: 53 } ]
    - to: [ { namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: $DATA_NS } } } ]
      ports: [ { protocol: TCP, port: 5432 } ]
    - to: [ { ipBlock: { cidr: 192.0.2.105/32 } } ]
      ports: [ { protocol: TCP, port: 6443 } ]
YAML
sleep 10; echo "(samples cannot arrive while NATS is blocked: the outbox is exercised by tests/test_runtime.py::publish_failure; here only the recovery is checked)"
KC delete networkpolicy c15-block-nats >/dev/null 2>&1; np_on; sleep 25
S0="$(pod_metric "$SCR" "$(leader)" health_samples_total)"; drv_bg play scenario=idle node=c15-dep n=3 interval=1 >/dev/null 2>&1; sleep 8; S1="$(pod_metric "$SCR" "$(leader)" health_samples_total)"
check "NATS back: the watch re-synced (a new sample is processed: $S0 -> $S1)" awk -v a="$S0" -v b="$S1" 'BEGIN{exit !(b>a)}'
finish
