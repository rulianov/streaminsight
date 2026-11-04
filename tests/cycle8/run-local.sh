#!/usr/bin/env bash
# Local (no cluster) checks for cycle 8: the unit suites of scte35-service, legacy-bridge (45 cycle 7 tests + the scte35 ones) and ts-analysis
# (including the 1.1.0 purge fan-out), the bridge->service end to end on the real baseline Store, and the helm lint/template tests.
# Needs a Python with the packages importable (PYTHONPATH below, or pip install -e of the three services), the baseline `pip install .`
# for streamscope, PyYAML, `helm` on PATH, and a throwaway PostgreSQL (the store tests create and drop a schema test_*), for example
# pgserver in a venv:
#   SC_TEST_DB_URL=postgresql://user:pw@host/db tests/cycle8/run-local.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
: "${SC_TEST_DB_URL:?set SC_TEST_DB_URL to a PostgreSQL URL (a scratch database)}"
export TA_TEST_DB_URL="${TA_TEST_DB_URL:-$SC_TEST_DB_URL}"
export PYTHONPATH="$ROOT/services/legacy-bridge/src:$ROOT/services/scte35-service/src:$ROOT/services/ts-analysis/src${PYTHONPATH:+:$PYTHONPATH}"
cd "$ROOT/services/legacy-bridge" && "$PY" -W ignore -m unittest discover -s tests -t .
cd "$ROOT/services/scte35-service" && "$PY" -W ignore -m unittest discover -s tests -t .
cd "$ROOT/services/ts-analysis" && "$PY" -W ignore -m unittest discover -s tests -t .
cd "$ROOT" && "$PY" -W ignore -m unittest discover -s tests/cycle8 -p "test_*.py"
