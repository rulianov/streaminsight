#!/usr/bin/env bash
# Local (no cluster, no registry, no NATS server) checks for cycle 15: the node-agent and health-service unit suites (the PostgreSQL stack tests need a scratch PostgreSQL:
# HS_TEST_DB_URL=postgresql://user@127.0.0.1:port/db; without it those are skipped), the ts-analysis 1.2.0 suite, the gate-driver helpers and chart rendering, `bash -n` of every gate script.
# Needs Python >= 3.11 with psycopg 3, nats-py, kubernetes, PyYAML, psutil and the baseline requirements (numpy, srt, defusedxml, openpyxl, xlwt, xlrd; the baseline streamscope is
# imported from ./src), and `helm` on PATH for the chart tests:
#   python3.12 -m venv .venv && .venv/bin/pip install -c services/health-service/constraints.txt "psycopg[binary]" psycopg-pool nats-py kubernetes pyyaml numpy srt defusedxml psutil openpyxl xlwt xlrd tzdata
#   HS_TEST_DB_URL=postgresql://user@127.0.0.1:5432/db PYTHON=.venv/bin/python tests/cycle15/run-local.sh
# (each stack test creates and drops its own schema hs_test_*; the unit tests refuse a non-loopback host unless HS_TEST_ALLOW_REMOTE=1).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
[[ -n "${HS_TEST_DB_URL:-}" ]] || echo "NOTE: HS_TEST_DB_URL is not set, the PostgreSQL stack tests are skipped"
echo ">> node-agent unit tests"
(cd "$ROOT/services/node-agent" && PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> health-service unit tests"
(cd "$ROOT/services/health-service" && PYTHONPATH="src:$ROOT/src:$ROOT/services/notification-service/src:$ROOT/services/source-registry/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> ts-analysis 1.2.0 unit tests (the purge endpoint; TA_TEST_DB_URL enables the PostgreSQL variants)"
(cd "$ROOT/services/ts-analysis" && TA_TEST_DB_URL="${HS_TEST_DB_URL:-${TA_TEST_DB_URL:-}}" PYTHONPATH="src:$ROOT/src" "$PY" -W ignore -m unittest discover -s tests -t .)
echo ">> cycle 15 gate-driver helpers and chart tests"
(cd "$ROOT" && PYTHONPATH="services/health-service/src:$ROOT/src" "$PY" -W ignore -m unittest tests.cycle15.test_lib15 tests.cycle15.test_helm)
echo ">> gate scripts: syntax"
for f in "$ROOT"/tests/cycle15/*.sh "$ROOT"/deploy/health-service/db-init.sh "$ROOT"/services/node-agent/prepare-context.sh "$ROOT"/services/health-service/prepare-context.sh; do bash -n "$f"; done
echo "all cycle 15 local checks passed"
