#!/usr/bin/env bash
# Local (no cluster) checks for cycle 9: the unit suites of metrics-service (needs a scratch PostgreSQL) and legacy-bridge (cycle 7/8 tests + the 1.2.0 ts-tail ones), the bridge->service end to end on the real
# baseline Store, and the helm lint/template tests.
# Needs a Python >= 3.11 with psycopg 3, nats-py, numpy, srt, defusedxml, psutil, openpyxl, xlwt, xlrd, PyYAML (the baseline streamscope is imported from ./src), `helm` on PATH for test_helm, and a throwaway PostgreSQL:
#   MS_TEST_DB_URL=postgresql://user@host:port/db tests/cycle9/run-local.sh
# (the tests create and drop schemas named test_*). Float note: the local SQLite may be newer than the 3.40.1 of legacy-core; the tests use dyadic floats where they compare against SQLite, spike S1 runs against 3.40.1 in the cluster.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
: "${MS_TEST_DB_URL:?set MS_TEST_DB_URL to a PostgreSQL URL (a scratch database)}"
export PYTHONPATH="$ROOT/services/legacy-bridge/src:$ROOT/services/metrics-service/src:$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
cd "$ROOT/services/legacy-bridge" && "$PY" -W ignore -m unittest discover -s tests -t .
cd "$ROOT/services/metrics-service" && "$PY" -W ignore -m unittest discover -s tests -t .
cd "$ROOT" && "$PY" -W ignore -m unittest discover -s tests/cycle9 -p "test_*.py"
