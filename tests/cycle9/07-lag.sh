#!/usr/bin/env bash
# G9 (real part): writer lag = applied_at - ts over the 13 real sources: p99 < 5 s and max < 5 s over the writer's life (the 24 h soak extends it; restarts of the pod reset the histogram, so the soak
# records it hourly). The synthetic 2,000-source run is 07b-synthetic-2000.sh and needs the user's approval (design 11 Q5).
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
ip=$(writer_ip); echo "  writer pod $ip"
drv_checks d_lag.py "$ip:8080" --p99 5 --max 5
p=$(pstats); echo "  stats: $(jq -c '.ingest' <<<"$p")"
jq -e '.ingest.lag_s<3' <<<"$p" >/dev/null && ok "writer lag now < 3 s" || bad "writer lag $(jq .ingest.lag_s <<<"$p")"
echo "  cpu/mem: $(KS top pod -l app.kubernetes.io/component=writer --no-headers 2>/dev/null | head -1)"
finish
