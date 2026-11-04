#!/usr/bin/env bash
# Local (no cluster) checks for cycle 7: the unit suites of both services, the bridge->service end to end and the WAL stress spike.
# Needs a Python with the packages installed (pip install -e services/legacy-bridge -e services/alarm-service, plus the baseline
# `pip install .` for streamscope) and a throwaway PostgreSQL in AL_TEST_DB_URL (the store tests create and drop a schema test_*).
#   AL_TEST_DB_URL=postgresql://user:pw@host/db tests/cycle7/run-local.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${PYTHON:-python3}"
: "${AL_TEST_DB_URL:?set AL_TEST_DB_URL to a PostgreSQL URL (a scratch database)}"
cd "$ROOT/services/legacy-bridge" && "$PY" -W ignore -m unittest discover -s tests -t .
cd "$ROOT/services/alarm-service" && "$PY" -W ignore -m unittest discover -s tests -t .
cd "$ROOT" && "$PY" -W ignore -m unittest discover -s tests/cycle7 -p "test_bridge*.py"
cd "$ROOT" && "$PY" -W ignore tests/cycle7/t0_local_wal_stress.py "${T0_SECONDS:-25}"
