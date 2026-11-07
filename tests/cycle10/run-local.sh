#!/usr/bin/env bash
# Local (no cluster, no registry, no NATS server) checks for cycle 10: the notification-service unit suite (needs a scratch PostgreSQL for the stack tests; without it those are skipped),
# the cycle 10 helpers and chart tests, `bash -n` of every gate script.
# Needs Python >= 3.11 with psycopg 3, nats-py, kubernetes, PyYAML and the baseline requirements (numpy, srt, defusedxml, psutil, openpyxl, xlwt, xlrd; the baseline streamscope is
# imported from ./src), and `helm` on PATH for the chart tests:
#   python3.12 -m venv .venv && .venv/bin/pip install -c services/notification-service/constraints.txt "psycopg[binary]" nats-py kubernetes pyyaml numpy srt defusedxml psutil openpyxl xlwt xlrd
#   NT_TEST_DB_URL=postgresql://user@host:port/db PYTHON=.venv/bin/python tests/cycle10/run-local.sh
# (each stack test creates and drops its own schema nt_test_* / nt_mig_*). The unit tests refuse to open any connection to a non-loopback host.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
[[ -n "${NT_TEST_DB_URL:-}" ]] || echo "NOTE: NT_TEST_DB_URL is not set, the PostgreSQL stack tests are skipped"
echo ">> notification-service unit tests"
(cd "$ROOT/services/notification-service" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> legacy-bridge 1.3.0 unit tests (cycle 7/8/9 tests unchanged + events table and status mode)"
(cd "$ROOT/services/legacy-bridge" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> cycle 9 chart tests (the old bridge releases still render as before) and cycle 10 helpers (mock webhook, gate evaluators) and charts"
(cd "$ROOT" && PYTHONPATH="services/notification-service/src:$ROOT/src:services/alarm-service/src:services/legacy-bridge/src:services/metrics-service/src" "$PY" -W ignore -m unittest discover -s tests/cycle9 -p "test_helm.py" \
  && PYTHONPATH="services/notification-service/src:$ROOT/src:services/alarm-service/src" "$PY" -W ignore -m unittest tests.cycle10.test_mock_webhook tests.cycle10.test_helm)
echo ">> gate scripts: syntax"
for f in "$ROOT"/tests/cycle10/*.sh "$ROOT"/deploy/notification-service/db-init.sh; do bash -n "$f"; done
echo "all cycle 10 local checks passed"
