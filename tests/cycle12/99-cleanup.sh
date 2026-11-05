#!/usr/bin/env bash
# Clean ONLY scratch objects of the cycle 12 tests: generators, the synthetic CR and its probe pod, scratch probe pods (label streaminsight.io/fixture=cycle12-scratch), NetworkPolicies, the tools pod.
# The 13 shadow probes (label streaminsight.io/fixture=cycle12), the shadow CronJob / ConfigMaps and the R2 sampler are LEFT RUNNING for the shadow window (KEEP_ALL=0 removes them too, after the window).
source "$(dirname "$0")/common.sh"
KI delete deploy,svc,pod -l streaminsight.io/fixture=cycle12-scratch --ignore-not-found --wait=false >/dev/null
KI delete livesource -l streaminsight.io/fixture=cycle12-scratch --ignore-not-found >/dev/null
KI delete pod "probe-$(synth_cr)" --ignore-not-found --wait=false >/dev/null 2>&1
KI delete netpol -l app.kubernetes.io/name=si12-scratch --ignore-not-found >/dev/null
KS delete pod si12-gw --ignore-not-found --wait=false >/dev/null
KI delete pod si12-drv --ignore-not-found --wait=false >/dev/null
if [[ "${KEEP_ALL:-1}" == 0 ]]; then
  KI delete pod -l streaminsight.io/fixture=cycle12 --ignore-not-found --wait=false >/dev/null
  KI delete cronjob cycle12-shadow --ignore-not-found >/dev/null; KI delete pod cycle12-r2 --ignore-not-found >/dev/null
fi
echo "scratch objects removed (remaining fixture pods: $(KI get pods -l streaminsight.io/fixture=cycle12 --no-headers 2>/dev/null | wc -l | tr -d ' '))"
