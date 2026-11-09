#!/usr/bin/env bash
# G1 replay parity (unit, in the image): 25 scripted sample sequences through the UNMODIFIED HealthSampler._detect (baseline health.py inside the image) and the service engine,
# plus the AST identity of the vendored rule code. The tests ship in the image (/opt/health-service/tests).
source "$(dirname "$0")/common.sh"
echo "== G1"
out="$(KC exec si15-drv -- sh -c 'cd /opt/health-service && PYTHONWARNINGS=ignore python -m unittest tests.test_vendored tests.test_replay_parity tests.test_engine' 2>&1)"; rc=$?
echo "$out" | tail -8
[[ $rc -eq 0 ]] && ok "G1: vendored identity + 25 replay scenarios + engine behaviour (unittest OK)" || bad "G1: unit tests failed"
check "G1: the image carries the baseline health.py the identity test compared with" bash -c "kubectl -n $SCR exec si15-drv -- test -f /opt/health-service/baseline/src/streamscope/health.py"
finish
